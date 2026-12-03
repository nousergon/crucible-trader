"""The catastrophic gap stop (v1 → v2 parity audit row 2): at the session start and all day."""

from __future__ import annotations

import datetime as dt
import json

import pandas as pd
import pytest
from crucible.keys import data_panel_key
from crucible.store import LocalStore

from crucible_trader.entry_timing import NYSE_ZONE, entry_watch_key
from crucible_trader.gap_stop import (
    DEFAULT_GAP_STOP_PCT,
    GAP_STOP_EXIT,
    GAP_STOP_INTRADAY_EXIT,
    GAP_STOP_SCHEMA_VERSION,
    GapCheck,
    IntradayGapWatch,
    apply_gap_exits,
    check_gaps,
    gap_stop_document,
    gap_stop_key,
    write_gap_stop_document,
)
from crucible_trader.kill_switch import TradingHaltedError
from crucible_trader.order_router import GAP_STOP_VAR, RouterConfig, RouterSettingsError
from tests.test_entry_timing import PATHS, TimedIB, _run_day, _timed_router, et
from tests.test_order_router import DAY, RoutingIB, _book, _config, _env, _halt, _router

T0 = dt.datetime(2026, 9, 9, 13, 35, tzinfo=dt.UTC)


def _closes(store, closes: dict[str, float], day: str = DAY) -> None:
    frame = pd.DataFrame(
        {
            "trading_day": [day] * len(closes),
            "ticker": list(closes),
            "close_raw": list(closes.values()),
        }
    )
    store.put_bytes(data_panel_key(day), frame.to_parquet(index=False))


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path)


# -- the rule ------------------------------------------------------------------------


def test_v1s_threshold_and_reason_are_the_defaults() -> None:
    assert DEFAULT_GAP_STOP_PCT == 0.15
    assert GAP_STOP_EXIT == "catastrophic_gap_stop"


def test_a_drop_of_the_threshold_or_more_fires_and_less_holds() -> None:
    refs = {"AAA": 100.0, "BBB": 100.0, "CCC": 100.0}
    prices = {"AAA": 85.0, "BBB": 85.01, "CCC": 60.0}
    checks = check_gaps(
        {"AAA": 10, "BBB": 5, "CCC": 7},
        reference=refs.get,
        live_price=prices.get,
        threshold=0.15,
    )
    by = {c.symbol: c for c in checks}
    assert by["AAA"].fired and by["AAA"].outcome == "fired"
    assert by["AAA"].drop == pytest.approx(0.15)
    assert not by["BBB"].fired and by["BBB"].outcome == "held"
    assert by["CCC"].fired and by["CCC"].shares == 7


def test_a_name_with_no_live_price_or_no_reference_never_fires() -> None:
    checks = check_gaps(
        {"AAA": 10, "BBB": 5, "FLAT": 0},
        reference={"AAA": 100.0}.get,
        live_price={"BBB": 1.0}.get,
        threshold=0.15,
    )
    assert [(c.symbol, c.outcome, c.fired) for c in checks] == [
        ("AAA", "unpriced", False),
        ("BBB", "no_reference", False),
    ]


@pytest.mark.parametrize("threshold", [0.0, 1.0, -0.1])
def test_a_threshold_outside_the_unit_interval_is_refused(threshold) -> None:
    with pytest.raises(ValueError, match="must be in"):
        check_gaps({}, reference=lambda _s: None, live_price=lambda _s: None, threshold=threshold)


def test_a_fired_name_is_sold_whole_and_never_bought() -> None:
    fired = GapCheck("AAA", 10, 100.0, 80.0, 0.2, True, "fired")
    kept = GapCheck("BBB", 4, 100.0, 99.0, 0.01, False, "held")
    gapped_held = GapCheck("CCC", 6, 50.0, 40.0, 0.2, True, "fired")
    sells, buys = apply_gap_exits(
        [("AAA", -3), ("DDD", -1)],
        [("BBB", 2), ("CCC", 1)],
        [fired, kept, gapped_held],
        symbol_of=lambda o: o[0],
        full_exit=lambda c: (c.symbol, -c.shares),
    )
    assert sells == (("AAA", -10), ("CCC", -6), ("DDD", -1))
    assert buys == (("BBB", 2),)


