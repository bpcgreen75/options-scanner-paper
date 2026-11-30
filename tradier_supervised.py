"""Supervised one-contract NVDA orders with a separate, durable live journal."""

import argparse
import http.client
import json
import os
import re
import socket
import sqlite3
import sys
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from secrets import compare_digest, token_hex
from urllib.parse import urlencode

from tradier_pilot import CANDLES, ET, JOURNAL, Sandbox, SYMBOL, orders, positions
from tradier_quotes import HOSTS, QuoteError, records
from tradier_signals import ENTRY_END, ENTRY_START


ACCOUNT_ENDING = "8406"
APPROVAL_WINDOW = timedelta(seconds=60)
LIVE_JOURNAL = Path("/app/storage/tradier-live-supervised.sqlite3")
LIVE_RELEASE_ALLOWS_SUBMISSION = False
WORKING = {"pending", "open", "partially_filled", "pending_cancel", "accepted_for_bidding"}
TERMINAL = {"filled", "canceled", "cancelled", "rejected", "expired", "error"}
LONG_CONTRACT = re.compile(r"NVDA(\d{6})[CP]\d{8}")


def number(value, field):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise QuoteError(f"Invalid {field}.") from None
    if not result.is_finite():
        raise QuoteError(f"Invalid {field}.")
    return result


def positive(value, field):
    result = number(value, field)
    if result <= 0:
        raise QuoteError(f"{field.capitalize()} must be positive.")
    return result


def now_et():
    return datetime.now(ET)


class EntryBudgetError(QuoteError):
    """The contract's premium or estimated total exceeds what can be spent."""


class TradierLive:
    """Read and preview by default. The transport has its own submission gate."""

    def __init__(self, token, *, allow_submission=False):
        self.token = token
        self.allow_submission = LIVE_RELEASE_ALLOWS_SUBMISSION and allow_submission is True
        self.calendars = {}

    session = Sandbox.session

    def request(self, route, *, params=None):
        return self._request("GET", route, params=params)

    def account(self):
        profile = records(self.request("user/profile"), "profile", "account")
        matches = [row["account_number"] for row in profile if row.get("status") == "active"
                   and row.get("type") == "cash"
                   and re.fullmatch(r"[A-Za-z0-9]+" + ACCOUNT_ENDING, row.get("account_number") or "")]
        if len(matches) != 1:
            raise QuoteError(f"Expected a single active cash account ending in {ACCOUNT_ENDING}.")
        return f"accounts/{matches[0]}"

    def preview(self, account, fields):
        return self._request("POST", f"{account}/orders", fields=dict(fields, preview="true"))["order"]

    def submit(self, account, fields):
        if not self.allow_submission:
            raise QuoteError("Live order submission is disabled.")
        return self._request("POST", f"{account}/orders", fields=dict(fields, preview="false"))["order"]

    def _request(self, method, route, *, params=None, fields=None):
        if method == "POST":
            if not re.fullmatch(r"accounts/[A-Za-z0-9]+/orders", route):
                raise QuoteError("Invalid Tradier orders route.")
            if not (fields and (fields.get("preview") == "true"
                               or (self.allow_submission and fields.get("preview") == "false"))):
                raise QuoteError("Live order submission is disabled.")
        elif method != "GET":
            raise QuoteError("Unsupported Tradier request method.")

        path = "/v1/" + route
        if params:
            path += "?" + urlencode(params)
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if fields is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            with closing(http.client.HTTPSConnection(HOSTS["live"], timeout=10)) as connection:
                connection.request(method, path, urlencode(fields) if fields is not None else None, headers)
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise QuoteError(f"Tradier returned HTTP {response.status} for {method}.")
                    return Sandbox.decode_response(response)
        except (EOFError, OSError, ValueError, http.client.HTTPException, zlib.error) as exc:
            raise QuoteError(f"Tradier {method} request failed ({type(exc).__name__}).") from None


