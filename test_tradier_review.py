import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import timedelta
from unittest.mock import patch

from test_tradier_supervised import CONTRACT, START, SimulatedTradier
from tradier_quotes import QuoteError
from tradier_review import ENTRY_CAP, eligible_contracts, review_signal, watch
from tradier_supervised import LiveJournal, SupervisedOrders


ALT_CONTRACT = "NVDA261202P00140000"


class ReviewBroker(SimulatedTradier):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.previews = []
        self.price_changes = False

    def request(self, route, *, params=None):
        if route == "markets/options/expirations":
            return {"expirations": {"date": "2026-12-02"}}
        if route == "markets/options/chains":
            stamp = int(self.clock().timestamp())
            return {"options": {"option": [
                self.quote(CONTRACT, "2.49", "2.50", stamp),
                self.quote(ALT_CONTRACT, "1.20", "1.24", stamp),
                self.quote("NVDA261202P00141000", "0.89", "0.90", stamp - 180),
                self.quote("NVDA261202C00142000", "0.99", "1.00", stamp),
            ]}}
        return super().request(route, params=params)

    @staticmethod
    def quote(symbol, bid, ask, stamp):
        return {"symbol": symbol, "contract_size": 100, "underlying": "NVDA", "option_type": "put",
                "bid": bid, "ask": ask, "bid_date": stamp, "ask_date": stamp * 1000}

    def preview(self, account, fields):
        self.previews.append(fields)
        if self.price_changes:
            self.clock_advance()
        cost = "250.35" if fields["option_symbol"] == CONTRACT else "124.35"
        return {"status": "ok", "result": True, "cost": cost}


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.now = START
        self.api = ReviewBroker(self.clock)
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.engine = SupervisedOrders(self.api, LiveJournal(self.db), clock=self.clock)

    def clock(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    @staticmethod
    def event(confirmed, event_id="fresh"):
        return {"event_id": event_id, "grade": "B+", "direction": "bearish",
                "confirmation_close_ms": int(confirmed.timestamp() * 1000)}

    def test_preview_falls_back_to_a_contract_with_cost_including_fees_under_250(self):
        event = self.event(self.now)
        deadline = self.now + timedelta(seconds=90)
        candidates = list(eligible_contracts(self.api, self.engine.account, event, deadline, self.clock))
        self.assertEqual({row.contract for row in candidates}, {CONTRACT, ALT_CONTRACT})
        proposal = review_signal(self.api, self.engine, event, deadline, self.clock)
        self.assertEqual(proposal.intent.contract, ALT_CONTRACT)
        self.assertEqual(str(proposal.estimated_cost), "124.35")
        self.assertEqual(proposal.intent.cap, ENTRY_CAP)
        self.assertEqual(self.api.submissions, 0)
        self.assertIsNone(self.engine.journal.latest())

    def test_deadline_crossed_during_broker_preview_is_not_presented(self):
        self.api.price_changes = True
        self.api.clock_advance = lambda: self.advance(40)
        cutoff = self.now + timedelta(seconds=30)
        with self.assertRaisesRegex(QuoteError, "expired|closed"):
            review_signal(self.api, self.engine, self.event(self.now), cutoff, self.clock)
        self.assertEqual(len(self.api.previews), 1)
        self.assertEqual(self.api.submissions, 0)

    def test_watch_ignores_earlier_signal_and_previews_one_fresh_signal(self):
        self.advance(25)
        fresh = self.now.replace(minute=20, second=0)
        before_start = self.event(START, "old")
        fresh_event = self.event(fresh)

        def evaluate(cutoff):
            self.assertEqual(cutoff, self.now - timedelta(seconds=15))
            events = [before_start, fresh_event] if cutoff >= fresh else [before_start]
            return [], [], events, 0

        output = io.StringIO()
        with patch("tradier_review.CandleCache") as cache, redirect_stdout(output):
            cache.return_value.evaluate.side_effect = evaluate
            watch(self.api, self.engine, clock=self.clock, pause=self.advance)
        self.assertEqual(cache.call_args.kwargs["feed_delay"], timedelta(0))
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(events[0]["step"], "watching_for_review")
        self.assertEqual(events[-1]["step"], "order_review_ready")
        self.assertEqual(events[-1]["event_id"], "fresh")
        self.assertTrue(events[-1]["preview_only"])
        self.assertEqual(events[-1]["estimated_total_usd"], "124.35")
        self.assertEqual(self.api.submissions, 0)


if __name__ == "__main__":
    unittest.main()
