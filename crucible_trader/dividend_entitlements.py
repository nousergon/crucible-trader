"""Declared dividend entitlements, and the dividends still owed by the broker.

**Declared entitlements.** A dividend is paid on the shares held at its record
date (:mod:`crucible_trader.corporate_action_feed`), read from the trader's own
stored broker statement for that session. A dividend whose record date is
BEFORE the trader's first stored statement has no such statement, and its
entitlement was left unresolved: on 2026-10-30 SPY's dividend (ex-date
2026-09-18, record session 2026-09-17, first stored statement 2026-10-09)
failed the reconcile as `corporate_action_check_incomplete`.

Brian's ruling (2026-10-30, "can't you just back into it?"): DERIVE the
entitlement rather than ask for it. Each entry in
the store's ``dividend_entitlements`` declaration names the shares held at the record session,
where they were read, and is marked ``estimated``. It is then CROSS-CHECKED by
the credit itself: the owed amount (shares x amount per share) must agree with
the cash the broker credits to the cent band, or the credit is an unexplained
`cash_delta` -- a derived entitlement never confirms itself.

**Owed dividends.** :func:`owed_dividends` collects, from the stored
reconciliation results, every dividend the broker had not applied on its pay
date and has not credited since, plus every declared entitlement whose pay date
has passed and was not credited. The reconciler matches a later credit against
them (:class:`~crucible_trader.reconciliation.OwedDividend`).

**Declared waivers** (`alpha-engine-config-I12024`). An owed dividend the
broker will never credit would fail every reconcile from
:data:`~crucible_trader.reconciliation.OWED_DIVIDEND_MAX_DAYS` until it ages
out of :data:`OWED_LOOKBACK_DAYS`. Measured 2026-11-09: IB's paper account
credited neither MU's 2026-10-29 dividend (11.85, 79 shares held at the
2026-10-13 record session) nor SPY's 2026-10-30 one (18.89) -- broker cash
agreed with fills and interest alone on every session from each pay date to
2026-11-09. Each entry in the store's ``dividend_waivers`` declaration names one owed dividend
by ticker, pay date and EXACT amount, with the ruling, its date and the
evidence. A waiver takes the dividend out of the owed list and the reconciler
records it as ``dividends_waived`` (:class:`~crucible_trader.reconciliation.DividendWaiver`);
an amount off by a cent is refused, and a dividend nobody waived still fails.

**Declared early credits.** IB's paper account has credited a dividend weeks
BEFORE its pay date, as cash the ledger could not explain until a reviewer
cleared it to dividend income. On the pay date the scan lists the dividend
again. Each entry in the store's ``early_dividend_credits`` declaration names
one such dividend by ticker, pay date and EXACT amount;
:func:`without_early_credits` takes it out of that day's corporate actions, so
neither the reconciler nor the ledger expects the cash or books the income a
second time. The reconciliation records it as
``dividends_credited_early``.

The three declarations name tickers, exact amounts and rulings, so they live
in the private strategy tree and are read from the store
(:mod:`crucible.ledger_declarations`, which also checks them before they are
published); none ships in this package.

The ledger books nothing for a waiver: a dividend's receivable is booked on its
pay date, and both waived pay dates precede the paper ledger's 2026-11-03
opening, so there is no receivable to write off. A waiver for a dividend whose
receivable IS on the ledger needs a write-off entry first.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from collections.abc import Mapping
from typing import cast

from crucible.ledger_declarations import DeclaredEarlyCredit as EarlyCredit
from crucible.ledger_declarations import (
    DeclaredEntitlement,
    LedgerDeclarationError,
    read_early_credits,
    read_entitlements,
    read_waivers,
)
from crucible.store import Store

from crucible_trader.reconciliation import (
    CorporateAction,
    CorporateActionSet,
    DividendWaiver,
    OwedDividend,
)

#: The first session whose stored result is read for owed dividends. Results
#: before it predate the corporate-action source (every instrument was
#: unresolved, so no dividend was ever expected and none can be owed).
OWED_BOOTSTRAP_FROM = "2026-10-29"

#: How far back the stored results are read. Past
#: :data:`~crucible_trader.reconciliation.OWED_DIVIDEND_MAX_DAYS` an owed
#: dividend is already a finding every day, so a longer look-back adds nothing.
OWED_LOOKBACK_DAYS = 31

#: The detail line a pre-``dividends_unpaid`` result wrote for an unpaid
#: dividend (`reconciliation.reconcile`). Read only for those results.
_LEGACY_UNPAID = re.compile(
    r"cash is short exactly the (?P<ticker>\S+) dividend \((?P<amount>[0-9.]+)\)"
)


def load_declared_entitlements(store: Store) -> dict[tuple[str, str], DeclaredEntitlement]:
    """The declared entitlements keyed by ``(ticker, pay_date)``."""
    return {entry.dividend: entry for entry in read_entitlements(store)}


def load_declared_waivers(store: Store) -> tuple[DividendWaiver, ...]:
    """The declared dividend waivers. A malformed document is raised, never skipped."""
    return tuple(
        DividendWaiver(
            ticker=w.ticker,
            pay_date=w.pay_date,
            amount_usd=w.amount_usd,
            ruling=w.ruling,
            ruled_on=w.ruled_on,
            evidence=w.evidence,
        )
        for w in read_waivers(store)
    )


def load_declared_early_credits(store: Store) -> tuple[EarlyCredit, ...]:
    """The declared early credits. A malformed document is raised, never skipped."""
    return read_early_credits(store)


def early_credit_document(credit: EarlyCredit) -> dict[str, object]:
    """The row the day's reconciliation records for a credit it removed."""
    return {
        "ticker": credit.ticker,
        "pay_date": credit.pay_date,
        "amount_usd": credit.amount_usd,
        "credited_on": credit.credited_on,
        "ruling": credit.ruling,
    }


