"""The day's P&L in the ledger views (``pnl_today``, alpha-engine-config-I12024).

The lines must sum to the change in the ledger's own NAV to the cent, and a day
whose figures cannot be known says so with a reason, never with zeros.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from crucible.store import LocalStore

from crucible_trader.ledger import (
    CASH,
    COMMISSIONS,
    DIVIDEND_INCOME,
    INTEREST_INCOME,
    INTEREST_RECEIVABLE,
    OPENING,
    PAPER_FUND_TENANT,
    REALIZED_GAINS,
    RECEIVABLE,
    SECURITIES,
    SHARE_ADJUSTMENTS,
    SUSPENSE_CASH,
    Entry,
    Posting,
)
from crucible_trader.ledger_views import (
    PNL_TODAY_METRIC,
    day_views,
    ledger_views_key,
    pnl_today_metric,
)
from crucible_trader.reconciliation_job import record_pnl_today

T, A = PAPER_FUND_TENANT, "DU1"
D1, D2 = "2026-12-21", "2026-12-22"
CLOSES = {D1: {"AAA": 31.00}, D2: {"AAA": 32.50}}


def entry(day, kind, ref, *postings):
    evidence = {"source": "test", "exception_ids": ["ex-1"], "decision_id": "dec-1"}
    return Entry(T, A, day, kind, ref, postings, evidence)


OPENED = (
    entry(D1, "opening_balance", "open", Posting(CASH, 100_000), Posting(OPENING, -100_000)),
    entry(D1, "fill", "b1", Posting(CASH, -30_000), Posting(SECURITIES + "AAA", 30_000, 10)),
)
#: D2: sell 4 at 32.50 (IB cost 30.00, so IB realised 10.00), pay 1.00
#: commission, accrue 0.25 interest, recognise a 0.50 dividend, and find 2.50
#: more cash at IB than the ledger holds.
DAY = (
    entry(
        D2,
        "fill",
        "s1",
        Posting(CASH, 13_000),
        Posting(SECURITIES + "AAA", -12_000, -4),
        Posting(REALIZED_GAINS + "AAA", -1_000),
    ),
    entry(D2, "commission", "s1", Posting(COMMISSIONS, 100), Posting(CASH, -100)),
    entry(
        D2, "interest_accrual", "i", Posting(INTEREST_RECEIVABLE, 25), Posting(INTEREST_INCOME, -25)
    ),
    entry(
        D2,
        "dividend_receivable",
        "d",
        Posting(RECEIVABLE + "AAA", 50),
        Posting(DIVIDEND_INCOME + "AAA", -50),
    ),
    entry(D2, "cash_gap", "gap/USD", Posting(CASH, 250), Posting(SUSPENSE_CASH, -250)),
)
JOURNALS = {D1: OPENED, D2: DAY}


def closes(day, tickers):
    return {t: CLOSES[day][t] for t in tickers if t in CLOSES.get(day, {})}


def pnl(journals=JOURNALS, day=D2, recon=None, source=closes):
    recon = {"checks": {"breaks": [], "open_breaks": []}} if recon is None else recon
    return day_views(journals, recon, tenant=T, day=day, closes=source)["pnl_today"]


def test_the_lines_sum_to_the_ledgers_nav_change():
    today = pnl()
    assert today["status"] == "known"
    assert (today["from_trading_day"], today["to_trading_day"]) == (D1, D2)
    assert {k: today[k] for k in today if k.endswith("_cents") and not k.startswith("nav")} == {
        "realised_cents": 1_000,
        "commissions_cents": -100,
        "interest_cents": 25,
        "dividends_cents": 50,
        "suspense_cents": 250,
        "adjustments_cents": 0,
        "declared_cash_flows_cents": 0,
        # 6 held moved 31.00 -> 32.50 (+9.00); 4 sold at IB's 30.00 cost were
        # marked at 31.00 the day before (-4.00).
        "unrealised_change_cents": 500,
        "other_cents": 0,
        "total_cents": 1_725,
    }
    # NAV: 700.00 cash + 310.00 shares, then 831.50 + 0.50 + 0.25 + 195.00.
    assert (today["nav_start_cents"], today["nav_end_cents"]) == (101_000, 102_725)
    assert today["nav_change_cents"] == today["total_cents"]
    assert today["ties"] is True


def test_an_account_no_line_names_is_its_own_line_and_still_ties():
    moved = entry(
        D2,
        "adjustment",
        "a",
        Posting(SECURITIES + "AAA", 0, 1),
        Posting(SHARE_ADJUSTMENTS + "AAA", 0, -1),
    )
    granted = entry(D2, "adjustment", "b", Posting(CASH, 300), Posting(OPENING, -300))
    today = pnl({D1: OPENED, D2: (*DAY, moved, granted)})
    assert today["other_accounts"] == {OPENING: 300, SHARE_ADJUSTMENTS + "AAA": 0}
    assert today["other_cents"] == 300
    assert today["ties"] is True


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"journals": {D1: OPENED}, "day": D1}, "the book opened on this day"),
        (
            {
                "recon": {
                    "checks": {"breaks": [{"check": "completeness"}, {"check": "break_aging"}]}
                }
            },
            "the ledger checks failed on this day: completeness",
        ),
        ({"source": None}, "no settled closes were available"),
        ({"source": lambda day, tickers: {}}, f"no settled close on {D1} for AAA"),
        (
            {"source": lambda day, tickers: closes(day, tickers) if day == D1 else {}},
            f"no settled close on {D2} for AAA",
        ),
    ],
)
def test_a_day_that_cannot_be_known_says_why_and_shows_no_figures(kwargs, reason):
    today = pnl(**kwargs)
    assert today["status"] == "unknown"
    assert today["reason"].startswith(reason)
    assert not any(k.endswith("_cents") for k in today)


def test_a_day_with_nothing_held_needs_no_close():
    cash_only = {D1: OPENED[:1], D2: (DAY[1],)}
    today = pnl(cash_only, source=lambda day, tickers: {})
    assert today["status"] == "known"
    assert today["total_cents"] == today["nav_change_cents"] == -100


NOW = "2026-12-22T23:00:00Z"


def metric(document):
    return pnl_today_metric(document, day=D2, source_path="views/x.json", now=NOW)


def test_the_metric_carries_a_tied_total_in_dollars():
    row = metric({"pnl_today": pnl()})
    assert (row["name"], row["status"], row["value"], row["unit"]) == (
        PNL_TODAY_METRIC,
        "OK",
        17.25,
        "usd",
    )


def test_an_unknown_day_is_unreported_with_its_reason_and_no_value():
    row = metric({"pnl_today": pnl(source=lambda day, tickers: {})})
    assert (row["status"], row["value"]) == ("UNREPORTED", None)
    assert "no settled close" in str(row["status_reason"])
    assert metric(None)["status"] == "UNREPORTED"


def test_a_span_that_skips_a_session_is_not_a_days_pnl():
    # 2026-12-21 is a session with no journal: the views span 12-18 to 12-22.
    spanned = {**pnl(), "from_trading_day": "2026-12-18"}
    row = metric({"pnl_today": spanned})
    assert (row["status"], row["value"]) == ("UNREPORTED", None)
    assert "no journal for 2026-12-21" in str(row["status_reason"])


def test_lines_that_do_not_tie_fail():
    assert metric({"pnl_today": {**pnl(), "ties": False}})["status"] == "FAIL"


def test_the_reconcile_records_the_row_and_never_raises(tmp_path):
    store = LocalStore(tmp_path)
    recorded: list[dict[str, object]] = []
    ctx = SimpleNamespace(store=store, record_metric=recorded.append)
    now = NOW
    key = ledger_views_key(T, D2)
    record_pnl_today(ctx, day=D2, now=now, written=[])  # no views document
    store.put_bytes(key, b"{not json")
    record_pnl_today(ctx, day=D2, now=now, written=[key])  # an unreadable one
    store.put_bytes(key, json.dumps({"pnl_today": pnl()}).encode())
    record_pnl_today(ctx, day=D2, now=now, written=None)  # this run's refresh failed
    record_pnl_today(ctx, day=D2, now=now, written=[key])
    assert [r["status"] for r in recorded] == ["UNREPORTED"] * 3 + ["OK"]


def test_a_failure_to_record_never_reaches_the_job(tmp_path):
    def refuse(_row: dict[str, object]) -> None:
        raise RuntimeError("metric sink refused")

    ctx = SimpleNamespace(store=LocalStore(tmp_path), record_metric=refuse)
    record_pnl_today(ctx, day=D2, now=NOW, written=None)  # logs, does not raise


def test_the_row_carries_the_newest_known_day_when_today_waits_for_its_closes(tmp_path):
    # The reconcile runs before the day's closes reach the panel, so the row
    # read "unknown" every day; the day before, just rewritten, is known.
    store = LocalStore(tmp_path)
    recorded: list[dict[str, object]] = []
    ctx = SimpleNamespace(store=store, record_metric=recorded.append)
    d3 = "2026-12-23"
    earlier, today = ledger_views_key(T, D2), ledger_views_key(T, d3)
    store.put_bytes(earlier, json.dumps({"pnl_today": pnl()}).encode())
    waiting = {"status": "unknown", "reason": f"no settled close on {d3} for AAA"}
    store.put_bytes(today, json.dumps({"pnl_today": waiting}).encode())
    record_pnl_today(ctx, day=d3, now=NOW, written=[earlier, today])
    assert (recorded[0]["status"], recorded[0]["status_reason"]) == ("OK", f"{D1} to {D2}")
    assert recorded[0]["source_path"] == earlier


def test_a_rerun_that_finds_the_day_before_known_records_the_same_row(tmp_path):
    # The rerun's step 5d' writes only today's document: the day before is
    # already known, so it is not rewritten, and the row must not regress.
    store = LocalStore(tmp_path)
    recorded: list[dict[str, object]] = []
    ctx = SimpleNamespace(store=store, record_metric=recorded.append)
    d3 = "2026-12-23"
    earlier, today = ledger_views_key(T, D2), ledger_views_key(T, d3)
    store.put_bytes(earlier, json.dumps({"pnl_today": pnl()}).encode())
    waiting = {"status": "unknown", "reason": f"no settled close on {d3} for AAA"}
    store.put_bytes(today, json.dumps({"pnl_today": waiting}).encode())
    record_pnl_today(ctx, day=d3, now=NOW, written=[earlier, today])
    record_pnl_today(ctx, day=d3, now=NOW, written=[today])
    assert recorded[0] == recorded[1]
    assert recorded[1]["status"] == "OK"
