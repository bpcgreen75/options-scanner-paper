"""Preview the first eligible fresh NVDA signal for manual review."""

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from time import sleep

from tradier_pilot import CandleCache, ET, FRESH, SYMBOL, orders, positions, quote_is_current
from tradier_quotes import QuoteError, records
from tradier_signals import ENTRY_END, ENTRY_START, closed_bars
from tradier_supervised import (
    ACCOUNT_ENDING, LIVE_JOURNAL, TERMINAL, EntryBudgetError, LiveJournal, SupervisedOrders,
    TradierLive, now_et, number,
)


ENTRY_CAP = Decimal("250.00")
BAR_PUBLICATION_DELAY = timedelta(seconds=15)


class ReviewMarket(TradierLive):
    def candles(self, minutes, start, end):
        reply = self.request("markets/timesales", params={
            "symbol": SYMBOL, "interval": f"{minutes}min", "session_filter": "open",
            "start": start.strftime("%Y-%m-%d %H:%M"), "end": end.strftime("%Y-%m-%d %H:%M"),
        })
        return closed_bars(records(reply, "series", "data"), minutes, end)


@dataclass(frozen=True)
class Candidate:
    contract: str
    ask: Decimal
    spread: Decimal
    expires: datetime


def minutes_closed_by(moment):
    return moment.replace(second=0, microsecond=0)


def eligible_contracts(api, account, event, deadline, clock):
    confirmed = datetime.fromtimestamp(event["confirmation_close_ms"] / 1000, ET)
    occupied = {row["symbol"] for row in positions(api, account) if number(row["quantity"], "position quantity")}
    occupied.update(row.get("option_symbol") for row in orders(api, account) if row.get("status") not in TERMINAL)
    reply = api.request("markets/options/expirations", params={"symbol": SYMBOL})
    expirations = sorted({date.fromisoformat(day) for day in records(reply, "expirations", "date")})
    dates = [expiry for expiry in expirations if 2 <= (expiry - confirmed.date()).days <= 14][:2]
    option_type, letter = {"bullish": ("call", "C"), "bearish": ("put", "P")}[event["direction"]]
    for expiry in dates:
        if clock() >= deadline:
            return
        reply = api.request("markets/options/chains", params={
            "symbol": SYMBOL, "expiration": expiry.isoformat(), "greeks": "false",
        })
        as_of = clock()
        pattern = re.compile(rf"{SYMBOL}{expiry:%y%m%d}{letter}\d{{8}}")
        for quote in records(reply, "options", "option"):
            contract = quote.get("symbol") or ""
            if (contract in occupied or not pattern.fullmatch(contract)
                    or quote.get("underlying") != SYMBOL or quote.get("contract_size") != 100
                    or quote.get("option_type") != option_type):
                continue
            stamps = {}
            for side in ("bid_date", "ask_date"):
                stamp = quote.get(side)
                if type(stamp) is int and 0 < stamp < 100_000_000_000:
                    stamp *= 1000
                stamps[side] = stamp
            if not quote_is_current(stamps, as_of, event["confirmation_close_ms"]):
                continue
            try:
                bid, ask = number(quote.get("bid"), "bid"), number(quote.get("ask"), "ask")
            except QuoteError:
                continue
            if not 0 < bid <= ask or ask * 100 > ENTRY_CAP:
                continue
            spread = (ask - bid) / ((ask + bid) / 2)
            if spread <= Decimal("0.10"):
                quote_expiry = datetime.fromtimestamp(min(stamps.values()) / 1000, ET) + FRESH
                yield Candidate(contract, ask, spread, min(deadline, quote_expiry))


def review_signal(api, engine, event, deadline, clock):
    candidates = [candidate for candidate in eligible_contracts(api, engine.account, event, deadline, clock)
                  if clock() < candidate.expires]
    if not candidates:
        raise QuoteError("No fresh, two-sided NVDA option quote fit the entry cap.")
    preferred = min(candidates, key=lambda item: (item.spread, item.ask, item.contract))
    cheapest = min(candidates, key=lambda item: (item.ask, item.spread, item.contract))
    try:
        return engine.prepare_entry(preferred.contract, preferred.ask, ENTRY_CAP, deadline=preferred.expires)
    except EntryBudgetError:
        if preferred == cheapest:
            raise
        return engine.prepare_entry(cheapest.contract, cheapest.ask, ENTRY_CAP, deadline=cheapest.expires)


def emit(step, **fields):
    print(json.dumps({"step": step, **fields}, default=str), flush=True)


def watch(api, engine, *, clock=now_et, pause=sleep):
    started = clock()
    session = api.session(started.date())
    if session is None:
        emit("market_closed")
        return
    opened, closed = session
    start = datetime.combine(started.date(), ENTRY_START, ET)
    stop = min(closed, datetime.combine(started.date(), ENTRY_END, ET))
    if not opened <= started < stop:
        emit("outside_review_window", starts_et=start, stops_et=stop)
        return

    emit("watching_for_review", account_ending=ACCOUNT_ENDING, max_total_usd=ENTRY_CAP, stops_et=stop, preview_only=True)
    last_cutoff = last_report = None
    seen = set()
    with closing(sqlite3.connect(":memory:")) as db:
        cache = CandleCache(api, db, session, feed_delay=timedelta(0))
        while (now := clock()) < stop:
            as_of = now - BAR_PUBLICATION_DELAY
            cutoff = minutes_closed_by(as_of)
            if cutoff >= start and cutoff != last_cutoff:
                try:
                    _, _, signals, missing = cache.evaluate(as_of)
                    report = (cutoff, missing)
                    if report != last_report:
                        emit("scan_checked", bar_close_et=cutoff, missing_one_minute_bars=missing)
                        last_report = report
                    if not missing:
                        last_cutoff = cutoff
                    for event in signals:
                        event_id = event["event_id"]
                        confirmed = datetime.fromtimestamp(event["confirmation_close_ms"] / 1000, ET)
                        deadline = min(stop, confirmed + FRESH)
                        if event_id in seen or not started <= confirmed <= clock() < deadline:
                            continue
                        seen.add(event_id)
                        try:
                            proposal = review_signal(api, engine, event, deadline, clock)
                        except QuoteError as exc:
                            emit("review_skipped", event_id=event_id, reason=str(exc))
                            continue
                        intent = proposal.intent
                        emit("order_review_ready", event_id=event_id, signal_confirmed_et=confirmed,
                             grade=event["grade"], side=intent.side, contract=intent.contract,
                             quantity=1, limit_price=intent.limit, estimated_total_usd=proposal.estimated_cost,
                             max_total_usd=ENTRY_CAP, review_expires_et=proposal.expires, preview_only=True)
                        return
                except QuoteError as exc:
                    emit("scan_issue", reason=str(exc))
            pause(8)
    emit("finished_without_review", preview_only=True)


def main():
    token = os.getenv("TRADIER_LIVE_TOKEN", "").strip()
    if not token:
        raise QuoteError("Set TRADIER_LIVE_TOKEN in the environment.")
    api = ReviewMarket(token)
    with closing(sqlite3.connect(LIVE_JOURNAL)) as db:
        watch(api, SupervisedOrders(api, LiveJournal(db)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        emit("watch_stopped", preview_only=True)
    except QuoteError as exc:
        emit("review_incomplete", reason=str(exc), preview_only=True)
        raise SystemExit(1) from None
    except (OSError, AttributeError, KeyError, TypeError, ValueError, ArithmeticError, sqlite3.Error):
        emit("review_incomplete", reason="The review could not read the Tradier or journal data.", preview_only=True)
        raise SystemExit(1) from None
