"""Ledger views: the master ledger laid out for people to read (aec#13753).

Brian, 2026-11-16 17:27Z: "having the master ledgers and access to the master
ledgers to review are important pieces of this project". The console's
/page/books reads one views document per tenant per trading day, at
``trader/ledger/reconciliation/{tenant}/views/{day}.json``, holding three arrays:

* ``accounts`` -- the trial balance by account after the day closes: every
  ledger account's balance in cents (and shares, for the accounts that carry
  them), with ``trial_balance_cents`` beside it, which must be 0.
* ``postings`` -- every posting of the day's entries with the account's
  running balance after that entry, the entry's kind and event, and the store
  key of the document it was booked from (``source_key``).
* ``tieout`` -- cash and each instrument, ledger against broker: what ties,
  what broke today (with its exception ids) and what is still in suspense
  from an earlier day (with the gap entry and its exception ids).

And one object:

* ``pnl_today`` -- the day's P&L, from the previous journal day's close to
  this one: realised (IB's figure), the change in unrealised at settled closes,
  commissions, interest, dividends, suspense, adjustments, declared flows and
  any other account, which sum to the change in the LEDGER's own NAV (cash,
  receivables, accrued interest and shares at settled closes) to the cent. A
  day whose figures cannot be known -- the book opened that day, a held name
  has no settled close, or a ledger check other than an aging gap failed --
  is ``status: unknown`` with the reason and no figures, never zeros. It reads
  no IB NetLiquidation (`crucible_trader.broker_statement` excludes it on
  purpose) and adds no bound: it is a report, not a check.

**Derived, never of record.** Every balance is a replay of the stored
journals through :class:`crucible_trader.ledger.Ledger` (the one balance
engine) and every tie-out figure is read from the day's reconciliation view;
nothing is computed that the ledger does not already hold, except the settled
closes ``pnl_today`` values shares at (the price panel the month-end close
reads, Rule 7). So the documents
are written with a plain ``put_bytes``, not ``record_output``: they are not
books records, step 5h does not WORM-lock them, and a later run rewrites them.

**Never raises.** :func:`publish_ledger_views` is step 5d' of
``trader.reconcile``. A failure logs and returns ``None``; the job's decision,
page and metrics are exactly what they were without it. Each run also
backfills every earlier journal day that has no views document yet, and
rewrites every earlier one whose ``pnl_today`` waited only for settled closes:
the reconcile runs before the day's closes reach the price panel, so a day's
P&L becomes known on the next run.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Mapping, Sequence
from typing import cast

from crucible.calendar import is_trading_day
from crucible.keys import trader_broker_statement_key, trader_reconciliation_key
from crucible.store import Store

from crucible_trader.exception_record import EXCEPTIONS_PREFIX
from crucible_trader.ledger import (
    CASH,
    CASH_ROUNDING,
    COMMISSIONS,
    DECLARED_FLOWS,
    DIVIDEND_INCOME,
    INTEREST_FIRST_RECORDED,
    INTEREST_INCOME,
    INTEREST_RECEIVABLE,
    LEDGER_RECONCILIATION_PREFIX,
    PAPER_FUND_TENANT,
    REALIZED_GAINS,
    RECEIVABLE,
    RECONCILIATION_ADJUSTMENTS,
    SECURITIES,
    SUSPENSE_CASH,
    SUSPENSE_POSITION,
    Entry,
    Ledger,
    journal_key,
    ledger_from,
    ledger_reconciliation_key,
    load_journals,
)
from crucible_trader.month_end_close import CloseSource, market_value_cents, panel_close_source
from crucible_trader.order_intent_reconciliation import order_intent_reconciliation_key

log = logging.getLogger(__name__)

#: Under the ledger reconciliation prefix on purpose: the trader role's
#: ``WriteItsOwnLedgerReconciliationView`` grant (rewritable, derived documents)
#: and the console's read grant both name ``trader/ledger/reconciliation/*`` and
#: nothing else under ``trader/ledger/`` they could use, so a sibling prefix
#: would be AccessDenied on both sides (measured 2026-11-17). The ``views/``
#: segment keeps them out of the daily-check adapter's ``{tenant}/{day}.json``.
LEDGER_VIEWS_DIR = "views"
LEDGER_VIEWS_SCHEMA_VERSION = "ledger_views.v1"
CASH_ITEM = "USD"
_AFTER_EVERY_DAY = "9999-12-31"
_GAP_ITEM_PREFIX = "gap/"
#: Console pages the rows link to: the ids the console's adapters give a journal
#: entry (nous-ergon-ops `books-journal-entries.yaml`) and a filed exception
#: (`crucible-trading-exceptions.yaml`). Paths, so they open inside the console.
ENTRY_PAGE = "/signal/books:entry@{entry_id}"
BREAK_CARD = "/signal/crucible-trading:exception@{day}:{exception_id}"


def ledger_views_key(tenant: str, trading_day: str) -> str:
    journal_key(tenant, trading_day)  # the journal's tenant and date checks
    return f"{LEDGER_RECONCILIATION_PREFIX}{tenant}/{LEDGER_VIEWS_DIR}/{trading_day}.json"


def source_key(entry: Entry) -> str:
    """The store key of the document an entry was booked from: the day's IB
    statement for statement-sourced entries, the day's order-intent
    reconciliation (which lists the IB execution ids) for fills and
    commissions, the day's broker reconciliation for the rest, and the
    journal itself when nothing else is named."""
    source, day = entry.evidence.get("source"), entry.trading_day
    if source == "ib_statement":
        return trader_broker_statement_key(day)
    if source in ("ib_execution", "ib_commission_report"):
        return order_intent_reconciliation_key(day)
    if source is not None:
        return trader_reconciliation_key(day)
    return journal_key(entry.tenant, day)


def _rows(value: object) -> list[Mapping[str, object]]:
    return cast("list[Mapping[str, object]]", value or [])


def _ids(value: object) -> list[str]:
    return [str(i) for i in cast("list[object]", value or [])]


def _int(value: object) -> int:
    return int(cast("int", value or 0))


def _replay(
    journals: Mapping[str, Sequence[Entry]], tenant: str, day: str
) -> tuple[Ledger, list[dict[str, object]], dict[tuple[str, str], int], set[tuple[str, str]]]:
    ledger = Ledger()
    postings: list[dict[str, object]] = []
    counts: dict[tuple[str, str], int] = {}
    carries_shares: set[tuple[str, str]] = set()
    for d in sorted(x for x in journals if x <= day):
        for entry in journals[d]:
            ledger.append(entry)
            for p in entry.postings:
                key = (entry.account, p.account)
                counts[key] = counts.get(key, 0) + 1
                if p.quantity is not None:
                    carries_shares.add(key)
                if d != day:
                    continue
                postings.append(
                    {
                        "tenant": tenant,
                        "trading_day": d,
                        "entry_id": entry.entry_id,
                        "kind": entry.kind,
                        "event_ref": entry.event_ref,
                        "broker_account": entry.account,
                        "ledger_account": p.account,
                        "amount_cents": p.amount_cents,
                        "quantity": p.quantity,
                        "running_balance_cents": ledger.cents(tenant, entry.account, p.account),
                        "running_quantity": (
                            None
                            if p.quantity is None
                            else ledger.shares(tenant, entry.account, p.account)
                        ),
                        "source": entry.evidence.get("source"),
                        "source_key": source_key(entry),
                        "entry_page": ENTRY_PAGE.format(entry_id=entry.entry_id),
                        "journal_key": journal_key(tenant, d),
                        "reason": entry.evidence.get("reason"),
                        "decision_id": entry.evidence.get("decision_id"),
                        "exception_ids": _ids(entry.evidence.get("exception_ids")),
                    }
                )
    return ledger, postings, counts, carries_shares


def _accounts(
    ledger: Ledger,
    counts: Mapping[tuple[str, str], int],
    carries_shares: set[tuple[str, str]],
    tenant: str,
    day: str,
) -> list[dict[str, object]]:
    """``quantity`` is ``None`` for an account no posting has ever given shares."""
    return [
        {
            "tenant": tenant,
            "trading_day": day,
            "broker_account": broker_account,
            "ledger_account": ledger_account,
            "balance_cents": ledger.cents(tenant, broker_account, ledger_account),
            "quantity": (
                ledger.shares(tenant, broker_account, ledger_account)
                if (broker_account, ledger_account) in carries_shares
                else None
            ),
            "postings_to_date": n,
        }
        for (broker_account, ledger_account), n in sorted(counts.items())
    ]


def _open_gaps(
    reconciliation: Mapping[str, object], journals: Mapping[str, Sequence[Entry]]
) -> dict[str, list[dict[str, object]]]:
    """Gaps still in suspense, by item, with the entry that booked each."""
    by_id = {e.entry_id: e for entries in journals.values() for e in entries}
    checks = cast("Mapping[str, object]", reconciliation.get("checks") or {})
    gaps: dict[str, list[dict[str, object]]] = {}
    for row in _rows(checks.get("open_breaks")):
        entry = by_id.get(str(row.get("entry_id")))
        item = (
            entry.event_ref.removeprefix(_GAP_ITEM_PREFIX)
            if entry is not None
            else CASH_ITEM
            if row.get("kind") == "cash_gap"
            else "?"
        )
        gaps.setdefault(item, []).append(
            {
                "day": row.get("day"),
                "age": row.get("age"),
                "entry_id": row.get("entry_id"),
                "exception_ids": [] if entry is None else _ids(entry.evidence.get("exception_ids")),
            }
        )
    return gaps


def _tieout(
    reconciliation: Mapping[str, object],
    journals: Mapping[str, Sequence[Entry]],
    tenant: str,
    day: str,
    filed: Mapping[str, str],
) -> list[dict[str, object]]:
    breaks = {str(b.get("instrument")): b for b in _rows(reconciliation.get("breaks"))}
    gaps = _open_gaps(reconciliation, journals)
    suspense = cast("Mapping[str, object]", reconciliation.get("suspense") or {})
    suspense_shares = cast("Mapping[str, object]", suspense.get("shares") or {})
    ours = cast("Mapping[str, object]", reconciliation.get("ledger_positions") or {})
    theirs = cast("Mapping[str, object]", reconciliation.get("broker_positions") or {})
    rows: list[dict[str, object]] = []
    for item in [CASH_ITEM, *sorted(set(ours) | set(theirs) | (set(gaps) - {CASH_ITEM}))]:
        if item == CASH_ITEM:
            unit = "cents"
            ledger, broker = (
                reconciliation.get("ledger_cash_cents"),
                reconciliation.get("broker_cash_cents"),
            )
            in_suspense = _int(suspense.get("cash_cents"))
        else:
            unit, ledger, broker = "shares", ours.get(item, 0), theirs.get(item, 0)
            in_suspense = _int(suspense_shares.get(item))
        today = breaks.get(item)
        if today is not None:
            # The ledger as it stood before today's gap entry moved it to the broker.
            ledger = today.get("ledger")
        open_gaps = gaps.get(item, [])
        status = (
            "break_today"
            if today is not None
            else "in_suspense"
            if in_suspense or open_gaps
            else "ties"
        )
        ids: list[str] = list(
            dict[str, None].fromkeys(
                [
                    *([] if today is None else _ids(today.get("exception_ids"))),
                    *(i for gap in open_gaps for i in _ids(gap["exception_ids"])),
                ]
            )
        )
        card = next((i for i in ids if i in filed), None)
        rows.append(
            {
                "tenant": tenant,
                "trading_day": day,
                "item": item,
                "unit": unit,
                "ledger": ledger,
                "broker": broker,
                "delta": _int(broker) - _int(ledger),
                "in_suspense": in_suspense,
                # The same four figures split by unit, so a page can show cash as
                # dollars and instruments as shares in their own columns.
                **{
                    f"{name}_{unit}": figure
                    for name, figure in (
                        ("ledger", ledger),
                        ("broker", broker),
                        ("delta", _int(broker) - _int(ledger)),
                        ("in_suspense", in_suspense),
                    )
                },
                "status": status,
                "tier": None if today is None else today.get("tier"),
                "exception_ids": ids,
                "break_card": (
                    None if card is None else BREAK_CARD.format(day=filed[card], exception_id=card)
                ),
                "open_since": min((str(g["day"]) for g in open_gaps), default=None),
                "suspense_entry_ids": [str(g["entry_id"]) for g in open_gaps],
            }
        )
    return rows


#: The P&L lines, each the credit (gain positive) of the accounts it names.
#: ``unrealised_change_cents`` and ``other_cents`` are computed, not listed.
_PNL_LINES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("realised_cents", (REALIZED_GAINS,)),
    ("commissions_cents", (COMMISSIONS,)),
    ("interest_cents", (INTEREST_INCOME, INTEREST_FIRST_RECORDED)),
    ("dividends_cents", (DIVIDEND_INCOME,)),
    ("suspense_cents", (SUSPENSE_CASH, SUSPENSE_POSITION)),
    ("adjustments_cents", (RECONCILIATION_ADJUSTMENTS, CASH_ROUNDING)),
    ("declared_cash_flows_cents", (DECLARED_FLOWS,)),
)
#: The ledger's NAV: what these accounts hold, shares valued at settled closes.
_NAV_ACCOUNTS = (CASH, RECEIVABLE, INTEREST_RECEIVABLE, SECURITIES)


def _matches(account: str, names: tuple[str, ...]) -> bool:
    """``names`` ending in ``:`` are per-instrument prefixes; others exact."""
    return any(account.startswith(n) if n.endswith(":") else account == n for n in names)


def _holdings(ledger: Ledger, tenant: str, accounts: Sequence[str]) -> dict[str, int]:
    held: dict[str, int] = {}
    for account in accounts:
        for ticker, shares in ledger.positions(tenant, account).items():
            held[ticker] = held.get(ticker, 0) + shares
    return held


def _nav_before_shares(ledger: Ledger, tenant: str, accounts: Sequence[str]) -> int:
    """The ledger's NAV less its shares: cash, dividends and interest receivable."""
    return sum(
        ledger.cents(tenant, a, CASH)
        + sum(ledger.balances(tenant, a, RECEIVABLE).values())
        + ledger.cents(tenant, a, INTEREST_RECEIVABLE)
        for a in accounts
    )