def test_with_nothing_fired_the_plan_is_unchanged() -> None:
    sells, buys = apply_gap_exits(
        [("AAA", -1)],
        [("BBB", 1)],
        [GapCheck("AAA", 1, 1.0, 1.0, 0.0, False, "held")],
        symbol_of=lambda o: o[0],
        full_exit=lambda c: (c.symbol, 0),
    )
    assert (sells, buys) == ((("AAA", -1),), (("BBB", 1),))


def test_the_record_names_each_exit_with_its_reason() -> None:
    checks = (
        GapCheck("AAA", 10, 100.0, 80.0, 0.2, True, "fired"),
        GapCheck("BBB", 4, 100.0, 99.0, 0.01, False, "held"),
    )
    document = gap_stop_document(DAY, checks, threshold=0.15, reference_source="p", now=T0)
    assert document["schema_version"] == GAP_STOP_SCHEMA_VERSION
    assert document["exits"] == {"AAA": {"reason": GAP_STOP_EXIT, "drop": 0.2}}
    assert len(document["checks"]) == 2  # pyright: ignore[reportArgumentType]
    assert document["checked_at_utc"] == "2026-09-09T13:35:00Z"
    assert gap_stop_key(DAY) == f"trader/gap_stop/{DAY}.json"
    with pytest.raises(ValueError):
        gap_stop_key("not-a-day")


def test_a_failed_record_write_never_stops_the_exit(capsys) -> None:
    class Broken:
        def put_bytes(self, key, body) -> None:
            raise OSError("disk")

    write_gap_stop_document(Broken(), DAY, {"x": 1})  # pyright: ignore[reportArgumentType]
    assert "was not written" in capsys.readouterr().err


# -- configuration --------------------------------------------------------------------


def test_the_gap_stop_is_on_at_v1s_threshold_unless_switched_off() -> None:
    assert RouterConfig.from_env(_env()).gap_stop_pct == 0.15
    assert RouterConfig.from_env(_env(**{GAP_STOP_VAR: "0.2"})).gap_stop_pct == 0.2
    assert RouterConfig.from_env(_env(**{GAP_STOP_VAR: "off"})).gap_stop_pct is None


@pytest.mark.parametrize(("value", "match"), [("abc", "not a number"), ("1.5", "fraction")])
def test_a_malformed_threshold_is_refused(value, match) -> None:
    with pytest.raises(RouterSettingsError, match=match):
        RouterConfig.from_env(_env(**{GAP_STOP_VAR: value}))


# -- through the router ----------------------------------------------------------------


def test_a_gapped_held_name_is_sold_whole_in_the_opening_batch(store, capsys) -> None:
    # BBB closed at 62.5 and opens at 50 (-20%): the book wants 400 of the 500
    # held, the gap stop sells all 500. CCC is held at its close: book as usual.
    _closes(store, {"AAA": 100.0, "BBB": 62.5, "CCC": 20.0})
    ib = RoutingIB(positions={"BBB": 500, "CCC": 100})
    router = _router(store, ib, config=_config(gap_stop_pct=0.15))
    batches = list(router.batches(_book({"AAA": 0.3, "BBB": 0.2, "CCC": 0.0})))
    assert [[(o.decision.symbol, o.decision.quantity) for o in b] for b in batches] == [
        [("BBB", 500), ("CCC", 100)],
        [("AAA", 300)],
    ]
    record = json.loads(store.get_bytes(gap_stop_key(DAY)))
    assert record["exits"] == {"BBB": {"reason": GAP_STOP_EXIT, "drop": pytest.approx(0.2)}}
    assert record["reference_source"] == data_panel_key(DAY)
    assert "GAP STOP BBB" in capsys.readouterr().err


def test_a_gapped_name_the_book_would_buy_more_of_is_not_bought(store) -> None:
    _closes(store, {"AAA": 125.0, "BBB": 50.0, "CCC": 20.0})
    ib = RoutingIB(positions={"AAA": 100})
    router = _router(store, ib, config=_config(gap_stop_pct=0.15))
    batches = list(router.batches(_book({"AAA": 0.3, "BBB": 0.2, "CCC": 0.0})))
    assert [[(o.decision.symbol, o.decision.side) for o in b] for b in batches] == [
        [("AAA", "sell")],
        [("BBB", "buy")],
    ]


