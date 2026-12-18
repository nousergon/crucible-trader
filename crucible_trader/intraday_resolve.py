"""Intraday resolve: cash a gap-stop exit frees during the session is put back to work the same day.

v1 → v2 trading-rule parity audit (2026-11-09), row 13. v1's rule is
`crucible-executor` `executor/intraday_resolve.py:solve_redeploy`, wired in
`executor/daemon.py`: after a hard-risk exit freed cash intraday, the optimizer
was solved again on the morning's alpha and covariance against the LIVE book,
with the stopped-out names pinned to zero, and the names it wanted more of were
bought through the normal entry triggers. Its limits, from the daemon:

* at least ``intraday_resolve_min_freed_cash_pct`` (1%) of NAV must be free;
* no re-solve at or after ``intraday_resolve_cutoff_et`` (15:30 ET): later cash
  cannot reliably fill before the 15:55 expiry;
* at most ``intraday_resolve_max_per_day`` (5) re-solves a day;
* none at all in any drawdown tier (multiplier below 1): while de-risking,
  freed cash stays cash.

**What frees cash here.** A hard-risk exit the ENGINE did not plan: the gap
stop (`crucible_trader.gap_stop`), at the session start or on an intraday poll.
The loss floor and the drawdown ladder reach the engine as forced exits
(`crucible_trader.hard_risk`), so the morning solve already spent their cash.

**The re-solve is the engine's own** (`construction.construct_target_book`,
handed to the router by the session as a :data:`Resolver`): the same S champion,
recorded session inputs and parameters as the morning book, the account's held
book NOW as the starting weights, and every name stopped out today pinned to
zero as a forced exit. Nothing here sizes a weight. This module only decides
whether a re-solve may run (:meth:`IntradayResolve.gate`) and turns the
re-solved book into buys (:func:`redeploy_buys`):

* only buys, toward the re-solved target, never past it, and in total never
  more than the cash that is free;
* never a name stopped out today, forced or locked out by the hard-risk layer,
  or already given its one order today (the router's idempotency key);
* never a resize inside the engine's own rebalance band;
* each clipped to the per-order cap. The router's per-session cap, cash ledger
  and kill switch apply to every one, as to any timed buy.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from collections.abc import Callable, Collection, Mapping

from crucible_trader.construction import TargetBook
from crucible_trader.entry_timing import NYSE_ZONE
from crucible_trader.hard_risk import HardRiskDecision

__all__ = [
    "DEFAULT_CUTOFF_ET",
    "DEFAULT_MAX_PER_DAY",
    "DEFAULT_MIN_FREED_PCT",
    "REDEPLOY_SOURCE",
    "IntradayResolve",
    "RedeployBuy",
    "Resolver",
    "redeploy_buys",
    "suppressed_by",
]

#: v1's ``intraday_resolve_min_freed_cash_pct``: the free cash, as a share of the book.
DEFAULT_MIN_FREED_PCT = 0.01
#: v1's ``intraday_resolve_cutoff_et``: no re-solve at or after it.
DEFAULT_CUTOFF_ET = dt.time(15, 30)
#: v1's ``intraday_resolve_max_per_day``.
DEFAULT_MAX_PER_DAY = 5
#: v1's ``sizing_source`` for a redeploy buy, and this rule's id.
REDEPLOY_SOURCE = "intraday_resolve"

#: The engine re-solve: (held weights now, names pinned to zero) -> the re-solved book.
Resolver = Callable[[Mapping[str, float], frozenset[str]], TargetBook]


def suppressed_by(decision: HardRiskDecision | None) -> str | None:
    """Why a re-solve may not add exposure this session, or None.

    Any drawdown tier suppresses it, as in v1. A session with no hard-risk
    decision has no measured tier, and a redeploy only ever adds exposure, so
    it is suppressed too rather than assumed safe.
    """
    if decision is None:
        return "suppressed: the session has no hard-risk decision, so its drawdown tier is unknown"
    if decision.circuit_breaker:
        return "suppressed: the drawdown circuit breaker is engaged"
    if decision.buy_multiplier < 1.0:
        return f"suppressed: drawdown tier (buy multiplier {decision.buy_multiplier:g})"
    return None


@dataclasses.dataclass(frozen=True)
class RedeployBuy:
    """One buy toward the re-solved book."""

    symbol: str
    shares: int
    price: float
    target_weight: float

    def to_document(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def redeploy_buys(
    book: TargetBook,
    *,
    positions: Mapping[str, int],
    price: Callable[[str], float | None],
    free_cash: float,
    skip: Collection[str],
    band_usd: float,
    max_order_notional_usd: float,
) -> tuple[RedeployBuy, ...]:
    """The buys that move the held book toward the re-solved ``book`` with ``free_cash``.

    Largest shortfall first, so the cash goes where the engine wants it most.
    A name is bought only when its shortfall exceeds ``band_usd`` (the engine's
    band), at whole shares, never past its target, and the buys together never
    spend more than ``free_cash``. A name in ``skip``, or with no usable price,
    is never bought.
    """
    tickers = book.universe.tickers
    sentinels = {tickers[book.universe.benchmark_idx], tickers[book.universe.cash_idx]}
    shortfalls: list[tuple[float, str, float, float]] = []
    for symbol, weight in book.weights.items():
        if symbol in sentinels or symbol in skip or not weight > 0:
            continue
        quote = price(symbol)
        if quote is None or not (math.isfinite(quote) and quote > 0):
            continue
        short = weight * book.portfolio_notional_usd - positions.get(symbol, 0) * quote
        if short > band_usd:
            shortfalls.append((short, symbol, quote, weight))
    left = free_cash
    buys: list[RedeployBuy] = []
    for short, symbol, quote, weight in sorted(shortfalls, key=lambda s: (-s[0], s[1])):
        shares = math.floor(min(short, left, max_order_notional_usd) / quote)
        if shares <= 0:
            continue
        left -= shares * quote
        buys.append(RedeployBuy(symbol, shares, quote, weight))
    return tuple(buys)


def _stamp(at: dt.datetime) -> str:
    return at.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class IntradayResolve:
    """The day's re-solve state: whether one is owed, how many ran, and what each did.

    A filled gap exit makes a re-solve DUE (:meth:`exited`) and adds the name to
    the day's stopped-out set. While due, :meth:`gate` is asked on every poll;
    a re-solve that runs (whatever it bought, or if it failed) is counted and
    clears the due flag (:meth:`ran`), so it runs again only after a NEW exit --
    v1's coalescing of same-tick stops. A due re-solve the gate holds stays due:
    the cash may become free once a waiting buy is dropped or a sell fills.
    """

    def __init__(
        self,
        *,
        suppressed: str | None,
        notional_usd: float,
        min_freed_pct: float = DEFAULT_MIN_FREED_PCT,
        cutoff_et: dt.time = DEFAULT_CUTOFF_ET,
        max_per_day: int = DEFAULT_MAX_PER_DAY,
    ) -> None:
        if not (math.isfinite(notional_usd) and notional_usd > 0):
            raise ValueError(f"notional_usd must be positive, got {notional_usd!r}")
        self.suppressed = suppressed
        self.notional_usd = notional_usd
        self.min_freed_usd = min_freed_pct * notional_usd
        self.cutoff_et = cutoff_et
        self.max_per_day = max_per_day
        self.due = False
        self.count = 0
        self.stopped_out: set[str] = set()
        self.held_back: str | None = None
        self.runs: list[dict[str, object]] = []

    def exited(self, symbols: Collection[str]) -> None:
        """A gap exit of ``symbols`` filled: their cash is free, and they are not rebought today."""
        if symbols:
            self.stopped_out.update(symbols)
            self.due = True

    def gate(self, now: dt.datetime, *, free_cash: float) -> bool:
        """True when a due re-solve may run now; otherwise :attr:`held_back` says why."""
        if not self.due:
            return False
        if self.suppressed is not None:
            reason = self.suppressed
        elif self.count >= self.max_per_day:
            reason = f"the day's {self.max_per_day} re-solves are used"
        elif now.astimezone(NYSE_ZONE).time() >= self.cutoff_et:
            reason = f"past the {self.cutoff_et:%H:%M} ET cutoff"
        elif free_cash < self.min_freed_usd:
            reason = (
                f"${free_cash:,.2f} free is under the ${self.min_freed_usd:,.2f} minimum "
                f"({self.min_freed_usd / self.notional_usd:.0%} of the book)"
            )
        else:
            self.held_back = None
            return True
        self.held_back = reason
        return False

    def ran(
        self,
        now: dt.datetime,
        *,
        free_cash: float,
        outcome: str,
        buys: Collection[RedeployBuy] = (),
    ) -> None:
        """Count a re-solve and record what it did; it is no longer due."""
        self.count += 1
        self.due = False
        self.runs.append(
            {
                "at_utc": _stamp(now),
                "free_cash_usd": round(free_cash, 2),
                "pinned_to_zero": sorted(self.stopped_out),
                "outcome": outcome,
                "buys": [buy.to_document() for buy in buys],
            }
        )

    def document(self) -> dict[str, object]:
        return {
            "rule": REDEPLOY_SOURCE,
            "min_freed_usd": round(self.min_freed_usd, 2),
            "cutoff_et": f"{self.cutoff_et:%H:%M}",
            "max_per_day": self.max_per_day,
            "suppressed": self.suppressed,
            "due": self.due,
            "held_back": self.held_back,
            "stopped_out": sorted(self.stopped_out),
            "runs": list(self.runs),
        }