def _unknown(span: Mapping[str, object], reason: str) -> dict[str, object]:
    return {"status": "unknown", "reason": reason, **span}


def _pnl_today(
    journals: Mapping[str, Sequence[Entry]],
    reconciliation: Mapping[str, object],
    *,
    tenant: str,
    day: str,
    closes: CloseSource | None,
) -> dict[str, object]:
    """``pnl_today`` of the views document (module docstring)."""
    previous = max((d for d in journals if d < day), default=None)
    span: dict[str, object] = {"from_trading_day": previous, "to_trading_day": day}
    if previous is None:
        return _unknown(span, "the book opened on this day: there is no earlier close")
    checks = cast("Mapping[str, object]", reconciliation.get("checks") or {})
    failed = sorted(
        {
            str(b.get("check"))
            for b in _rows(checks.get("breaks"))
            if b.get("check") != "break_aging"
        }
    )
    if failed:
        return _unknown(span, f"the ledger checks failed on this day: {', '.join(failed)}")
    if closes is None:
        return _unknown(span, "no settled closes were available")
    before = ledger_from({d: v for d, v in journals.items() if d <= previous})
    after = ledger_from({d: v for d, v in journals.items() if d <= day})
    accounts = sorted({e.account for d in journals if d <= day for e in journals[d]})
    market: dict[str, int] = {}
    for when, ledger in ((previous, before), (day, after)):
        held = _holdings(ledger, tenant, accounts)
        marks = dict(closes(when, sorted(held))) if held else {}
        missing = sorted(t for t in held if t not in marks)
        if missing:
            return _unknown(span, f"no settled close on {when} for {', '.join(missing)}")
        market[when] = market_value_cents(held, marks)
    lines = dict.fromkeys([name for name, _ in _PNL_LINES], 0)
    other: dict[str, int] = {}
    securities_cents = 0
    for entry in journals[day]:
        for p in entry.postings:
            line = next((name for name, names in _PNL_LINES if _matches(p.account, names)), None)
            if line is not None:
                lines[line] -= p.amount_cents
            elif p.account.startswith(SECURITIES):
                securities_cents += p.amount_cents
            elif not _matches(p.account, _NAV_ACCOUNTS):
                other[p.account] = other.get(p.account, 0) - p.amount_cents
    nav_before = _nav_before_shares(before, tenant, accounts) + market[previous]
    nav_after = _nav_before_shares(after, tenant, accounts) + market[day]
    pnl = {
        **lines,
        # The market's move on the shares held, at IB's cost for any sold:
        # shares valued at closes, less the consideration the day booked.
        "unrealised_change_cents": market[day] - market[previous] - securities_cents,
        "other_cents": sum(other.values()),
    }
    total = sum(pnl.values())
    return {
        "status": "known",
        **span,
        **pnl,
        "other_accounts": dict(sorted(other.items())),
        "total_cents": total,
        "nav_start_cents": nav_before,
        "nav_end_cents": nav_after,
        "nav_change_cents": nav_after - nav_before,
        "ties": total == nav_after - nav_before,
    }