def test_a_name_priced_only_from_its_close_is_unpriced_not_a_zero_drop(store) -> None:
    _closes(store, {"AAA": 100.0, "BBB": 62.5, "CCC": 20.0})
    ib = RoutingIB(positions={"BBB": 500})
    router = _router(store, ib, config=_config(gap_stop_pct=0.15), live_quote=lambda _symbol: None)
    list(router.batches(_book()))
    record = json.loads(store.get_bytes(gap_stop_key(DAY)))
    assert record["exits"] == {}
    assert record["checks"][0]["outcome"] == "unpriced"


def test_switched_off_it_checks_and_records_nothing(store) -> None:
    _closes(store, {"AAA": 100.0, "BBB": 62.5, "CCC": 20.0})
    ib = RoutingIB(positions={"BBB": 500})
    router = _router(store, ib, config=_config(gap_stop_pct=None))
    (sells, _buys) = list(router.batches(_book()))
    assert [(o.decision.symbol, o.decision.quantity) for o in sells] == [("BBB", 100)]
    assert not store.exists(gap_stop_key(DAY))


# -- with timed orders: hard risk outranks timing ---------------------------------------


def _timed(store, ib):
    return _timed_router(store, ib, gap_stop_pct=0.15)


def test_with_timed_orders_a_gap_exit_goes_at_once_and_the_other_sells_wait(store) -> None:
    # BBB closed at 62.5 and trades at 50 all day (-20%); DDD is a plain exit, flat
    # at its close, so it waits for its 15:30 graduated trigger as before.
    _closes(store, {"AAA": 100.0, "BBB": 62.5, "DDD": 10.0})
    paths = {"AAA": PATHS["AAA"], "BBB": [(dt.time(9, 30), 50.0)], "DDD": PATHS["DDD"]}
    ib = TimedIB(paths, positions={"BBB": 500, "DDD": 100})
    router = _timed(store, ib)
    _run_day(router, _book({"AAA": 0.1, "BBB": 0.2, "DDD": 0.0}))
    placed = ib.placed()
    assert placed[0] == ("BBB", "SELL", 500, "09:35")  # the first batch, no trigger awaited
    assert ("DDD", "SELL", 100, "15:30") in placed
    assert not any(symbol == "BBB" and side == "BUY" for symbol, side, *_ in placed)
    rows = {r["symbol"]: r for r in json.loads(store.get_bytes(entry_watch_key(DAY)))["entries"]}
    assert (rows["BBB"]["status"], rows["BBB"]["trigger"]) == ("sent", GAP_STOP_EXIT)
    # The exit goes before the session-start stops, so the dumped name never gets one.
    assert "BBB" not in {symbol for symbol, *_ in ib.stops()}
    assert router.protective_stop_events[0]["moment"] == "at the session start"


def test_a_rerun_adopts_a_gap_exit_already_at_the_broker(store) -> None:
    _closes(store, {"BBB": 62.5})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0)]}, positions={"BBB": 500}, stall=True)
    first = _timed(store, ib)
    batches = iter(first.batches(_book({"BBB": 0.0})))
    first.send(next(batches))  # the gap exit; it never fills and the session dies
    rerun = _timed(store, ib)
    _run_day(rerun, _book({"BBB": 0.0}))
    assert ib.placed() == [("BBB", "SELL", 500, "09:35")]  # adopted, not re-sent
    (record,) = rerun.records
    assert record.disposition == "adopted"


# -- all session: v1 polled the gap every 60 s (`v1_rules_guard` gap_stop_intraday) ------


def _check(symbol: str, *, fired: bool = False, reference: float | None = 50.0) -> GapCheck:
    outcome = "fired" if fired else ("held" if reference is not None else "no_reference")
    return GapCheck(symbol, 100, reference, None, None, fired, outcome)


def _watch(**kwargs) -> IntradayGapWatch:
    checks = [
        _check("AAA"),
        _check("BBB"),
        _check("CCC", fired=True),
        _check("DDD", reference=None),
    ]
    return IntradayGapWatch.after(
        checks, threshold=0.15, poll_interval_s=60.0, checked_at=T0, **kwargs
    )


def test_the_watch_takes_every_measured_name_the_start_did_not_stop() -> None:
    assert _watch().watching() == ("AAA", "BBB")
    assert _watch(exclude=["AAA"]).watching() == ("BBB",)


