import http.client
import io
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier, Lock
from unittest.mock import patch
from urllib.parse import parse_qs

from tradier_quotes import QuoteError
from tradier_supervised import ET, LiveJournal, SupervisedOrders, TradierLive, check_journal


ACCOUNT = "accounts/6FA008406"
CONTRACT = "NVDA261202P00142000"
START = datetime(2026, 11, 30, 10, 19, tzinfo=ET)


class SimulatedTradier:
    def __init__(self):
        self.orders = {}
        self.held = 0
        self.cash, self.unsettled = "500", "0"
        self.cost = "213.35"
        self.timeout = False
        self.hide_orders = False
        self.submissions = 0
        self.before_preview = None
        self.lock = Lock()

    def account(self):
        return ACCOUNT

    def session(self, day):
        opened = START.replace(year=day.year, month=day.month, day=day.day, hour=9, minute=30)
        return opened, opened.replace(hour=16, minute=0)

    def request(self, route, *, params=None):
        if route == "markets/clock":
            return {"clock": {"state": "open"}}
        if route == f"{ACCOUNT}/positions":
            position = {"symbol": CONTRACT, "quantity": str(self.held)} if self.held else None
            return {"positions": {"position": position}}
        if route == f"{ACCOUNT}/balances":
            return {"balances": {"cash": {"cash_available": self.cash, "unsettled_funds": self.unsettled}}}
        if route == f"{ACCOUNT}/orders":
            return {"orders": {"order": [] if self.hide_orders else list(self.orders.values())}}
        if route.startswith(f"{ACCOUNT}/orders/"):
            return {"order": self.orders[int(route.rsplit('/', 1)[-1])]}
        raise AssertionError(route)

    def preview(self, account, fields):
        if self.before_preview:
            self.before_preview()
        return {"status": "ok", "result": True, "cost": self.cost}

    def submit(self, account, fields):
        with self.lock:
            self.submissions += 1
            order_id = self.submissions
            self.orders[order_id] = {**fields, "id": order_id, "status": "pending"}
        if self.timeout:
            raise QuoteError("Simulated timeout after Tradier accepted the order.")
        return {"id": order_id}

    def finish(self, order_id, *, filled, price=None):
        self.orders[order_id].update(status="filled" if filled else "canceled", exec_quantity=filled,
                                     avg_fill_price=price)


class SupervisedOrdersTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "live.sqlite3"
        self.api = SimulatedTradier()
        self.now = START

    def engine(self, enabled=False):
        db = self.enterContext(closing(sqlite3.connect(self.path)))
        return SupervisedOrders(self.api, LiveJournal(db), allow_submission=enabled, clock=lambda: self.now)

    def test_default_only_previews(self):
        engine = self.engine()
        proposal = engine.prepare_entry(CONTRACT, "2.13", "250")
        with self.assertRaisesRegex(QuoteError, "disabled"):
            engine.confirm(proposal, proposal.confirmation)
        self.assertEqual(self.api.submissions, 0)
        self.assertEqual(engine.reconcile(), {"status": "no_live_order"})

    def test_cap_includes_fees_and_uses_settled_cash(self):
        engine = self.engine(True)
        with self.assertRaisesRegex(QuoteError, "all-in preview cost"):
            engine.prepare_entry(CONTRACT, "2.13", "213")
        self.api.unsettled = "300"
        with self.assertRaisesRegex(QuoteError, "settled cash"):
            engine.prepare_entry(CONTRACT, "2.13", "250")
        self.assertEqual(self.api.submissions, 0)

    def test_confirmation_and_repreview(self):
        engine = self.engine(True)
        proposal = engine.prepare_entry(CONTRACT, "2.13", "250")
        with self.assertRaisesRegex(QuoteError, "did not match"):
            engine.confirm(proposal, "anything else")
        self.api.cost = "214"
        with self.assertRaisesRegex(QuoteError, "estimate changed"):
            engine.confirm(proposal, proposal.confirmation)
        self.now += timedelta(seconds=61)
        with self.assertRaisesRegex(QuoteError, "expired"):
            engine.confirm(proposal, proposal.confirmation)
        self.assertEqual(self.api.submissions, 0)

    def test_end_of_entry_window_invalidates_confirmation(self):
        self.now = START.replace(hour=11, minute=29, second=55)
        engine = self.engine(True)
        proposal = engine.prepare_entry(CONTRACT, "2.13", "250")
        self.now += timedelta(seconds=6)
        with self.assertRaisesRegex(QuoteError, "expired"):
            engine.confirm(proposal, proposal.confirmation)
        self.assertEqual(self.api.submissions, 0)

    def test_broker_tag_blocks_reentry_with_a_missing_local_journal(self):
        self.api.orders[1] = {"id": 1, "tag": "nvdalive20261130entry", "status": "filled"}
        with self.assertRaisesRegex(QuoteError, "already has an order"):
            self.engine(True).prepare_entry(CONTRACT, "2.13", "250")
        self.assertEqual(self.api.submissions, 0)

    def test_restart_recovers_lost_ack_then_confirms_open_and_closed(self):
        engine = self.engine(True)
        proposal = engine.prepare_entry(CONTRACT, "2.13", "250")
        self.api.timeout = self.api.hide_orders = True
        self.assertEqual(engine.confirm(proposal, proposal.confirmation)["status"], "submission_unconfirmed")
        restarted = self.engine(True)
        self.assertEqual(restarted.reconcile()["status"], "submission_unconfirmed")
        with self.assertRaisesRegex(QuoteError, "unresolved"):
            restarted.confirm(proposal, proposal.confirmation)
        self.assertEqual(self.api.submissions, 1)

        self.api.hide_orders = self.api.timeout = False
        self.assertEqual(restarted.reconcile()["order_id"], 1)
        self.api.finish(1, filled=1, price="2.12")
        self.assertEqual(restarted.reconcile()["status"], "awaiting_position_reconciliation")
        self.api.held = 1
        self.assertEqual(restarted.reconcile()["outcome"], "entry_filled")
        self.assertEqual(self.engine().reconcile()["status"], "open")

        exit_proposal = restarted.prepare_exit("2.05")
        self.assertEqual(restarted.confirm(exit_proposal, exit_proposal.confirmation)["order_id"], 2)
        self.api.finish(2, filled=1, price="2.05")
        self.assertEqual(self.engine().reconcile()["status"], "awaiting_position_reconciliation")
        self.api.held = 0
        self.assertEqual(self.engine().reconcile()["outcome"], "exit_filled")
        self.assertEqual(self.engine().reconcile()["status"], "flat")
        self.assertEqual(self.api.submissions, 2)

    def test_terminal_unfilled_exit_needs_a_new_confirmation(self):
        engine = self.engine(True)
        entry = engine.prepare_entry(CONTRACT, "2.13", "250")
        engine.confirm(entry, entry.confirmation)
        self.api.finish(1, filled=1, price="2.13")
        self.api.held = 1
        engine.reconcile()
        exit_order = engine.prepare_exit("2.00")
        engine.confirm(exit_order, exit_order.confirmation)
        self.api.finish(2, filled=0)
        self.assertEqual(engine.reconcile()["outcome"], "exit_unfilled")
        with self.assertRaisesRegex(QuoteError, "already has an order"):
            engine.confirm(exit_order, exit_order.confirmation)
        retry = engine.prepare_exit("1.99")
        self.assertNotEqual(retry.intent.tag, exit_order.intent.tag)
        self.assertEqual(self.api.submissions, 2)

    def test_unidentified_order_remains_unresolved_across_sessions(self):
        engine = self.engine(True)
        proposal = engine.prepare_entry(CONTRACT, "2.13", "250")
        self.api.timeout = True
        engine.confirm(proposal, proposal.confirmation)
        self.now += timedelta(days=1)
        restarted = self.engine(True)
        self.assertEqual(restarted.reconcile()["status"], "submission_unconfirmed")
        with self.assertRaisesRegex(QuoteError, "unresolved"):
            restarted.prepare_entry("NVDA261204P00142000", "2.13", "250")
        self.assertEqual(self.api.submissions, 1)

    def test_two_process_connections_race_on_the_same_journal(self):
        proposal = self.engine(True).prepare_entry(CONTRACT, "2.13", "250")
        both_validated = Barrier(2, timeout=5)
        self.api.before_preview = both_validated.wait

        def submit():
            with closing(sqlite3.connect(self.path)) as db:
                engine = SupervisedOrders(self.api, LiveJournal(db), allow_submission=True, clock=lambda: START)
                try:
                    return engine.confirm(proposal, proposal.confirmation)["status"]
                except QuoteError as exc:
                    return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(results.count("acknowledged"), 1)
        self.assertTrue(any("unresolved" in result for result in results))
        self.assertEqual(self.api.submissions, 1)

    def test_transport_blocks_real_posts_by_default(self):
        transport = TradierLive("fake_token")
        with patch.object(http.client, "HTTPSConnection") as connect:
            with self.assertRaisesRegex(QuoteError, "disabled"):
                transport.submit(ACCOUNT, {})
            with self.assertRaisesRegex(QuoteError, "disabled"):
                transport._request("POST", f"{ACCOUNT}/orders", fields={"preview": "false"})
            connect.assert_not_called()

            class Response(io.BytesIO):
                status = 200

                def getheader(self, key, default=None):
                    return default

            connection = connect.return_value
            connection.getresponse.return_value = Response(b'{"order":{"status":"ok","result":true}}')
            transport.preview(ACCOUNT, {"preview": "false"})
            method, route, body, headers = connection.request.call_args.args
            self.assertEqual((method, route), ("POST", f"/v1/{ACCOUNT}/orders"))
            self.assertEqual(parse_qs(body), {"preview": ["true"]})

            disabled = TradierLive("fake_token", allow_submission=True)
            with self.assertRaisesRegex(QuoteError, "disabled"):
                disabled.submit(ACCOUNT, {})

            with patch("tradier_supervised.LIVE_RELEASE_ALLOWS_SUBMISSION", True):
                enabled = TradierLive("fake_token", allow_submission=True)
                connection.getresponse.return_value = Response(b'{"order":{"id":1}}')
                self.assertEqual(enabled.submit(ACCOUNT, {"preview": "true"}), {"id": 1})
                self.assertEqual(parse_qs(connection.request.call_args.args[2]), {"preview": ["false"]})

    def test_journal_check_reopens_the_same_file_read_only(self):
        created = check_journal(self.path)
        self.assertEqual(created["status"], "journal_ready")
        self.assertEqual(created["live_order_records"], 0)
        self.assertFalse(created["live_submission_enabled"])
        with self.assertRaisesRegex(QuoteError, "does not match"):
            check_journal(self.path, "wrong_id")
        verified = check_journal(self.path, created["journal_id"])
        self.assertEqual(verified["status"], "journal_verified")
        self.assertEqual(verified["journal_id"], created["journal_id"])

    def test_journal_check_does_not_recreate_missing_database(self):
        with self.assertRaises(sqlite3.Error):
            check_journal(self.path, "missing_id")
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
