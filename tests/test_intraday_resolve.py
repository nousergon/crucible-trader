"""Intraday resolve (v1 → v2 parity audit row 13): a gap exit's cash is redeployed the same day."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from conftest import AS_OF, TICKERS
from crucible.hard_risk import DrawdownState, Holding
from crucible.release import TRADER_PIN_KEY
from crucible.store import LocalStore
from ib_fakes import FakeIB, FakeSdk, ctx_for

from crucible_trader.construction import TargetBook, construct_target_book
from crucible_trader.gap_stop import GAP_STOP_INTRADAY_EXIT, gap_stop_key
from crucible_trader.hard_risk import (
    NAV_SOURCE_CASH_PLUS_MARKS,
    BrokerFacts,
    HardRiskDecision,
    HardRiskInputs,
)
from crucible_trader.intraday_resolve import (
    DEFAULT_CUTOFF_ET,
    DEFAULT_MAX_PER_DAY,
    DEFAULT_MIN_FREED_PCT,
    REDEPLOY_SOURCE,
    IntradayResolve,
    RedeployBuy,
    redeploy_buys,
    suppressed_by,
)
from crucible_trader.kill_switch import IbBrokerControl
from crucible_trader.order_intent import claim_order_intent, order_intent_document
from crucible_trader.order_router import order_key
from crucible_trader.session import session_cycle
from tests.test_entry_timing import TimedIB, _run_day, _timed_router, et
from tests.test_gap_stop import _closes
from tests.test_hard_risk import NO_STATE, _world_with_hard_risk
from tests.test_order_router import DAY, _book
from tests.test_session import HEALTHY, VERSION, _contract, _pin_document

T0 = et(11, 0)


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path)


def _decision(*, multiplier: float = 1.0, breaker: bool = False, forced=None) -> HardRiskDecision:
    drawdown = (
        None
        if multiplier == 1.0 and not breaker
        else DrawdownState(
            nav_usd=90_000.0,
            peak_nav_usd=100_000.0,
            drawdown=0.1,
            multiplier=multiplier,
            circuit_breaker=breaker,
            forced_exit_count=0,
        )
    )
    return HardRiskDecision(
        trading_day=DAY,
        forced=dict(forced or {}),
        new_exits={},
        lockouts={},
        loss_from_cost={},
        peak_nav_usd=100_000.0,
        nav_usd=100_000.0,
        nav_source=NAV_SOURCE_CASH_PLUS_MARKS,
        drawdown=drawdown,
        carried_from=None,
    )


def _live(weights: dict[str, float], **decision) -> TargetBook:
    return dataclasses.replace(_book(weights), hard_risk=_decision(**decision))


# -- the limits are v1's --------------------------------------------------------------


def test_v1s_limits_are_the_defaults() -> None:
    assert DEFAULT_MIN_FREED_PCT == 0.01
    assert DEFAULT_CUTOFF_ET == dt.time(15, 30)
    assert DEFAULT_MAX_PER_DAY == 5
    assert REDEPLOY_SOURCE == "intraday_resolve"


def test_any_drawdown_tier_or_an_unmeasured_one_suppresses_it() -> None:
    assert suppressed_by(_decision()) is None
    assert "unknown" in str(suppressed_by(None))
    assert "multiplier 0.5" in str(suppressed_by(_decision(multiplier=0.5)))
    assert "circuit breaker" in str(suppressed_by(_decision(multiplier=0.25, breaker=True)))


def _state(**kwargs) -> IntradayResolve:
    return IntradayResolve(**{"suppressed": None, "notional_usd": 100_000.0, **kwargs})


def test_the_gate_holds_until_an_exit_and_then_checks_each_limit() -> None:
    state = _state()
    assert not state.gate(T0, free_cash=50_000.0) and state.held_back is None  # nothing due
    state.exited([])
    assert not state.due
    state.exited(["BBB"])
    assert state.due and state.stopped_out == {"BBB"}
    assert not state.gate(T0, free_cash=999.0)
    assert "under the $1,000.00 minimum (1% of the book)" in str(state.held_back)
    assert not state.gate(et(15, 30), free_cash=50_000.0)
    assert state.held_back == "past the 15:30 ET cutoff"
    assert state.gate(et(15, 29), free_cash=1_000.0) and state.held_back is None
    state.ran(
        T0, free_cash=1_000.0, outcome="1 buy(s) queued", buys=[RedeployBuy("A", 1, 2.0, 0.1)]
    )
    assert not state.due and state.count == 1
    document = state.document()
    assert document["runs"] == [
        {
            "at_utc": "2026-09-08T15:00:00Z",
            "free_cash_usd": 1000.0,
            "pinned_to_zero": ["BBB"],
            "outcome": "1 buy(s) queued",
            "buys": [{"symbol": "A", "shares": 1, "price": 2.0, "target_weight": 0.1}],
        }
    ]
    assert (document["min_freed_usd"], document["cutoff_et"], document["max_per_day"]) == (
        1000.0,
        "15:30",
        5,
    )


def test_a_suppressed_day_and_a_spent_day_never_resolve() -> None:
    state = _state(suppressed="suppressed: drawdown tier (buy multiplier 0.5)")
    state.exited(["BBB"])
    assert not state.gate(T0, free_cash=50_000.0)
    assert state.held_back == "suppressed: drawdown tier (buy multiplier 0.5)"
    spent = _state(max_per_day=1)
    spent.exited(["BBB"])
    spent.ran(T0, free_cash=5_000.0, outcome="failed: x")
    spent.exited(["CCC"])
    assert not spent.gate(T0, free_cash=50_000.0)
    assert spent.held_back == "the day's 1 re-solves are used"


@pytest.mark.parametrize("notional", [0.0, -1.0, float("nan")])
def test_a_notional_that_is_not_positive_is_refused(notional: float) -> None:
    with pytest.raises(ValueError, match="notional_usd"):
        _state(notional_usd=notional)


# -- the buys ------------------------------------------------------------------------


def _buys(book: TargetBook, *, free: float, positions=None, skip=(), band=0.0, cap=50_000.0):
    prices = {"AAA": 100.0, "BBB": 50.0, "CCC": 20.0, "DDD": 10.0}
    return redeploy_buys(
        book,
        positions=positions or {},
        price=prices.get,
        free_cash=free,
        skip=skip,
        band_usd=band,
        max_order_notional_usd=cap,
    )


def test_the_largest_shortfall_is_filled_first_and_the_cash_is_never_overspent() -> None:
    book = _book({"AAA": 0.3, "BBB": 0.1, "CCC": 0.05})
    positions = {"AAA": 100}  # $10k of a $30k target: short $20k; BBB short $10k; CCC $5k
    buys = _buys(book, free=25_000.0, positions=positions)
    assert buys == (RedeployBuy("AAA", 200, 100.0, 0.3), RedeployBuy("BBB", 100, 50.0, 0.1))
    assert sum(b.shares * b.price for b in buys) <= 25_000.0


def test_a_name_at_or_inside_the_band_skipped_or_unpriced_is_never_bought() -> None:
    book = _book({"AAA": 0.1, "BBB": 0.1, "CCC": 0.1, "ZZZ": 0.1})
    positions = {"AAA": 95}  # short $500, inside a $1,000 band
    buys = _buys(book, free=1e6, positions=positions, skip={"BBB"}, band=1_000.0)
    assert buys == (RedeployBuy("CCC", 500, 20.0, 0.1),)  # ZZZ has no price


def test_each_buy_is_clipped_to_the_per_order_cap_and_a_share_too_dear_is_skipped() -> None:
    assert _buys(_book({"AAA": 0.5}), free=1e6, cap=20_050.0) == (
        RedeployBuy("AAA", 200, 100.0, 0.5),
    )
    assert _buys(_book({"AAA": 0.5}), free=99.0) == ()


# -- the router ----------------------------------------------------------------------


class _Resolver:
    """The engine re-solve, as the session hands it over: records what it was asked."""

    def __init__(self, book: TargetBook | None = None, *, error: Exception | None = None):
        self.book = book
        self.error = error
        self.calls: list[tuple[dict[str, float], frozenset[str]]] = []

    def __call__(self, held, pinned):
        self.calls.append((dict(held), pinned))
        if self.error is not None:
            raise self.error
        assert self.book is not None
        return self.book


#: AAA at $100 and BBB at $50 held at the book's 50% and 47% of $100k (a 3% cash
#: sleeve): no order is planned, so the gap watch alone runs; BBB gaps -16% at 11:00.
PATHS = {
    "AAA": [(dt.time(9, 30), 100.0)],
    "BBB": [(dt.time(9, 30), 50.0), (dt.time(11, 0), 42.0)],
    "CCC": [(dt.time(9, 30), 20.0)],
}
HELD = {"AAA": 500, "BBB": 940}
MORNING = {"AAA": 0.5, "BBB": 0.47}


def _day(store, resolver, book: TargetBook, *, paths=None, closes=None, held=None):
    _closes(store, closes or {"AAA": 100.0, "BBB": 50.0})
    ib = TimedIB(paths or PATHS, positions=dict(held or HELD))
    router = _timed_router(store, ib, gap_stop_pct=0.15)
    if resolver is not None:
        router.set_redeploy_resolver(resolver)
    _run_day(router, book)
    return ib


def _resolve_record(store) -> dict | None:
    return json.loads(store.get_bytes(gap_stop_key(DAY))).get("intraday_resolve")


def test_a_gap_exit_at_11_redeploys_its_cash_through_the_engine_the_same_day(store, capsys) -> None:
    resolver = _Resolver(_book({"AAA": 0.85, "BBB": 0.0, "CCC": 0.0}))
    ib = _day(store, resolver, _live(MORNING))
    placed = ib.placed()
    assert placed[0] == ("BBB", "SELL", 940, "11:00")
    # The sale freed 940 x $41.58 = $39,085.20, less the $3,000 sleeve; the engine
    # now wants AAA at $85k from $50k: 350 shares, never past the target.
    assert placed[1][:3] == ("AAA", "BUY", 350)
    ((held, pinned),) = resolver.calls
    assert pinned == frozenset({"BBB"})
    assert held["AAA"] == pytest.approx(0.5) and "BBB" not in held
    record = _resolve_record(store)
    assert record is not None and record["stopped_out"] == ["BBB"]
    (run,) = record["runs"]
    assert run["outcome"] == f"1 {REDEPLOY_SOURCE} buy(s) queued"
    assert run["free_cash_usd"] == pytest.approx(36_085.2)
    assert run["buys"] == [{"symbol": "AAA", "shares": 350, "price": 100.0, "target_weight": 0.85}]
    assert "INTRADAY RESOLVE #1" in capsys.readouterr().err
    exits = json.loads(store.get_bytes(gap_stop_key(DAY)))["intraday"]["exits"]
    assert exits["BBB"]["reason"] == GAP_STOP_INTRADAY_EXIT


def test_an_opening_gap_exit_is_redeployed_too(store) -> None:
    # BBB closed at 62.5 and opens at 50 (-20%): sold whole in the first batch.
    paths = {"AAA": PATHS["AAA"], "BBB": [(dt.time(9, 30), 50.0)], "CCC": PATHS["CCC"]}
    resolver = _Resolver(_book({"AAA": 0.5, "CCC": 0.2}))
    ib = _day(store, resolver, _live(MORNING), paths=paths, closes={"AAA": 100.0, "BBB": 62.5})
    assert ib.placed()[0] == ("BBB", "SELL", 940, "09:35")
    assert ib.placed()[1][:3] == ("CCC", "BUY", 1000)
    assert resolver.calls[0][1] == frozenset({"BBB"})


def test_no_name_traded_today_stopped_out_forced_or_with_an_intent_is_rebought(store) -> None:
    # CCC has a waiting buy of its own, DDD has today's intent on the record (a
    # rerun), EEE is locked out by the hard-risk layer and BBB was stopped out.
    claim_order_intent(
        store,
        order_intent_document(
            order_key=order_key(DAY, "DDD"),
            order_ref="x",
            trading_day=DAY,
            symbol="DDD",
            side="buy",
            quantity=1,
            decision_price=10.0,
            account="DU1",
            intended_at=T0,
        ),
    )
    paths = {**PATHS, **{s: [(dt.time(9, 30), 10.0)] for s in ("DDD", "EEE", "FFF")}}
    resolved = _book({"AAA": 0.5, "BBB": 0.3, "CCC": 0.3, "DDD": 0.05, "EEE": 0.05, "FFF": 0.05})
    book = _live({"AAA": 0.5, "BBB": 0.47, "CCC": 0.01}, forced={"EEE": "lockout"})
    ib = _day(store, _Resolver(resolved), book, paths=paths)
    buys = [s for s, side, *_ in ib.placed() if side == "BUY"]
    assert sorted(buys) == ["CCC", "FFF"]  # CCC once: its own order, never a second


def test_a_drawdown_tier_keeps_the_freed_cash_as_cash(store) -> None:
    resolver = _Resolver(_book({"AAA": 0.85}))
    ib = _day(store, resolver, _live(MORNING, multiplier=0.5))
    assert [p[:2] for p in ib.placed()] == [("BBB", "SELL")]
    assert resolver.calls == []
    record = _resolve_record(store)
    assert record is not None and record["runs"] == [] and record["due"] is True
    assert record["held_back"] == "suppressed: drawdown tier (buy multiplier 0.5)"


def test_a_gap_after_the_cutoff_is_not_redeployed(store) -> None:
    paths = {**PATHS, "BBB": [(dt.time(9, 30), 50.0), (dt.time(15, 40), 42.0)]}
    resolver = _Resolver(_book({"AAA": 0.85}))
    ib = _day(store, resolver, _live(MORNING), paths=paths)
    assert [p[:2] for p in ib.placed()] == [("BBB", "SELL")]
    assert resolver.calls == []
    assert _resolve_record(store)["held_back"] == "past the 15:30 ET cutoff"  # type: ignore[index]


def test_a_failed_re_solve_is_loud_counted_and_the_session_goes_on(store, capsys) -> None:
    resolver = _Resolver(error=RuntimeError("no panel"))
    ib = _day(store, resolver, _live(MORNING))
    assert [p[:2] for p in ib.placed()] == [("BBB", "SELL")]
    (run,) = _resolve_record(store)["runs"]  # type: ignore[index]
    assert run["outcome"] == "failed: RuntimeError: no panel"
    assert "INTRADAY RESOLVE failed (RuntimeError: no panel)" in capsys.readouterr().err


def test_without_a_resolver_or_a_gap_stop_nothing_is_redeployed(store, tmp_path) -> None:
    ib = _day(store, None, _live(MORNING))
    assert [p[:2] for p in ib.placed()] == [("BBB", "SELL")]
    assert _resolve_record(store) is None
    ib = TimedIB(PATHS, positions=dict(HELD))
    router = _timed_router(LocalStore(tmp_path / "off"), ib, gap_stop_pct=None)
    router.set_redeploy_resolver(_Resolver(_book({"AAA": 0.85})))
    _run_day(router, _live(MORNING))
    assert ib.placed() == []


# -- the engine re-solve -------------------------------------------------------------


def test_the_engine_pins_each_extra_exit_to_zero(world) -> None:
    _world_with_hard_risk(world)
    day = AS_OF.isoformat()
    now = dt.datetime(2026, 9, 11, 20, 30, tzinfo=dt.UTC)
    first = construct_target_book(world.store, trading_day=day, previous_weights=None, now=now)
    held = {t: w for t, w in first.weights.items() if w > 0.0 and t in TICKERS}
    top = max(held, key=held.__getitem__)
    previous = {**held, "__CASH__": 1.0 - sum(held.values())}
    again = construct_target_book(
        world.store, trading_day=day, previous_weights=previous, now=now, extra_exits={top}
    )
    assert again.weights[top] == 0.0
    assert sum(w for t, w in again.weights.items() if t != top and t in TICKERS) > 0.0


def test_an_extra_exit_joins_the_hard_risk_layers_own(world) -> None:
    _world_with_hard_risk(world)
    day = AS_OF.isoformat()
    now = dt.datetime(2026, 9, 11, 20, 30, tzinfo=dt.UTC)
    first = construct_target_book(world.store, trading_day=day, previous_weights=None, now=now)
    held = {t: w for t, w in first.weights.items() if w > 0.0 and t in TICKERS}
    loser = max(held, key=held.__getitem__)
    other = next(t for t in TICKERS if t != loser)
    facts = BrokerFacts(
        holdings={
            t: Holding(shares=100, avg_cost=100.0, mark=84.0 if t == loser else 100.0) for t in held
        },
        nav_usd=1_000_000.0,
    )
    book = construct_target_book(
        world.store,
        trading_day=day,
        previous_weights={**held, "__CASH__": 1.0 - sum(held.values())},
        now=now,
        hard_risk=HardRiskInputs(facts, NO_STATE),
        extra_exits={other},
    )
    assert book.weights[loser] == 0.0 and book.weights[other] == 0.0


# -- the session hands the router its re-solve -------------------------------------------


class _ResolvingRouter:
    def __init__(self) -> None:
        self.resolver = None

    def set_redeploy_resolver(self, resolver) -> None:
        self.resolver = resolver

    def batches(self, book):
        return []

    def send(self, batch) -> None:  # pragma: no cover - no batch is planned
        raise AssertionError(batch)


def test_the_session_hands_the_router_a_re_solve_through_its_own_constructor(store) -> None:
    store.put_bytes(TRADER_PIN_KEY, json.dumps(_pin_document("c" * 40)).encode())
    calls: list[dict] = []

    def construct(store_, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            s_champion="s:arm:def", metric={"name": "portfolio_construction"}, alpha_bench=None
        )

    ib, router = FakeIB(), _ResolvingRouter()
    session_cycle(
        ctx_for(store, "trader.session"),
        broker=IbBrokerControl(ib, FakeSdk(ib)),
        router=router,
        installed_version=VERSION,
        previous_weights=None,
        clock=ib.clock,
        contract_resolver=_contract(HEALTHY),
        construct=construct,
    )
    assert router.resolver is not None and len(calls) == 1
    router.resolver({"AAA": 0.2, "__CASH__": 0.8}, frozenset({"BBB"}))
    morning, again = calls
    assert again["previous_weights"] == {"AAA": 0.2, "__CASH__": 0.8}
    assert again["extra_exits"] == frozenset({"BBB"})
    assert {k: v for k, v in again.items() if k not in ("previous_weights", "extra_exits")} == {
        k: v for k, v in morning.items() if k != "previous_weights"
    }