@pytest.mark.parametrize("interval", [0.0, -1.0, float("nan")])
def test_a_poll_interval_that_is_not_positive_is_refused(interval: float) -> None:
    with pytest.raises(ValueError, match="poll_interval_s"):
        IntradayGapWatch.after([], threshold=0.15, poll_interval_s=interval, checked_at=T0)


def test_a_name_fires_once_at_the_threshold_and_is_then_no_longer_watched() -> None:
    watch = _watch()
    assert not watch.due(T0 + dt.timedelta(seconds=59))
    later = T0 + dt.timedelta(seconds=60)
    assert watch.due(later)
    prices = {"AAA": 43.0, "BBB": 42.5}  # -14% holds; -15% fires
    (fired,) = watch.poll(later, prices.get)
    assert (fired.symbol, fired.shares, fired.drop) == ("BBB", 100, pytest.approx(0.15))
    assert watch.watching() == ("AAA",) and watch.active
    assert watch.poll(later + dt.timedelta(seconds=60), {"AAA": 49.0}.get) == ()
    # The deepest drop seen is kept, not the last.
    assert watch.document(later)["deepest_drop"] == {
        "AAA": pytest.approx(0.14),
        "BBB": pytest.approx(0.15),
    }


def test_a_name_with_no_streamed_price_is_skipped_never_a_zero_drop() -> None:
    watch = _watch()
    assert watch.poll(T0, lambda _symbol: None) == ()
    assert watch.document(T0)["deepest_drop"] == {}
    assert watch.polls == 1


def test_the_watch_records_each_fire_and_what_became_of_it() -> None:
    watch = _watch()
    assert watch.due(T0 + dt.timedelta(minutes=1))
    watch.poll(T0, {"AAA": 40.0, "BBB": 40.0}.get)
    watch.settle("AAA", "sent")
    assert not watch.active  # nothing left to watch
    watch.end("the expiry")
    watch.end("again")  # the first reason stands
    document = watch.document(T0)
    assert document["state"] == "ended: the expiry"
    assert document["watched"] == ["AAA", "BBB"]
    assert document["exits"]["AAA"] == {
        "reason": GAP_STOP_INTRADAY_EXIT,
        "drop": pytest.approx(0.2),
        "price": 40.0,
        "reference_close": 50.0,
        "shares": 100,
        "fired_at_utc": "2026-09-09T13:35:00Z",
        "outcome": "sent",
    }
    assert document["exits"]["BBB"]["outcome"] == "pending"


def test_a_never_checked_watch_is_due() -> None:
    watch = IntradayGapWatch({"AAA": 1}, {"AAA": 1.0}, threshold=0.15, poll_interval_s=60.0)
    assert watch.due(T0)
    assert watch.document(T0)["last_checked_at_utc"] is None


def _intraday(store) -> dict:
    return json.loads(store.get_bytes(gap_stop_key(DAY)))["intraday"]


def _rows(store) -> list[dict]:
    return json.loads(store.get_bytes(entry_watch_key(DAY)))["entries"]


def test_a_held_name_that_gaps_at_11_is_sold_whole_on_that_poll(store, capsys) -> None:
    # BBB is held at its target (500 x $50 = 25% of $100k): no order is planned,
    # so before this rule the session ended at once. Now it watches BBB all day.
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0), (dt.time(11, 0), 42.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    assert _run_day(router, _book({"BBB": 0.25})) == 1
    assert ib.placed() == [("BBB", "SELL", 500, "11:00")]
    ((row),) = _rows(store)
    assert (row["side"], row["status"], row["trigger"]) == ("sell", "sent", GAP_STOP_INTRADAY_EXIT)
    intraday = _intraday(store)
    assert intraday["exits"]["BBB"]["outcome"] == "placed: broker status Filled, 500 of 500 filled"
    assert intraday["exits"]["BBB"]["drop"] == pytest.approx(0.16)
    assert intraday["state"] == "ended: complete"
    assert intraday["polls"] == 85  # one a minute, 09:36 to 11:00
    assert json.loads(store.get_bytes(gap_stop_key(DAY)))["exits"] == {}  # the start did not fire
    assert "INTRADAY GAP STOP BBB at 42.0 is 16.0% below" in capsys.readouterr().err
    # Its stop was cancelled before the exit, and a name no longer held gets none.
    assert ("BBB", 500, 40.0, "09:35", "Cancelled") in ib.stops()
    assert not [stop for stop in ib.stops() if stop[-1] == "Submitted"]


def test_a_waiting_trim_of_a_name_that_gaps_becomes_a_whole_exit_at_once(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0), (dt.time(11, 0), 42.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    _run_day(router, _book({"BBB": 0.2}))  # a trim of 100, waiting for its trigger
    assert ib.placed() == [("BBB", "SELL", 500, "11:00")]
    ((row),) = _rows(store)
    assert (row["quantity"], row["status"], row["trigger"]) == (
        500,
        "sent",
        GAP_STOP_INTRADAY_EXIT,
    )


def test_a_waiting_buy_of_a_name_that_gaps_is_dropped_and_the_name_sold(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0), (dt.time(10, 0), 42.0)]}, positions={"BBB": 400})
    router = _timed(store, ib)
    _run_day(router, _book({"BBB": 0.25}))  # a buy of 100, waiting; 10:00 is also its pullback
    assert ib.placed() == [("BBB", "SELL", 400, "10:00")]
    buy, sell = _rows(store)
    assert (buy["side"], buy["status"], buy["trigger"]) == (
        "buy",
        "not_sent",
        f"dropped: {GAP_STOP_INTRADAY_EXIT}",
    )
    assert (sell["side"], sell["status"], sell["order_key"]) == ("sell", "sent", buy["order_key"])