def day_views(
    journals: Mapping[str, Sequence[Entry]],
    reconciliation: Mapping[str, object],
    *,
    tenant: str,
    day: str,
    filed: Mapping[str, str] | None = None,
    closes: CloseSource | None = None,
) -> dict[str, object]:
    """The views document of ``tenant`` on ``day``: ``journals`` holds every
    journal of the tenant (days after ``day`` are ignored), ``reconciliation``
    that day's ledger reconciliation view, ``filed`` the day each filed
    exception record was filed on, by id (a tie-out row links the first of its
    ids that has a card), and ``closes`` the settled closes ``pnl_today``
    values shares at (``None``: it is unknown)."""
    ledger, postings, counts, carries_shares = _replay(journals, tenant, day)
    return {
        "schema_version": LEDGER_VIEWS_SCHEMA_VERSION,
        "tenant": tenant,
        "trading_day": day,
        "trial_balance_cents": ledger.trial_balance(),
        "clean": reconciliation.get("clean"),
        "sources": {
            "journal": journal_key(tenant, day),
            "ledger_reconciliation": ledger_reconciliation_key(tenant, day),
            "broker_statement": trader_broker_statement_key(day),
        },
        "accounts": _accounts(ledger, counts, carries_shares, tenant, day),
        "postings": postings,
        "tieout": _tieout(reconciliation, journals, tenant, day, filed or {}),
        "pnl_today": _pnl_today(journals, reconciliation, tenant=tenant, day=day, closes=closes),
    }


