"""The catastrophic gap stop: a held name priced 15% or more below its last close is sold whole.

v1 → v2 trading-rule parity audit (2026-11-09), row 2. v1's rule is
`crucible-executor` `executor/intraday_exit_manager.py:check_catastrophic_gap`:
EXIT a held name in full when its price is at least ``catastrophic_gap_stop_pct``
(0.15, `strategies/config.py`) below its ``gap_reference_price`` -- the most
recent close when the session was planned. It was the only intraday exit v1
kept under the optimizer, and it fired whatever the book wanted.

Here it runs when the session plans its orders (`order_router.PaperOrderRouter.
batches`, 09:35 ET): every held name is priced, and each one that breaches is
planned as a full SELL and any BUY of it is dropped. With timed orders (#150:
sells wait for an intraday exit trigger) a gap exit does NOT wait: it is the
session's first batch, sent at once; with immediate timing it leads the opening
sells. So it goes out through the same kill-switch-checked path as every other
sell, before any buy, and it overrides the book: a gap exit is hard risk, which
outranks eligibility, the optimizer and timing.

**The reference is the book day's close** from the price panel compiled for it
(`simulated_broker.PanelCloseSource`) -- the close the session was planned on,
exactly v1's ``gap_reference_price``. **The price must be live.** A name the
router could only price from that same close (`order_router.CloseFallbackQuote`)
has no measurable gap and is recorded ``unpriced``, never read as a 0% drop.

**Every check is recorded**, fired or not, at :func:`gap_stop_key` before any
order is sent -- the counterfactual drop of the names it watched and did not
stop is the cohort v1 never kept (config#846). An exit carries the reason
:data:`GAP_STOP_EXIT`, v1's own string, so the hard-risk layer's re-entry
lockout can read it as one more hard-exit reason.

**It is re-checked all session** (`v1_rules_guard` row ``gap_stop_intraday``;
v1's `PriceMonitor` polled every 60 s). With timed orders (the default), every
held name the session-start check priced against a reference close and did not
stop is watched by :class:`IntradayGapWatch` on the session's streaming quotes,
once per poll (:attr:`~crucible_trader.entry_timing.EntryTimingParams.poll_interval_s`,
v1's 60 s), until the 15:55 ET expiry. A name that crosses the threshold is sold
whole at once under :data:`GAP_STOP_INTRADAY_EXIT`: a sell of it still waiting
for its trigger is resized to the whole holding and released, a buy of it still
waiting is dropped, and a name the book left alone gains a full exit. The session
keeps polling after its last order goes, so on a day whose orders all go early it
now runs to the expiry.

**Declared limits.** (1) One order per name per trading day is the router's
idempotency key, so a name whose order already went today (a trim, a buy, an
adopted order) cannot be sent a second one: the fire is recorded ``not sent``
and logged, and the standing broker-side GTC stop (20% below) stays its backstop.
(2) Nothing polls after the 15:55 expiry; the broker stop covers the last
minutes. (3) With immediate timing (``CRUCIBLE_TRADER_ENTRY_TIMING=immediate``)
nothing is streamed, so the gap is checked only at the session start. (4) A name
with no reference close is never watched (``no_reference``), and a name with
no streamed last price is skipped on that poll, never read as a 0% drop.
(5) The threshold is the session-start one: switching the gap stop off
(:data:`~crucible_trader.order_router.GAP_STOP_VAR`) switches off both.

Every intraday poll is recorded on the same document, under ``intraday``
(``trader_gap_stop.v2``): the names watched, the deepest drop seen for each,
and every fire with what became of it. It is written when the watch starts,
rewritten on every poll (before any exit of that poll is sent) and again once
the send's result is known, so a fire reads ``pending`` until then and then
says what the broker did. A session that stops mid-send leaves it ``unknown``.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence

from crucible.store import Store

from crucible_trader.execution_shortfall import SizingDecision, decide

__all__ = [
    "DEFAULT_GAP_STOP_PCT",
    "GAP_STOP_EXIT",
    "GAP_STOP_INTRADAY_EXIT",
    "GAP_STOP_PREFIX",
    "GAP_STOP_SCHEMA_VERSION",
    "GapCheck",
    "IntradayGapWatch",
    "PENDING_OUTCOME",
    "apply_gap_exits",
    "check_gaps",
    "exit_decision",
    "gap_stop_document",
    "gap_stop_key",
    "write_gap_stop_document",
]

#: v1's reason string (`intraday_exit_manager.check_catastrophic_gap`).
GAP_STOP_EXIT = "catastrophic_gap_stop"

#: v1's `catastrophic_gap_stop_pct` (`strategies/config.py`).
DEFAULT_GAP_STOP_PCT = 0.15

#: The reason an exit fired by the all-session poll is released under.
GAP_STOP_INTRADAY_EXIT = "catastrophic_gap_stop_intraday"

#: An intraday fire's outcome until the send's result is known.
PENDING_OUTCOME = "pending"

#: ``v2`` added ``intraday`` (None when nothing polled: immediate timing).
GAP_STOP_SCHEMA_VERSION = "trader_gap_stop.v2"
GAP_STOP_PREFIX = "trader/gap_stop/"


def gap_stop_key(trading_day: str) -> str:
    dt.date.fromisoformat(trading_day)  # raises on anything but an ISO day
    return f"{GAP_STOP_PREFIX}{trading_day}.json"


def _stamp(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclasses.dataclass(frozen=True)
class GapCheck:
    """One held name, checked against its reference close."""

    symbol: str
    shares: int
    reference_close: float | None
    price: float | None
    #: ``(reference - price) / reference``; None when either side is missing.
    drop: float | None
    fired: bool
    #: ``fired``, ``held``, ``unpriced`` (no live price) or ``no_reference``.
    outcome: str

    def to_document(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def _valid(value: float | None) -> float | None:
    return float(value) if value is not None and math.isfinite(value) and value > 0 else None


def check_gaps(
    positions: Mapping[str, int],
    *,
    reference: Callable[[str], float | None],
    live_price: Callable[[str], float | None],
    threshold: float,
) -> tuple[GapCheck, ...]:
    """Check every long position. Pure: sends and writes nothing.

    ``live_price`` returns None for a name with no live price; that name is
    ``unpriced`` and does not fire. ``reference`` returning None leaves the
    name ``no_reference`` (v1 likewise skipped a name with no valid reference).
    """
    if not (0.0 < threshold < 1.0):
        raise ValueError(f"gap stop threshold {threshold!r} must be in (0, 1)")
    checks: list[GapCheck] = []
    for symbol, shares in sorted(positions.items()):
        if shares <= 0:
            continue
        ref = _valid(reference(symbol))
        if ref is None:
            checks.append(GapCheck(symbol, shares, None, None, None, False, "no_reference"))
            continue
        price = _valid(live_price(symbol))
        if price is None:
            checks.append(GapCheck(symbol, shares, ref, None, None, False, "unpriced"))
            continue
        drop = (ref - price) / ref
        fired = drop >= threshold
        checks.append(
            GapCheck(symbol, shares, ref, price, drop, fired, "fired" if fired else "held")
        )
    return tuple(checks)


def gap_stop_document(
    trading_day: str,
    checks: Iterable[GapCheck],
    *,
    threshold: float,
    reference_source: str,
    now: dt.datetime,
) -> dict[str, object]:
    """The session's gap-stop record. ``exits`` is keyed by ticker, with its reason."""
    rows = list(checks)
    return {
        "schema_version": GAP_STOP_SCHEMA_VERSION,
        "trading_day": trading_day,
        "threshold": threshold,
        "reference_source": reference_source,
        "checked_at_utc": _stamp(now),
        "exits": {c.symbol: {"reason": GAP_STOP_EXIT, "drop": c.drop} for c in rows if c.fired},
        "checks": [c.to_document() for c in rows],
        "intraday": None,
    }