def test_a_name_whose_one_order_already_went_is_recorded_not_sent_twice(store, capsys) -> None:
    # The trim of 100 rallies off its 10:00 low and goes at 10:30; at 11:00 the
    # rest gaps. Today's one key on BBB is spent: the broker stop is the backstop.
    _closes(store, {"BBB": 50.0})
    path = [(dt.time(9, 30), 50.0), (dt.time(10, 0), 49.0), (dt.time(10, 30), 50.5)]
    ib = TimedIB({"BBB": [*path, (dt.time(11, 0), 42.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    _run_day(router, _book({"BBB": 0.2}))
    assert ib.placed() == [("BBB", "SELL", 100, "10:30")]
    outcome = _intraday(store)["exits"]["BBB"]["outcome"]
    assert outcome.startswith("not sent: today's one order on BBB is already sent")
    assert "NOT SENT" in capsys.readouterr().err


def test_a_name_already_sold_whole_today_is_not_an_alarm(store, capsys) -> None:
    _closes(store, {"DDD": 10.0})
    path = [(dt.time(9, 30), 10.0), (dt.time(10, 0), 10.3), (dt.time(11, 0), 8.0)]
    ib = TimedIB({"DDD": path}, positions={"DDD": 100})
    router = _timed(store, ib)
    _run_day(router, _book({"DDD": 0.0}))  # the exit rallies and goes at 10:00
    assert ib.placed() == [("DDD", "SELL", 100, "10:00")]
    assert _intraday(store)["exits"]["DDD"]["outcome"] == "already sold whole today"
    assert "NOT SENT" not in capsys.readouterr().err


def test_with_nothing_gapping_the_watch_polls_to_the_expiry_and_ends(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    assert _run_day(router, _book({"BBB": 0.25})) == 0
    assert ib.placed() == []
    assert ib.clock().astimezone(dt.UTC) >= dt.datetime(2026, 9, 8, 19, 55, tzinfo=dt.UTC)
    intraday = _intraday(store)
    assert intraday["state"] == "ended: the expiry: nothing is polled after it"
    assert intraday["deepest_drop"] == {"BBB": 0.0}
    assert json.loads(store.get_bytes(entry_watch_key(DAY)))["state"] == "complete"


def test_a_dropped_gateway_ends_the_gap_watch_without_failing_the_session(store, capsys) -> None:
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    batches = iter(router.batches(_book({"BBB": 0.25})))
    ib.connected = False
    assert list(batches) == []
    assert _intraday(store)["state"] == "ended: the gateway connection dropped"
    assert "only the intraday gap stop was watching (BBB)" in capsys.readouterr().err


def test_the_kill_switch_stops_the_gap_watch_too(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    batches = iter(router.batches(_book({"BBB": 0.25})))
    _halt(store, "freeze")
    with pytest.raises(TradingHaltedError):
        next(batches)
    assert ib.placed() == []
    assert _intraday(store)["state"] == "ended: the session stopped"


def test_immediate_timing_checks_the_gap_only_at_the_start(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = RoutingIB(positions={"BBB": 500}, prices={"BBB": 50.0})
    router = _router(store, ib, config=_config(gap_stop_pct=0.15))
    assert list(router.batches(_book({"BBB": 0.25}))) == []
    assert _intraday(store) is None


# -- the record says what the send did, and is written on every poll --------------------


class _DroppingIB(TimedIB):
    """A gateway that drops at ``drop_at`` ET, after which reading the broker raises."""

    def __init__(self, *args, drop_at: dt.time | None = None, stop_fills_at=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.drop_at = drop_at
        #: (ET time, symbol): the name's protective stop fills then (its shares are gone).
        self.stop_fills_at = stop_fills_at
        self.snapshots: list[dict | None] = []
        self.store = None

    def sleep(self, seconds):
        super().sleep(seconds)
        now = self.clock().astimezone(NYSE_ZONE).time()
        if self.drop_at is not None and now >= self.drop_at:
            self.connected = False
        if self.stop_fills_at is not None and now >= self.stop_fills_at[0]:
            self.book.pop(self.stop_fills_at[1], None)
        if self.store is not None and self.store.exists(gap_stop_key(DAY)):
            self.snapshots.append(json.loads(self.store.get_bytes(gap_stop_key(DAY)))["intraday"])

    def _refuse_when_down(self):
        if not self.connected:
            raise ConnectionError("Not connected")

    def reqAllOpenOrders(self):  # noqa: N802 - SDK spelling
        self._refuse_when_down()
        return super().reqAllOpenOrders()

    def accountSummary(self):  # noqa: N802 - SDK spelling
        self._refuse_when_down()
        return super().accountSummary()


FLAT = {"BBB": [(dt.time(9, 30), 50.0)]}


def test_every_poll_is_on_the_record_while_the_watch_runs(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = _DroppingIB(FLAT, positions={"BBB": 500})
    ib.store = store
    _run_day(_timed(store, ib), _book({"BBB": 0.25}))
    # Null only before the watch starts (the session-start stops sleep first).
    first = next(i for i, snapshot in enumerate(ib.snapshots) if snapshot is not None)
    written = ib.snapshots[first:]
    assert None not in written
    polls = [snapshot["polls"] for snapshot in written]
    assert polls[:3] == [0, 1, 2] and polls == sorted(polls) and polls[-1] > 300
    assert all(snapshot["deepest_drop"] == {"BBB": 0.0} for snapshot in written[1:])


def test_an_exit_whose_stop_filled_first_is_recorded_not_sent(store) -> None:
    # The broker stop sells BBB at 10:59; the gap fires at 11:00 on what was held.
    _closes(store, {"BBB": 50.0})
    paths = {"BBB": [(dt.time(9, 30), 50.0), (dt.time(11, 0), 42.0)]}
    ib = _DroppingIB(paths, positions={"BBB": 500}, stop_fills_at=(dt.time(10, 59), "BBB"))
    _run_day(_timed(store, ib), _book({"BBB": 0.25}))
    assert ib.placed() == []
    assert _intraday(store)["exits"]["BBB"]["outcome"].startswith(
        "not sent: the send placed nothing"
    )


def test_a_rerun_that_finds_todays_exit_at_the_broker_records_it_adopted(store) -> None:
    _closes(store, {"BBB": 50.0})
    path = [(dt.time(9, 30), 50.0), (dt.time(11, 0), 42.0), (dt.time(11, 30), 50.0)]
    ib = TimedIB({"BBB": [*path, (dt.time(12, 0), 42.0)]}, positions={"BBB": 500}, stall=True)
    first = _timed(store, ib)
    batches = iter(first.batches(_book({"BBB": 0.25})))
    first.send(next(batches))  # the 11:00 exit: it never fills, and the run dies
    batches.close()
    # The broker cancelled it unfilled: BBB is still held and the book plans nothing.
    (exit_trade,) = [t for t in ib.trades() if t.order.orderRef.startswith("crucible-trader|")]
    exit_trade.orderStatus.status = "Cancelled"
    ib.clock.now = et(11, 30).astimezone(dt.UTC)  # back above the threshold
    _run_day(_timed(store, ib), _book({"BBB": 0.25}))
    assert ib.placed() == [("BBB", "SELL", 500, "11:00")]  # never sent twice
    assert _intraday(store)["exits"]["BBB"]["outcome"] == (
        "adopted: today's order on it was already at the broker; no new exit was sent"
    )


def test_an_exit_the_kill_switch_stops_mid_send_is_unknown_not_sent(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = TimedIB({"BBB": [(dt.time(9, 30), 50.0), (dt.time(11, 0), 42.0)]}, positions={"BBB": 500})
    router = _timed(store, ib)
    batches = iter(router.batches(_book({"BBB": 0.25})))
    batch = next(batches)
    assert _intraday(store)["exits"]["BBB"]["outcome"].startswith("pending")
    _halt(store, "freeze")
    with pytest.raises(TradingHaltedError):
        router.send(batch)
    batches.close()
    assert ib.placed() == []
    assert _intraday(store)["exits"]["BBB"]["outcome"] == (
        "unknown: the session stopped before the send's result was known"
    )


# -- a gateway lost in the watch's tail does not fail the session's cleanup -------------


def test_after_a_dropped_gateway_the_cleanup_keeps_the_stops_it_placed(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = _DroppingIB(FLAT, positions={"BBB": 500}, drop_at=dt.time(11, 0))
    router = _timed(store, ib)
    _run_day(router, _book({"BBB": 0.25}))
    assert router.settle() == 0
    (row,) = router.protect_holdings()
    assert row["disposition"] == "not_reasserted"
    assert "the GTC stops re-asserted after the last order stand" in str(row["reason"])
    assert ib.stops() == [("BBB", 500, 40.0, "09:35", "Submitted")]


def test_after_a_dropped_gateway_an_unconfirmed_stop_still_fails_the_run(store) -> None:
    from crucible_trader.order_router import ProtectiveStopError

    _closes(store, {"BBB": 50.0})
    ib = _DroppingIB(FLAT, positions={"BBB": 500}, drop_at=dt.time(11, 0))
    ib.unqualified.add("BBB")  # no stop can be placed on it
    router = _timed(store, ib)
    _run_day(router, _book({"BBB": 0.25}))
    with pytest.raises(ProtectiveStopError, match="cannot be verified"):
        router.protect_holdings()


def test_a_reconnected_gateway_reasserts_the_stops_as_usual(store) -> None:
    _closes(store, {"BBB": 50.0})
    ib = _DroppingIB(FLAT, positions={"BBB": 500}, drop_at=dt.time(11, 0))
    router = _timed(store, ib)
    _run_day(router, _book({"BBB": 0.25}))
    ib.connected = True
    (row,) = router.protect_holdings()
    assert row["disposition"] == "kept"


def test_the_daily_session_is_served_when_the_gateway_drops_in_the_watch_tail(
    store, monkeypatch
) -> None:
    """Integration: `daily_session_cycle` over the real router, through settle,
    protect_holdings and the shortfall, with the gateway gone at 11:00."""
    from types import SimpleNamespace

    from crucible.release import TRADER_PIN_KEY
    from ib_fakes import FakeSdk, ctx_for

    from crucible_trader import daily_session as module
    from crucible_trader.daily_session import (
        SESSION_JOB,
        ReadOnlyHoldControl,
        daily_session_cycle,
    )
    from tests.test_daily_session import _serveable
    from tests.test_session import SHA, VERSION, _pin_document

    store.put_bytes(TRADER_PIN_KEY, json.dumps(_pin_document(SHA)).encode())
    _serveable(store, trading_day=DAY)
    _closes(store, {"BBB": 50.0})
    monkeypatch.setattr(
        module,
        "load_portfolio_params_from_store",
        lambda slot, *, store: SimpleNamespace(book_notional_usd=100_000.0),
    )
    monkeypatch.setattr(module, "_hard_risk_facts", lambda router: None)
    ib = _DroppingIB(FLAT, positions={"BBB": 500}, drop_at=dt.time(11, 0))
    router = _timed(store, ib)
    ctx = ctx_for(store, SESSION_JOB, day=dt.date.fromisoformat(DAY))
    result = daily_session_cycle(
        ctx,
        broker=ReadOnlyHoldControl(ib, FakeSdk(ib)),
        router=router,
        installed_version=VERSION,
        clock=ib.clock,
        construct=lambda store_, **kwargs: _book({"BBB": 0.25}),
    )
    assert result["outcome"] == "served"
    assert [row["disposition"] for row in result["protective_stops"]] == ["not_reasserted"]
    assert _intraday(store)["state"] == "ended: the gateway connection dropped"