def _filed(store: Store) -> dict[str, str]:
    """Every filed exception record's id, with the day it was filed on."""
    filed: dict[str, str] = {}
    for key in sorted(store.list_keys(EXCEPTIONS_PREFIX)):
        day = key[len(EXCEPTIONS_PREFIX) : -len(".json")]
        document = json.loads(store.get_bytes(key).decode("utf-8"))
        for record in _rows(cast("Mapping[str, object]", document).get("records")):
            filed.setdefault(str(record.get("exception_id")), day)
    return filed


#: The day's P&L row the reconcile records from the views document, read by
#: `crucible.daily_notice` (which states the same name).
PNL_TODAY_METRIC = "ledger_pnl_today"


def _sessions_skipped(start: str, end: str) -> list[str]:
    """The NYSE sessions strictly between ``start`` and ``end``."""
    first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    days = (first + dt.timedelta(days=n) for n in range(1, (last - first).days))
    return [d.isoformat() for d in days if is_trading_day(d)]


def pnl_today_metric(
    document: Mapping[str, object] | None, *, day: str, source_path: str, now: str
) -> dict[str, object]:
    """``ledger_pnl_today``: the views document's ``pnl_today`` total in
    dollars. ``OK`` only for a known day whose lines tie to the ledger's NAV;
    a day the ledger cannot value is ``UNREPORTED`` with its reason and no
    value, and lines that do not tie are ``FAIL``. A report, not a check: it
    pages nothing and decides nothing."""
    pnl = document.get("pnl_today") if document is not None else None
    row: dict[str, object] = {
        "name": PNL_TODAY_METRIC,
        "module": "crucible_trader.ledger_views",
        "metric_type": "operational",
        "value": None,
        "unit": "usd",
        "n_floor": 0,
        "source_path": source_path,
        "last_updated_utc": now,
    }
    if not isinstance(pnl, dict):
        return {**row, "status": "UNREPORTED", "status_reason": f"no views document for {day}"}
    pnl = cast("dict[str, object]", pnl)
    total = pnl.get("total_cents")
    if pnl.get("status") != "known" or not isinstance(total, int) or isinstance(total, bool):
        reason = str(pnl.get("reason") or "the day's P&L is not known")
        return {**row, "status": "UNREPORTED", "status_reason": reason}
    span = f"{pnl.get('from_trading_day')} to {pnl.get('to_trading_day')}"
    skipped = _sessions_skipped(str(pnl.get("from_trading_day")), str(pnl.get("to_trading_day")))
    if skipped:
        # The views block keeps the whole span; the DAILY row does not pass
        # several sessions' moves off as one day's.
        return {
            **row,
            "status": "UNREPORTED",
            "status_reason": (
                f"{span} spans more than one session: no journal for {', '.join(skipped)}"
            ),
        }
    if pnl.get("ties") is not True:
        return {
            **row,
            "value": total / 100,
            "status": "FAIL",
            "status_reason": f"{span}: the P&L lines do not tie to the ledger's NAV change",
        }
    return {**row, "value": total / 100, "status": "OK", "status_reason": span}