@dataclass(frozen=True)
class Intent:
    account: str
    day: date
    contract: str
    side: str
    limit: Decimal
    cap: Decimal | None
    tag: str

    def fields(self):
        return {"class": "option", "symbol": SYMBOL, "option_symbol": self.contract, "side": self.side,
                "quantity": "1", "type": "limit", "duration": "day", "price": format(self.limit, "f"),
                "tag": self.tag}


@dataclass(frozen=True)
class Proposal:
    intent: Intent
    estimated_cost: Decimal | None
    expires: datetime
    confirmation: str


class LiveJournal:
    """Serialize reservations and retain the broker's ID or tag across restarts."""

    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS live_sessions (
            day TEXT PRIMARY KEY, phase TEXT NOT NULL, payload TEXT NOT NULL
        )""")
        db.commit()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield

    def latest(self):
        row = self.db.execute("SELECT payload FROM live_sessions ORDER BY day DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, state):
        self.db.execute("INSERT OR REPLACE INTO live_sessions VALUES (?, ?, ?)",
                        (state["day"], state["phase"], json.dumps(state)))

    def check(self, intent):
        state = self.latest()
        if state and state["account"] != intent.account:
            raise QuoteError("The live journal belongs to a different Tradier account.")
        if intent.side == "buy_to_open":
            if state and (state["day"] >= intent.day.isoformat() or state["phase"] != "flat"):
                raise QuoteError("The live journal already has an entry for this date or an unresolved position.")
        elif (not state or state["phase"] != "open" or state["contract"] != intent.contract
              or state["day"] != intent.day.isoformat()):
            raise QuoteError("There is no matching confirmed position to close.")
        return state

    def reserve(self, intent, clock, expires):
        with self.transaction():
            now = clock()
            if now >= expires:
                raise QuoteError("This approval expired before the order was reserved.")
            state = self.check(intent)
            if intent.side == "buy_to_open":
                state = {"account": intent.account, "day": intent.day.isoformat(), "contract": intent.contract,
                         "legs": []}
            state["phase"] = "pending"
            state["outcome"] = "awaiting_broker_confirmation"
            state["legs"].append({"side": intent.side, "tag": intent.tag, "order_id": None,
                                  "submitted_day": now.date().isoformat(), "limit": str(intent.limit),
                                  "max_total": str(intent.cap) if intent.cap is not None else None})
            self._save(state)

    def update_pending(self, tag, *, order_id, phase="pending", outcome=None, **fields):
        with self.transaction():
            state = self.latest()
            if not state or state["phase"] != "pending" or state["legs"][-1]["tag"] != tag:
                return False
            leg = state["legs"][-1]
            if leg["order_id"] not in (None, order_id):
                raise QuoteError("Tradier returned conflicting order IDs for the saved attempt.")
            leg.update(order_id=order_id, **fields)
            state["phase"] = phase
            if outcome is not None:
                state["outcome"] = outcome
            self._save(state)
            return True


class SupervisedOrders:
    def __init__(self, api, journal, *, allow_submission=False, clock=now_et):
        self.api = api
        self.journal = journal
        self.account = api.account()
        self.allow_submission = allow_submission is True
        self.clock = clock

    def _held(self, contract):
        return sum(number(row["quantity"], "position quantity") for row in positions(self.api, self.account)
                   if row["symbol"] == contract)

    def _check_order(self, intent, *, deadline=None):
        now = self.clock()
        session = self.api.session(now.date())
        market = self.api.request("markets/clock")["clock"]["state"]
        if not session or not session[0] <= now < session[1] or market != "open":
            raise QuoteError("Tradier's regular session is closed.")
        self.journal.check(intent)
        entering = intent.side == "buy_to_open"
        cutoff = session[1]
        if entering:
            if now.date() != intent.day or not ENTRY_START <= now.time() < ENTRY_END:
                raise QuoteError("The current NVDA entry window is closed.")
            cutoff = min(cutoff, datetime.combine(now.date(), ENTRY_END, ET))
        if deadline is not None:
            cutoff = min(cutoff, deadline)
        if self._held(intent.contract) != (0 if entering else 1):
            raise QuoteError("Tradier's quantity for this contract does not match the proposed order.")
        current_orders = orders(self.api, self.account)
        if any(row.get("tag") == intent.tag for row in current_orders):
            raise QuoteError("Tradier already has an order with this attempt's tag.")
        if any(row.get("option_symbol") == intent.contract and row.get("status") not in TERMINAL
               for row in current_orders):
            raise QuoteError("Tradier already has a working order for this contract.")
        if entering:
            balances = self.api.request(f"{self.account}/balances")["balances"]["cash"]
            available = number(balances.get("cash_available"), "available cash")
            unsettled = number(balances.get("unsettled_funds"), "unsettled funds")
            if unsettled < 0 or available <= unsettled:
                raise QuoteError("Tradier did not report enough available settled cash.")
            budget = min(intent.cap, available - unsettled)
            if intent.limit * 100 > budget:
                raise EntryBudgetError("The option premium exceeds the approved cap or available settled cash.")
        if self.clock() >= cutoff:
            raise QuoteError("The order review expired before Tradier preview.")
        preview = self.api.preview(self.account, intent.fields())
        if preview.get("status") != "ok" or preview.get("result") is not True:
            raise QuoteError("Tradier declined the order preview.")
        cost = None
        if entering:
            cost = positive(preview.get("cost"), "all-in preview cost")
            if cost < intent.limit * 100:
                raise QuoteError("The all-in preview cost is inconsistent or exceeds the permitted amount.")
            if cost > budget:
                raise EntryBudgetError("The all-in preview cost exceeds the permitted amount.")
        return cost, cutoff

    def prepare_entry(self, contract, limit, cap, *, deadline=None):
        now = self.clock()
        match = LONG_CONTRACT.fullmatch(contract)
        if not match:
            raise QuoteError("Use a standard NVDA option symbol.")
        try:
            expiry = datetime.strptime(match[1], "%y%m%d").date()
        except ValueError:
            raise QuoteError("The NVDA option symbol contains an invalid expiration date.") from None
        if not 2 <= (expiry - now.date()).days <= 14:
            raise QuoteError("The NVDA contract must be two to fourteen days from expiration.")
        intent = Intent(self.account, now.date(), contract, "buy_to_open", positive(limit, "limit price"),
                        positive(cap, "all-in cap"), f"nvdalive{now:%Y%m%d}entry")
        return self._prepare(intent, deadline=deadline)

    def prepare_exit(self, limit):
        state = self.journal.latest()
        if not state or state["phase"] != "open":
            raise QuoteError("There is no confirmed open contract in the live journal.")
        now = self.clock()
        intent = Intent(self.account, date.fromisoformat(state["day"]), state["contract"], "sell_to_close",
                        positive(limit, "limit price"), None, f"nvdalive{now:%Y%m%d}exit{token_hex(4)}")
        return self._prepare(intent)

    def _prepare(self, intent, *, deadline=None):
        cost, cutoff = self._check_order(intent, deadline=deadline)
        now = self.clock()
        if now >= cutoff:
            raise QuoteError("The order window closed during the preview.")
        return Proposal(intent, cost, min(now + APPROVAL_WINDOW, cutoff), token_hex(4))

    def confirm(self, proposal, submitted_confirmation):
        if not self.allow_submission:
            raise QuoteError("Live order submission is disabled.")
        if not compare_digest(proposal.confirmation, submitted_confirmation.strip()):
            raise QuoteError("The confirmation did not match this specific order.")
        if self.clock() >= proposal.expires:
            raise QuoteError("This order preview expired. Request a new one.")
        intent = proposal.intent
        if intent.account != self.account:
            raise QuoteError("The confirmation is for a different account.")
        cost, cutoff = self._check_order(intent, deadline=proposal.expires)
        if cost != proposal.estimated_cost:
            raise QuoteError("The total estimate changed. Request a new preview and confirm it.")
        self.journal.reserve(intent, self.clock, min(proposal.expires, cutoff))
        try:
            reply = self.api.submit(self.account, intent.fields())
            order_id = reply.get("id")
            if type(order_id) is not int or order_id <= 0:
                raise QuoteError("Tradier did not return an order ID.")
        except (AttributeError, KeyError, OSError, TypeError, ValueError, QuoteError):
            return {"status": "submission_unconfirmed", "tag": intent.tag}
        self.journal.update_pending(intent.tag, order_id=order_id)
        return {"status": "acknowledged", "order_id": order_id, "tag": intent.tag}

    def reconcile(self):
        state = self.journal.latest()
        if state is None:
            return {"status": "no_live_order"}
        if state["account"] != self.account:
            raise QuoteError("The live journal belongs to a different Tradier account.")
        contract = state["contract"]
        if state["phase"] != "pending":
            held = self._held(contract)
            expected = 1 if state["phase"] == "open" else 0
            return {"status": state["phase"] if held == expected else "position_requires_review",
                    "outcome": state["outcome"], "contract": contract, "held": held}

        leg = state["legs"][-1]
        tag, order_id = leg["tag"], leg["order_id"]
        if order_id is None:
            matches = []
            if leg["submitted_day"] == self.clock().date().isoformat():
                matches = [row for row in orders(self.api, self.account) if row.get("tag") == tag]
            if len(matches) != 1 or type(matches[0].get("id")) is not int or matches[0]["id"] <= 0:
                return {"status": "submission_unconfirmed", "tag": tag}
            order_id = matches[0]["id"]
        reply = self.api.request(f"{self.account}/orders/{order_id}", params={"includeTags": "true"})["order"]
        if (reply.get("id") != order_id or reply.get("side") != leg["side"]
                or reply.get("option_symbol") != contract or reply.get("tag", tag) != tag
                or number(reply.get("quantity"), "order quantity") != 1):
            raise QuoteError("Tradier's order does not match the saved contract, side, quantity, and tag.")
        self.journal.update_pending(tag, order_id=order_id)
        status = reply.get("status")
        if status in WORKING:
            return {"status": "order_working", "broker_status": status, "order_id": order_id}
        if status not in TERMINAL:
            return {"status": "order_status_requires_review", "order_id": order_id}

        filled = number(reply.get("exec_quantity"), "executed quantity")
        if filled not in (0, 1) or (filled == 1) != (status == "filled"):
            raise QuoteError("Tradier returned an inconsistent executed quantity for the order.")
        entering = leg["side"] == "buy_to_open"
        expected = filled if entering else 1 - filled
        held = self._held(contract)
        if held != expected:
            return {"status": "awaiting_position_reconciliation", "order_id": order_id,
                    "expected": expected, "held": held}
        outcome = ("entry_filled" if filled else "entry_unfilled") if entering else (
            "exit_filled" if filled else "exit_unfilled")
        phase = "open" if expected else "flat"
        price = positive(reply.get("avg_fill_price"), "average fill price") if filled else None
        saved = self.journal.update_pending(tag, order_id=order_id, phase=phase, outcome=outcome,
                                            broker_status=status, fill_price=str(price) if price else None)
        return {"status": phase if saved else "state_updated_by_another_process", "outcome": outcome,
                "contract": contract, "held": held, "order_id": order_id, "fill_price": price}


def check_journal(path, expected=None):
    path = path.resolve()
    target = path if expected is None else path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(target, uri=expected is not None)) as db:
        if expected is None:
            LiveJournal(db)
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS deployment_metadata (id INTEGER PRIMARY KEY, journal_id TEXT NOT NULL)")
                db.execute("INSERT OR IGNORE INTO deployment_metadata VALUES (1, ?)", (token_hex(12),))
        row = db.execute("SELECT journal_id FROM deployment_metadata WHERE id = 1").fetchone()
        if row is None or (expected is not None and not compare_digest(row[0], expected)):
            raise QuoteError("The journal ID does not match the saved ID from before the restart.")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise QuoteError("The live journal failed SQLite's quick check.")
        count = db.execute("SELECT COUNT(*) FROM live_sessions").fetchone()[0]
    return {"status": "journal_ready" if expected is None else "journal_verified", "journal": str(path),
            "journal_id": row[0], "instance": os.getenv("RENDER_INSTANCE_ID") or socket.gethostname(),
            "live_order_records": count, "live_submission_enabled": LIVE_RELEASE_ALLOWS_SUBMISSION}


def main():
    parser = argparse.ArgumentParser(description="Preview or supervise a one-contract Tradier NVDA limit order.")
    parser.add_argument("--journal", type=Path, default=LIVE_JOURNAL)
    parser.add_argument("--enable-live", action="store_true", help="Require live authorization and confirmation.")
    commands = parser.add_subparsers(dest="action", required=True)
    entry = commands.add_parser("entry", help="Preview a buy-to-open limit order.")
    entry.add_argument("contract")
    entry.add_argument("--limit", required=True)
    entry.add_argument("--cap", required=True, help="Maximum estimated total in USD including entry fees.")
    exit_order = commands.add_parser("exit", help="Preview a sell-to-close limit order for the saved position.")
    exit_order.add_argument("--limit", required=True)
    commands.add_parser("status", help="Read and reconcile the saved order and Tradier position.")
    journal_check = commands.add_parser("journal-check", help="Check the journal locally without calling Tradier.")
    journal_check.add_argument("--expect", help="Verify the journal ID from before the restart, without writing.")
    args = parser.parse_args()

    try:
        paper_databases = (JOURNAL, CANDLES, Path("/app/storage/signals.sqlite3"))
        if args.journal.resolve() in (path.resolve() for path in paper_databases):
            raise QuoteError("Use a separate journal for live orders.")
        if args.enable_live and (not LIVE_RELEASE_ALLOWS_SUBMISSION or os.getenv("TRADIER_LIVE_SUBMISSION") != "1"):
            raise QuoteError("Live order submission is disabled in this release or environment.")
        if args.action == "journal-check":
            print(json.dumps(check_journal(args.journal, args.expect)))
            return
        token = os.getenv("TRADIER_LIVE_TOKEN", "").strip()
        if not token:
            raise QuoteError("Set TRADIER_LIVE_TOKEN in the environment.")
        if args.enable_live and args.action != "status" and not sys.stdin.isatty():
            raise QuoteError("Live order confirmation requires an interactive terminal.")

        with closing(sqlite3.connect(args.journal)) as db:
            api = TradierLive(token, allow_submission=args.enable_live)
            engine = SupervisedOrders(api, LiveJournal(db), allow_submission=args.enable_live)
            if args.action == "status":
                print(json.dumps(engine.reconcile(), default=str))
                return
            proposal = (engine.prepare_entry(args.contract, args.limit, args.cap) if args.action == "entry"
                        else engine.prepare_exit(args.limit))
            intent = proposal.intent
            print(json.dumps({"status": "preview_passed", "preview_only": not args.enable_live,
                              "account_ending": ACCOUNT_ENDING, "side": intent.side, "contract": intent.contract,
                              "quantity": 1, "limit_price": intent.limit, "cap_usd": intent.cap,
                              "estimated_total_usd": proposal.estimated_cost, "expires_et": proposal.expires},
                             default=str), flush=True)
            if args.enable_live:
                confirmation = input(f"Type {proposal.confirmation} to submit this specific REAL order: ")
                print(json.dumps(engine.confirm(proposal, confirmation), default=str), flush=True)
                print(json.dumps(engine.reconcile(), default=str))
    except QuoteError as exc:
        parser.exit(1, str(exc) + "\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "Stopped. Check status for any saved order attempt.\n")
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, sqlite3.Error):
        parser.exit(1, "Could not complete the check. Use status to review any saved order attempt.\n")


if __name__ == "__main__":
    main()