def write_gap_stop_document(store: Store, trading_day: str, document: Mapping[str, object]) -> None:
    """Write the record. Never raises: a missing record must never stop an exit."""
    key = gap_stop_key(trading_day)
    try:
        store.put_bytes(key, json.dumps(document, indent=2, sort_keys=True).encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - the exit still goes; the miss is printed
        print(
            f"gap_stop: the record {key} was not written ({type(exc).__name__}: {exc}); "
            "the exits it names are still sent",
            file=sys.stderr,
        )


def apply_gap_exits[O](
    sells: Sequence[O],
    buys: Sequence[O],
    checks: Iterable[GapCheck],
    *,
    symbol_of: Callable[[O], str],
    full_exit: Callable[[GapCheck], O],
) -> tuple[tuple[O, ...], tuple[O, ...]]:
    """``sells`` with every fired name sold whole, and ``buys`` without them.

    A planned partial sell of a fired name is replaced by the full exit; a
    fired name the book kept unchanged gains one; a planned BUY of it is dropped.
    """
    fired = {c.symbol: c for c in checks if c.fired}
    if not fired:
        return tuple(sells), tuple(buys)
    kept = [o for o in sells if symbol_of(o) not in fired]
    exits = [full_exit(fired[s]) for s in sorted(fired)]
    return (*exits, *kept), tuple(o for o in buys if symbol_of(o) not in fired)


def exit_decision(check: GapCheck, *, now: dt.datetime) -> SizingDecision:
    """The full-exit sizing decision for a fired check, at the price that fired it."""
    assert check.price is not None  # a fired check always carries its price
    return decide(check.symbol, "sell", check.shares, price=check.price, now=now)


@dataclasses.dataclass
class IntradayGapWatch:
    """The catastrophic gap stop, polled all session (v1's 60 s `PriceMonitor`).

    State only: the router feeds it the stream's last price on every poll and
    sends what it fires. Each name fires at most once.
    """

    #: The shares held at the session start, by name: the size of a full exit.
    positions: dict[str, int]
    #: The reference close each watched name is measured against.
    references: dict[str, float]
    threshold: float
    poll_interval_s: float
    #: When the gap was last checked (the session-start check, then each poll).
    checked_at: dt.datetime | None = None
    polls: int = 0
    #: ``watching`` until it ends; then why it ended.
    state: str = "watching"
    deepest: dict[str, float] = dataclasses.field(default_factory=dict[str, float])
    fired: dict[str, GapCheck] = dataclasses.field(default_factory=dict[str, GapCheck])
    fired_at: dict[str, dt.datetime] = dataclasses.field(default_factory=dict[str, dt.datetime])
    #: What became of each fire: ``sent``, or why it was not.
    outcomes: dict[str, str] = dataclasses.field(default_factory=dict[str, str])

    @classmethod
    def after(
        cls,
        checks: Iterable[GapCheck],
        *,
        threshold: float,
        poll_interval_s: float,
        checked_at: dt.datetime,
        exclude: Iterable[str] = (),
    ) -> IntradayGapWatch:
        """The watch that follows the session-start check.

        Every name that check measured against a reference close and did not
        stop, less ``exclude`` (the names already sold whole at the start).
        """
        if not (math.isfinite(poll_interval_s) and poll_interval_s > 0):
            raise ValueError(f"poll_interval_s {poll_interval_s!r} must be positive")
        skip = set(exclude)
        positions: dict[str, int] = {}
        references: dict[str, float] = {}
        for check in checks:
            if check.fired or check.reference_close is None or check.symbol in skip:
                continue
            positions[check.symbol] = check.shares
            references[check.symbol] = check.reference_close
        return cls(
            positions=positions,
            references=references,
            threshold=threshold,
            poll_interval_s=poll_interval_s,
            checked_at=checked_at,
        )

    def watching(self) -> tuple[str, ...]:
        """The names still watched: every one that has not fired."""
        return tuple(sorted(s for s in self.positions if s not in self.fired))

    @property
    def active(self) -> bool:
        return self.state == "watching" and bool(self.watching())

    def due(self, now: dt.datetime) -> bool:
        """Whether a poll interval has passed since the last check."""
        return self.checked_at is None or (
            (now - self.checked_at).total_seconds() >= self.poll_interval_s
        )

    def poll(
        self, now: dt.datetime, live_price: Callable[[str], float | None]
    ) -> tuple[GapCheck, ...]:
        """Check every watched name at ``live_price``; the checks that fired, newly."""
        names = self.watching()
        checks = check_gaps(
            {s: self.positions[s] for s in names},
            reference=self.references.get,
            live_price=live_price,
            threshold=self.threshold,
        )
        self.checked_at = now
        self.polls += 1
        for check in checks:
            if check.drop is not None:
                self.deepest[check.symbol] = max(self.deepest.get(check.symbol, -1.0), check.drop)
        fired = tuple(c for c in checks if c.fired)
        for check in fired:
            self.fired[check.symbol] = check
            self.fired_at[check.symbol] = now
        return fired

    def settle(self, symbol: str, outcome: str) -> None:
        """Record what became of ``symbol``'s fire."""
        self.outcomes[symbol] = outcome

    def close_pending(self, outcome: str) -> None:
        """Give every fire whose outcome is still pending ``outcome``."""
        for symbol in self.fired:
            if self.outcomes.get(symbol, PENDING_OUTCOME).startswith(PENDING_OUTCOME):
                self.outcomes[symbol] = outcome

    def end(self, why: str) -> None:
        """Stop watching (once): the reason is kept on the record."""
        if self.state == "watching":
            self.state = f"ended: {why}"

    def document(self, now: dt.datetime) -> dict[str, object]:
        return {
            "state": self.state,
            "threshold": self.threshold,
            "poll_interval_s": self.poll_interval_s,
            "polls": self.polls,
            "last_checked_at_utc": None if self.checked_at is None else _stamp(self.checked_at),
            "updated_at_utc": _stamp(now),
            "watched": sorted(self.positions),
            "deepest_drop": dict(sorted(self.deepest.items())),
            "exits": {
                symbol: {
                    "reason": GAP_STOP_INTRADAY_EXIT,
                    "drop": check.drop,
                    "price": check.price,
                    "reference_close": check.reference_close,
                    "shares": check.shares,
                    "fired_at_utc": _stamp(self.fired_at[symbol]),
                    "outcome": self.outcomes.get(symbol, PENDING_OUTCOME),
                }
                for symbol, check in sorted(self.fired.items())
            },
        }