def without_early_credits(
    actions: CorporateActionSet, *, day: str, early: tuple[EarlyCredit, ...]
) -> tuple[CorporateActionSet, tuple[EarlyCredit, ...]]:
    """``actions`` less each pay-date dividend the broker already credited early.

    Matched by ticker, pay date (today) and the EXACT amount the action implies;
    an amount off by more than a cent is refused
    (:class:`~crucible.ledger_declarations.LedgerDeclarationError`), because a
    declaration covers one known dividend, never whatever pays under its key.
    The ticker stays resolved: its dividend is settled, not unknown.
    Returns the set to reconcile and book, and the credits it removed, which the
    day's reconciliation document records so nothing is dropped unseen.
    """
    due = {c.ticker: c for c in early if c.pay_date == day}
    if not due:
        return actions, ()
    kept: list[CorporateAction] = []
    removed: list[EarlyCredit] = []
    for action in actions.actions:
        credit = due.get(action.ticker)
        if credit is None or action.kind != "cash_dividend":
            kept.append(action)
            continue
        implied = round((action.amount_per_share or 0.0) * (action.entitled_shares or 0), 2)
        if abs(implied - credit.amount_usd) > 0.01:
            raise LedgerDeclarationError(
                f"early credit {credit.dividend} declares {credit.amount_usd:.2f} but the "
                f"{action.ticker} dividend paying today implies {implied:.2f}"
            )
        removed.append(credit)
    return dataclasses.replace(actions, actions=tuple(kept)), tuple(removed)


def declared_owed(entry: DeclaredEntitlement) -> OwedDividend:
    """The owed amount a declared entitlement implies, marked estimated."""
    return OwedDividend(
        ticker=entry.ticker,
        pay_date=entry.pay_date,
        amount_usd=round(entry.entitled_shares * entry.amount_per_share, 2),
        entitlement_source=f"declared: {entry.source}",
        estimated=True,
    )


def _owed_from_document(document: Mapping[str, object], day: str) -> list[OwedDividend]:
    if "dividends_unpaid" in document:
        return [
            OwedDividend(
                ticker=str(row["ticker"]),
                pay_date=str(row["pay_date"]),
                amount_usd=float(cast("float", row["amount_usd"])),
                entitlement_source=str(row.get("entitlement_source") or ""),
                estimated=bool(row.get("estimated")),
            )
            for row in cast("list[dict[str, str | float | bool]]", document["dividends_unpaid"])
        ]
    owed: list[OwedDividend] = []
    for row in cast("list[dict[str, object]]", document.get("discrepancies") or []):
        match = _LEGACY_UNPAID.search(str(row.get("detail") or ""))
        if row.get("klass") == "corporate_action" and match:
            owed.append(OwedDividend(match["ticker"], day, float(match["amount"])))
    return owed


def owed_dividends(
    results: Mapping[str, Mapping[str, object]],
    *,
    today: str,
    declared: Mapping[tuple[str, str], DeclaredEntitlement],
) -> tuple[OwedDividend, ...]:
    """Dividends still owed by the broker before ``today``.

    ``results`` maps a session to its stored reconciliation document. Only
    sessions from :data:`OWED_BOOTSTRAP_FROM`, within :data:`OWED_LOOKBACK_DAYS`
    and before ``today`` are read.
    """
    floor = max(
        OWED_BOOTSTRAP_FROM,
        (dt.date.fromisoformat(today) - dt.timedelta(days=OWED_LOOKBACK_DAYS)).isoformat(),
    )
    candidates: dict[tuple[str, str], OwedDividend] = {}
    credited: set[tuple[str, str]] = set()
    for day in sorted(results):
        if not floor <= day < today:
            continue
        document = results[day]
        for owed in _owed_from_document(document, day):
            candidates.setdefault(owed.key, owed)
        for row in cast("list[dict[str, object]]", document.get("dividend_credits") or []):
            credited.add((str(row["ticker"]), str(row["pay_date"])))
    for key, entry in declared.items():
        if key[1] < today and key[1] >= floor:
            # A declared entitlement replaces nothing a stored result recorded.
            candidates.setdefault(key, declared_owed(entry))
    return tuple(owed for key, owed in sorted(candidates.items()) if key not in credited)