#: The reasons of a ``pnl_today`` that the next run can make known: the
#: reconcile runs at 16:45 New York time, before that day's settled closes are
#: in the price panel, so a day is first written with one of these and must be
#: rewritten once its closes arrive (strategy#417).
_AWAITING_CLOSES = ("no settled close on ", "no settled closes were available")


def _awaits_closes(store: Store, key: str) -> bool:
    """Whether the stored views document at ``key`` has a ``pnl_today`` that
    is unknown only for want of settled closes."""
    document: object = json.loads(store.get_bytes(key).decode("utf-8"))
    if not isinstance(document, dict):
        return False
    pnl = cast("dict[str, object]", document).get("pnl_today")
    if not isinstance(pnl, dict):
        return False
    pnl = cast("dict[str, object]", pnl)
    return pnl.get("status") == "unknown" and str(pnl.get("reason")).startswith(_AWAITING_CLOSES)


def publish_ledger_views(
    store: Store, *, day: str, tenant: str = PAPER_FUND_TENANT
) -> list[str] | None:
    """Step 5d': write ``day``'s views document, every earlier missing one,
    and every earlier one whose ``pnl_today`` waited only for settled closes.
    Returns the keys written; NEVER raises (``None`` on failure)."""
    try:
        journals = load_journals(store, tenant, before=_AFTER_EVERY_DAY)
        present = set(
            store.list_keys(f"{LEDGER_RECONCILIATION_PREFIX}{tenant}/{LEDGER_VIEWS_DIR}/")
        )
        try:
            filed = _filed(store)
        except Exception:  # noqa: BLE001 - break-card links are optional; the views are not
            log.warning("exception records unreadable; views publish without card links")
            filed = {}
        closes = panel_close_source(store)
        written: list[str] = []
        for d in sorted(x for x in journals if x <= day):
            key = ledger_views_key(tenant, d)
            view_key = ledger_reconciliation_key(tenant, d)
            if (d != day and key in present and not _awaits_closes(store, key)) or not (
                store.exists(view_key)
            ):
                continue
            reconciliation = json.loads(store.get_bytes(view_key).decode("utf-8"))
            document = day_views(
                journals, reconciliation, tenant=tenant, day=d, filed=filed, closes=closes
            )
            store.put_bytes(key, json.dumps(document, indent=2, sort_keys=True).encode("utf-8"))
            written.append(key)
    except Exception:  # noqa: BLE001 - a view must never change what the job decides or pages
        log.warning("ledger views for %s NOT published", day, exc_info=True)
        return None
    return written
