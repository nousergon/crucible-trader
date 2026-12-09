"""The session composes the PR7 guards: a fired switch, an engaged hold and a
wheel the pin does not name each send no order."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from crucible.keys import manifest_key
from crucible.release import TRADER_PIN_KEY
from crucible.serving import PredictionsFeed
from crucible.store import LocalStore
from ib_fakes import FakeIB, FakeSdk, ctx_for

import crucible_trader.session as session_module
from crucible_trader.kill_switch import (
    KILL_SWITCH_KEY,
    IbBrokerControl,
    TradingHaltedError,
    halt_document,
    read_state,
)
from crucible_trader.order_book import order_book_key
from crucible_trader.paper_smoke import RunningWheelMismatchError
from crucible_trader.session import SESSION_SCHEMA_VERSION, session_cycle

SHA = "c" * 40
VERSION = f"0.1.0+g{'c' * 12}"
HEALTHY = {f"T{i}": 0.001 * i for i in range(10)}
DEGENERATE = {f"T{i}": 0.0 for i in range(6)}


class Router:
    def __init__(self, n_batches: int = 2, on_send=None) -> None:
        self.n_batches = n_batches
        self.on_send = on_send
        self.sent: list = []
        self.books: list = []

    def batches(self, book):
        self.books.append(book)
        return ([f"order-{i}"] for i in range(self.n_batches))

    def send(self, batch):
        self.sent.append(batch)
        if self.on_send is not None:
            self.on_send()


def _pin_document(sha: str, *, day: str = "2026-09-05") -> dict:
    """A schema-valid `TraderReleasePinDocument` (six fields, `crucible.release`):
    the three-field shape this repository wrote before `alpha-engine-config-I10649`
    is refused by `read_pointer` now that it validates strictly."""
    return {
        "sha": sha,
        "target": "trader",
        "pinned_at": "2026-09-05T22:00:00Z",
        "smoke_run_id": "01JG0000000000000000000000",
        "smoke_status": "ok",
        "smoke_manifest_key": manifest_key("trader.smoke", day, discriminator=sha[:12]),
    }


@pytest.fixture
def store(tmp_path):
    s = LocalStore(tmp_path)
    s.put_bytes(TRADER_PIN_KEY, json.dumps(_pin_document(SHA)).encode())
    return s


def _contract(alphas):
    feed = PredictionsFeed(
        slot="m",
        trading_day="2026-09-08",
        champion="m:arm:abc",
        feature_version="v1",
        source_key="arms/m/x.json",
        predicted_alpha=alphas,
    )
    return lambda store, day: SimpleNamespace(feed=feed, arm_id=feed.champion, trading_day=day)


def _run(store, ib, router, *, alphas=HEALTHY, version=VERSION, constructed=None):
    calls = [] if constructed is None else constructed

    def construct(store_, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            s_champion="s:arm:def", metric={"name": "portfolio_construction"}, alpha_bench=None
        )

    ctx = ctx_for(store, "trader.session")
    result = session_cycle(
        ctx,
        broker=IbBrokerControl(ib, FakeSdk(ib)),
        router=router,
        installed_version=version,
        previous_weights=None,
        clock=ib.clock,
        contract_resolver=_contract(alphas),
        construct=construct,
    )
    return ctx, result


def _halt(store, mode, day="2026-09-08"):
    store.put_bytes(
        KILL_SWITCH_KEY,
        json.dumps(
            halt_document(
                engaged=True, mode=mode, cause="drill", trading_day=day, since="x", run_id="r"
            )
        ).encode(),
    )


def test_a_clear_session_constructs_and_sends_every_batch(store) -> None:
    ib, router, constructed = FakeIB(), Router(), []
    ctx, result = _run(store, ib, router, constructed=constructed)
    assert router.sent == [["order-0"], ["order-1"]]
    assert result == {
        "schema_version": SESSION_SCHEMA_VERSION,
        "trading_day": "2026-09-08",
        "m_champion": "m:arm:abc",
        "s_champion": "s:arm:def",
        "hold_decision": "proceed_signal_healthy",
        "batches_sent": 2,
        "alpha_bench": None,
        "turnover_one_way": None,
        "turnover_budget": None,
        "hard_risk": None,
        "turnover_drivers": None,
    }
    assert "hard_risk" not in constructed[0]  # no broker facts: construct is called as before
    assert constructed[0]["trading_day"] == "2026-09-08" and constructed[0]["now"] == ib.clock()
    assert [m["name"] for m in ctx.metrics] == [
        # `alpha-engine-config-I12024`: the v1-rules guard reports first. No
        # record in this store, so it reads UNMEASURABLE and the session trades.
        "v1_trading_rules_outstanding",
        "hold_book_engaged",
        "portfolio_construction",
        "trader_order_book_written",
    ]


def test_each_start_up_step_is_marked_as_it_is_reached(store) -> None:
    """alpha-engine-config-I15808: a stall names its step from the progress record."""
    ib, marks = FakeIB(), []
    ctx = ctx_for(store, "trader.session")
    session_cycle(
        ctx,
        broker=IbBrokerControl(ib, FakeSdk(ib)),
        router=Router(),
        installed_version=VERSION,
        previous_weights=None,
        clock=ib.clock,
        contract_resolver=_contract(HEALTHY),
        construct=lambda store_, **kw: SimpleNamespace(
            s_champion="s:arm:def", metric={"name": "portfolio_construction"}, alpha_bench=None
        ),
        progress=marks.append,
    )
    assert marks == ["inputs_read", "book_constructed", "book_saved"]


@pytest.mark.parametrize("mode", ["flatten", "freeze"])
def test_a_fired_kill_switch_sends_no_order(store, mode) -> None:
    _halt(store, mode, day="2026-09-01")  # persistent modes halt every later day too
    ib, router = FakeIB(), Router()
    with pytest.raises(TradingHaltedError, match=mode):
        _run(store, ib, router)
    assert router.sent == [] and ib.order_calls == []


def test_a_switch_fired_mid_session_stops_the_next_batch(store) -> None:
    router = Router(n_batches=3, on_send=lambda: _halt(store, "freeze"))
    with pytest.raises(TradingHaltedError):
        _run(store, FakeIB(), router)
    assert router.sent == [["order-0"]]


def test_an_engaged_hold_refuses_the_batch_and_constructs_nothing(store) -> None:
    ib, router, constructed = FakeIB(), Router(), []
    with pytest.raises(TradingHaltedError, match="hold"):
        _run(store, ib, router, alphas=DEGENERATE, constructed=constructed)
    assert read_state(store)["mode"] == "hold"
    assert router.sent == [] and constructed == [] and ib.order_calls == []


def test_a_hold_from_an_earlier_session_has_lapsed(store) -> None:
    _halt(store, "hold", day="2026-09-04")
    router = Router(n_batches=1)
    _run(store, FakeIB(), router)
    assert router.sent == [["order-0"]]


@pytest.mark.parametrize(("pin", "match"), [(None, "unset"), ("d" * 40, "running crucible")])
def test_a_wheel_disagreement_fails_the_run_before_anything(tmp_path, pin, match) -> None:
    store = LocalStore(tmp_path)
    if pin is not None:
        store.put_bytes(TRADER_PIN_KEY, json.dumps(_pin_document(pin)).encode())
    ib, router, constructed = FakeIB(), Router(), []
    with pytest.raises(RunningWheelMismatchError, match=match):
        _run(store, ib, router, constructed=constructed)
    assert router.sent == [] and constructed == [] and ib.order_calls == []


def test_the_session_hands_the_minimum_holds_clock_to_construction_and_the_order_book(
    store, monkeypatch
) -> None:
    """alpha-engine-config-I12024: with `min_hold_days` set the engine refuses a
    held book handed no ages, so the session derives them from its own order
    books (the previous session, 2026-09-04, across Labor Day) and passes the
    same clock to the construction and to the order book that stamps it."""
    store.put_bytes(
        order_book_key("2026-09-04"),
        json.dumps(
            {
                "trading_day": "2026-09-04",
                "rows": [
                    {"ticker": "T1", "target_weight": 0.4, "action": "hold", "held_sessions": 3},
                    {"ticker": "T2", "target_weight": 0.3, "action": "enter", "held_sessions": 1},
                    {"ticker": "T3", "target_weight": 0.0, "action": "exit", "held_sessions": 0},
                ],
            }
        ).encode(),
    )
    recorded: list[dict] = []
    monkeypatch.setattr(
        session_module, "record_order_book", lambda ctx, book, **kwargs: recorded.append(kwargs)
    )
    constructed: list[dict] = []
    _run(store, FakeIB(), Router(), constructed=constructed)
    assert constructed[0]["held_sessions"] == {"T1": 3, "T2": 1}
    assert recorded[0]["held_sessions"] == {"T1": 3, "T2": 1}


def test_with_no_order_book_history_the_clock_is_empty(store) -> None:
    constructed: list[dict] = []
    _run(store, FakeIB(), Router(), constructed=constructed)
    assert constructed[0]["held_sessions"] == {}


class PlanningRouter(Router):
    """A router whose plan records a share basis, or refuses."""

    def __init__(self, *, refuse: bool = False) -> None:
        super().__init__(n_batches=1)
        self.refuse = refuse
        self.planned = False

    def batches(self, book):
        self.planned = True
        if self.refuse:
            raise RuntimeError("plan refused")
        return super().batches(book)

    def share_basis(self):
        assert self.planned, "the order book asked for shares before the plan"
        return None


def test_the_order_book_is_written_after_the_plan_and_before_any_order(store) -> None:
    """alpha-engine-config-I13578: the book's share columns are the plan's, so
    the router plans first; nothing is sent until the book is on the record."""
    ib, router = FakeIB(), PlanningRouter()
    seen: list[int] = []
    router.on_send = lambda: seen.append(len(ctx_metrics()))
    ctx = ctx_for(store, "trader.session")

    def ctx_metrics():
        return [m for m in ctx.metrics if m["name"] == "trader_order_book_written"]

    session_cycle(
        ctx,
        broker=IbBrokerControl(ib, FakeSdk(ib)),
        router=router,
        installed_version=VERSION,
        previous_weights=None,
        clock=ib.clock,
        contract_resolver=_contract(HEALTHY),
        construct=lambda store_, **kw: SimpleNamespace(
            s_champion="s", metric={"name": "portfolio_construction"}, alpha_bench=None
        ),
    )
    assert router.sent == [["order-0"]] and seen == [1]


def test_a_refused_plan_still_saves_the_order_book(store) -> None:
    ib, router = FakeIB(), PlanningRouter(refuse=True)
    ctx = ctx_for(store, "trader.session")
    with pytest.raises(RuntimeError, match="plan refused"):
        session_cycle(
            ctx,
            broker=IbBrokerControl(ib, FakeSdk(ib)),
            router=router,
            installed_version=VERSION,
            previous_weights=None,
            clock=ib.clock,
            contract_resolver=_contract(HEALTHY),
            construct=lambda store_, **kw: SimpleNamespace(
                s_champion="s", metric={"name": "portfolio_construction"}, alpha_bench=None
            ),
        )
    assert [m["name"] for m in ctx.metrics][-1] == "trader_order_book_written"
    assert router.sent == []


def test_a_book_with_no_order_gets_one_sign_of_life_order_before_the_router(store) -> None:
    """alpha-engine-config-I14646: the rule runs after construction and before
    routing, and the manifest carries what it decided."""
    from test_sign_of_life import _book, _held_weights, _plan

    class PlanningRouter(Router):
        def plan(self, book):
            return _plan(book)

    ib, router = FakeIB(), PlanningRouter(n_batches=1)
    ctx = ctx_for(store, "trader.session")
    session_cycle(
        ctx,
        broker=IbBrokerControl(ib, FakeSdk(ib)),
        router=router,
        installed_version=VERSION,
        previous_weights=_held_weights(),
        clock=ib.clock,
        contract_resolver=_contract(HEALTHY),
        construct=lambda store_, **kw: _book(),
    )
    (routed,) = router.books
    assert routed.unbanded == frozenset({"FFF"})
    (metric,) = [m for m in ctx.metrics if m["name"] == "sign_of_life_order"]
    assert metric["status"] == "OK" and metric["value"] == 1.0
    assert metric["sign_of_life_order"]["order"]["ticker"] == "FFF"
