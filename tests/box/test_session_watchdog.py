"""`crucible_trader.box.session_watchdog`: restart a dead or stalled v2 session the same day.

alpha-engine-config-I12024."""

from __future__ import annotations

import datetime as dt
import io
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from order_book_fixture import invalid_book_rows, target_book

from crucible_trader.box import session_watchdog as w
from crucible_trader.box.market_alert import Unit
from crucible_trader.box.trade_alert import Store
from crucible_trader.order_book import ORDER_BOOK_METRIC, order_book_document

NY = ZoneInfo("America/New_York")
TODAY = dt.date(2026, 11, 11)  # Wednesday; the session serves Tuesday 2026-11-10
DAY = "2026-11-10"


def _at(hour: int, minute: int, day: dt.date = TODAY) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=NY).astimezone(dt.UTC)


def _stamp(moment: dt.datetime) -> str:
    return f"@{int(moment.timestamp())}"


def _iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


STARTED = _at(9, 30)


def _session(
    active: str = "activating",
    result: str = "success",
    *,
    started: dt.datetime | None = STARTED,
    ended: dt.datetime | None = None,
) -> Unit:
    props = {"ActiveState": active, "Result": result}
    if started is not None:
        props["InactiveExitTimestamp"] = _stamp(started)
        props["ExecMainStartTimestamp"] = _stamp(started)
    if ended is not None:
        props["ExecMainExitTimestamp"] = _stamp(ended)
    return Unit(props)


RUNNING = _session()
FAILED = _session("failed", "exit-code", ended=_at(11, 0))
STOPPED = _session("inactive", "success", ended=_at(11, 0))  # what `systemctl stop` leaves


def _watch(state: str = "watching", updated: dt.datetime | None = None) -> dict[str, Any]:
    return {"state": state, "updated_at_utc": _iso(updated or _at(11, 55))}


def _facts(**kw: Any) -> w.Facts:
    base: dict[str, Any] = {"now": _at(12, 0), "session": RUNNING, "watch": _watch()}
    base.update(kw)
    return w.Facts(**base)


# --- decide: the pure decision ---------------------------------------------------


def test_a_healthy_running_session_is_left_alone() -> None:
    d = w.decide(_facts())
    assert d.action == "none" and "running" in d.reason


def test_a_failed_session_is_restarted() -> None:
    d = w.decide(_facts(session=FAILED, watch=_watch("stopped", _at(10, 59))))
    assert d.action == "start"
    assert "exit-code" in d.reason


@pytest.mark.parametrize("result", ["exit-code", "signal", "core-dump", "timeout"])
def test_every_failure_result_is_restarted(result: str) -> None:
    d = w.decide(_facts(session=_session("failed", result, ended=_at(11, 0)), watch=None))
    assert d.action == "start"


def test_a_running_session_whose_watch_went_stale_is_restarted() -> None:
    d = w.decide(_facts(watch=_watch(updated=_at(11, 40))))
    assert d.action == "restart"
    assert "11:40" in d.reason


def test_a_running_session_with_no_watch_after_the_grace_is_restarted() -> None:
    d = w.decide(_facts(watch=None, now=_at(10, 0)))
    assert d.action == "restart"


def test_a_young_session_is_never_judged_stale() -> None:
    """Just (re)started: the watch on the store is the previous run's."""
    young = _session(started=_at(11, 50))
    d = w.decide(_facts(session=young, watch=_watch("stopped", _at(10, 0))))
    assert d.action == "none"


def test_a_watch_older_than_the_current_run_does_not_count_against_it() -> None:
    restarted = _session(started=_at(11, 50))
    d = w.decide(_facts(session=restarted, watch=_watch(updated=_at(10, 0)), now=_at(12, 0)))
    assert d.action == "none"
    d = w.decide(_facts(session=restarted, watch=_watch(updated=_at(10, 0)), now=_at(12, 10)))
    assert d.action == "restart"


def test_a_session_being_stopped_is_judged_on_the_next_tick() -> None:
    d = w.decide(_facts(session=_session("deactivating", "success"), watch=None))
    assert d.action == "none"


def test_a_session_that_never_ran_today_is_started() -> None:
    d = w.decide(_facts(session=_session("inactive", "success", started=None), watch=None))
    assert d.action == "start" and "not run today" in d.reason
    yesterday = _session("inactive", "success", started=_at(9, 30, dt.date(2026, 11, 10)))
    assert w.decide(_facts(session=yesterday, watch=None)).action == "start"


def test_a_start_the_hours_gate_refused_is_not_a_run_and_is_started() -> None:
    """alpha-engine-config-I13544: a start the session's ExecCondition= refused
    (say a timer fired at 08:20 ET) ends inactive with Result=exec-condition.
    Nothing ran, so it is neither an operator stop nor a failure: start it."""
    skipped = _session("inactive", w.SKIPPED_BY_GATE, started=_at(8, 20), ended=None)
    for stop_requested in (False, None, True):
        d = w.decide(_facts(session=skipped, watch=None, stop_requested=stop_requested))
        assert d.action == "start" and "hours gate" in d.reason
    # Last night's 20:38 ET refusal: today has simply not run yet.
    evening = _session("inactive", w.SKIPPED_BY_GATE, started=_at(20, 38, dt.date(2026, 11, 10)))
    assert w.decide(_facts(session=evening, watch=None)).action == "start"


def test_a_gate_refused_start_still_obeys_the_cap_and_the_kill_switch() -> None:
    skipped = _session("inactive", w.SKIPPED_BY_GATE, started=_at(8, 20))
    assert (
        w.decide(_facts(session=skipped, watch=None, restarts=w.MAX_RESTARTS)).action == "give_up"
    )
    d = w.decide(_facts(session=skipped, watch=None, kill_switch=("engaged", "freeze")))
    assert d.action == "hold" and d.report == "kill_switch"


# --- the completed-session no-op ----------------------------------------------------


@pytest.mark.parametrize("session", [STOPPED, FAILED, RUNNING])
def test_a_completed_watch_is_never_restarted(session: Unit) -> None:
    d = w.decide(_facts(session=session, watch=_watch("complete", _at(10, 0))))
    assert d.action == "none" and "done" in d.reason


def test_an_ok_run_record_is_never_restarted() -> None:
    """An ok run whose served metric names no hold is done: nothing to restart."""
    run = {"status": "ok", "metrics": [{"name": "trader_session_served", "value": 0}]}
    d = w.decide(
        _facts(session=_session("inactive", "success", ended=_at(9, 40)), watch=None, run=run)
    )
    assert d.action == "none"


def test_a_failed_run_record_is_restarted() -> None:
    d = w.decide(_facts(session=FAILED, run={"status": "failed"}, watch=_watch("stopped")))
    assert d.action == "start"


# --- a held day is retried ------------------------------------------------------------

HELD_RUN = {
    "status": "ok",
    "metrics": [
        {
            "name": "trader_session_served",
            "status": "OK",
            "status_reason": "held: the construction inputs for 2026-11-10 are not published: "
            "arm 's:x' recorded none",
        }
    ],
}
SERVED_RUN = {
    "status": "ok",
    "metrics": [
        {
            "name": "trader_session_served",
            "status": "OK",
            "status_reason": "live session on m:x: 3 served",
        }
    ],
}
HELD = _session("inactive", "success", ended=_at(9, 31))


def test_held_reason_reads_the_served_metric() -> None:
    assert w.held_reason(HELD_RUN) is not None and "not published" in (
        w.held_reason(HELD_RUN) or ""
    )
    assert w.held_reason(SERVED_RUN) is None
    assert w.held_reason({"status": "failed", "metrics": HELD_RUN["metrics"]}) is None
    assert w.held_reason(None) is None


def test_a_held_day_is_retried_after_the_spacing() -> None:
    d = w.decide(_facts(now=_at(9, 51), session=HELD, watch=None, run=HELD_RUN))
    assert d.action == "retry_held" and "held at 09:31 ET" in d.reason


def test_a_held_day_waits_out_the_spacing() -> None:
    # Once the held page has gone out, the tick waits for the retry.
    d = w.decide(
        _facts(now=_at(9, 45), session=HELD, watch=None, run=HELD_RUN, reported=frozenset({w.HELD}))
    )
    assert d.action == "none" and "retried from 09:51 ET" in d.reason


def test_a_served_ok_record_is_still_done() -> None:
    d = w.decide(_facts(now=_at(10, 0), session=HELD, watch=None, run=SERVED_RUN))
    assert d.action == "none" and "done" in d.reason


@pytest.mark.parametrize("stop", [True, None])
def test_a_held_day_with_a_stop_request_or_unread_journal_is_an_operator_stop(
    stop: bool | None,
) -> None:
    d = w.decide(
        _facts(now=_at(10, 0), session=HELD, watch=None, run=HELD_RUN, stop_requested=stop)
    )
    assert d.action == "hold" and d.report == "operator_stop"


def test_held_retries_have_their_own_cap_and_do_not_spend_restarts() -> None:
    spent = w.decide(
        _facts(now=_at(10, 0), session=HELD, watch=None, run=HELD_RUN, restarts=w.MAX_RESTARTS)
    )
    assert spent.action == "retry_held"
    out = w.decide(
        _facts(
            now=_at(10, 0), session=HELD, watch=None, run=HELD_RUN, held_retries=w.MAX_HELD_RETRIES
        )
    )
    assert out.action == "hold" and out.report == "held_out"


def test_a_held_retry_obeys_the_kill_switch_and_the_neighbours() -> None:
    held = {"now": _at(10, 0), "session": HELD, "watch": None, "run": HELD_RUN}
    assert w.decide(_facts(**held, kill_switch=("engaged", "freeze"))).report == "kill_switch"
    assert (
        w.decide(_facts(**held, busy=("alpha-engine-trader-reconcile.service",))).action == "wait"
    )


def test_a_held_day_is_retried_end_to_end_and_recorded_as_a_held_retry(tmp_path: Path) -> None:
    box, sends = _Box(dict(HELD.props)), _Sends()
    objects = {f"runs/trader.session/{DAY}/run.json": HELD_RUN}
    outcome = _tick(box, sends, tmp_path, now=_at(9, 55), objects=objects)
    assert outcome.decision.action == "retry_held" and outcome.delivered
    assert box.actions == [["sudo", "-n", w.SYSTEMCTL, "start", "--no-block", w.SESSION_UNIT]]
    ((text, auto_fix),) = sends.sent
    assert "held retry 1 of" in auto_fix and "held; retried" in text
    state = w.load_state(tmp_path / "2026-11-11.json")
    assert w.held_retries_used(state) == 1 and w.restarts_used(state) == 0


def test_only_the_first_held_retry_sends_a_notice(tmp_path: Path) -> None:
    box, sends = _Box(dict(HELD.props)), _Sends()
    objects = {f"runs/trader.session/{DAY}/run.json": HELD_RUN}
    for minute in (55, 56):
        box.session = dict(_session("inactive", "success", ended=_at(9, minute - 25)).props)
        assert (
            _tick(box, sends, tmp_path, now=_at(9, minute), objects=objects).decision.action
            == "retry_held"
        )
    assert len(box.actions) == 2 and len(sends.sent) == 1


def test_the_hard_stop_pass_stops_a_held_retry() -> None:
    d = w.decide(_facts(now=_at(16, 5), session=RUNNING, held_retries=1))
    assert d.action == "hard_stop"


def test_an_unreadable_state_file_also_spends_the_held_retries(tmp_path: Path) -> None:
    path = tmp_path / "2026-11-11.json"
    path.write_text("{not json")
    state = w.load_state(path)
    assert (
        w.held_retries_used(state) == w.MAX_HELD_RETRIES
        and w.restarts_used(state) == w.MAX_RESTARTS
    )


# --- an operator stop is never restarted --------------------------------------------


def test_a_clean_stop_is_an_operator_stop_and_is_never_restarted() -> None:
    """`systemctl stop` on the session leaves inactive + Result=success."""
    d = w.decide(_facts(session=STOPPED, watch=_watch("stopped", _at(11, 0))))
    assert d.action == "hold" and d.report == "operator_stop"


def test_a_failure_after_a_stop_request_is_an_operator_stop() -> None:
    """The trader turns SIGTERM into an error, so a stop can end exit-code."""
    d = w.decide(_facts(session=FAILED, stop_requested=True, watch=_watch("stopped")))
    assert d.action == "hold" and d.report == "operator_stop"


def test_an_unreadable_journal_fails_closed_toward_the_operator() -> None:
    d = w.decide(_facts(session=FAILED, stop_requested=None, watch=_watch("stopped")))
    assert d.action == "hold" and d.report == "operator_stop"


def test_an_operator_stop_outranks_the_cap_and_every_other_gate() -> None:
    d = w.decide(
        _facts(
            session=STOPPED, watch=None, restarts=2, busy=("x",), kill_switch=("engaged", "freeze")
        )
    )
    assert d.report == "operator_stop"


# --- the kill switch -----------------------------------------------------------------


@pytest.mark.parametrize("state", ["engaged", "unreadable"])
def test_the_kill_switch_blocks_a_restart(state: str) -> None:
    d = w.decide(_facts(session=FAILED, watch=None, kill_switch=(state, "freeze since 10:00")))
    assert d.action == "hold" and d.report == "kill_switch"


def test_the_kill_switch_blocks_a_stale_restart_too() -> None:
    d = w.decide(_facts(watch=_watch(updated=_at(11, 0)), kill_switch=("engaged", "hold")))
    assert d.action == "hold" and d.report == "kill_switch"


# --- the money-path guards -------------------------------------------------------


def test_never_beside_another_money_path_job() -> None:
    d = w.decide(
        _facts(session=FAILED, watch=None, busy=("alpha-engine-trader-reconcile.service",))
    )
    assert d.action == "wait"


@pytest.mark.parametrize("state", ["engaged", "unreadable"])
def test_a_chain_successor_blocks_a_restart(state: str) -> None:
    d = w.decide(_facts(session=FAILED, watch=None, chain=(state, "index 13 claimed")))
    assert d.action == "hold" and d.report == "chain"


# --- the restart cap -------------------------------------------------------------


def test_the_third_problem_gives_up() -> None:
    assert w.decide(_facts(session=FAILED, watch=None, restarts=1)).action == "start"
    d = w.decide(_facts(session=FAILED, watch=None, restarts=2))
    assert d.action == "give_up" and d.report == "give_up"


# --- the window ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hour", "minute", "acts"), [(9, 40, False), (9, 45, True), (15, 50, True), (15, 55, False)]
)
def test_the_market_hours_window(hour: int, minute: int, acts: bool) -> None:
    d = w.decide(_facts(session=FAILED, watch=None, now=_at(hour, minute)))
    assert (d.action == "start") is acts


def test_an_early_close_ends_the_window_ten_minutes_before_it() -> None:
    # 2026-11-27, the day after Thanksgiving, closes at 13:00.
    friday = dt.date(2026, 11, 27)
    failed = _session("failed", "exit-code", started=_at(9, 30, friday), ended=_at(11, 0, friday))
    assert w.decide(_facts(session=failed, watch=None, now=_at(12, 50, friday))).action == "start"
    assert w.decide(_facts(session=failed, watch=None, now=_at(12, 55, friday))).action == "none"


@pytest.mark.parametrize("day", [dt.date(2026, 11, 26), dt.date(2026, 11, 14)])
def test_a_non_trading_day_does_nothing(day: dt.date) -> None:
    """Thanksgiving, and a Saturday."""
    failed = _session("failed", "exit-code", started=_at(9, 30, day), ended=_at(11, 0, day))
    d = w.decide(_facts(session=failed, watch=None, now=_at(12, 0, day)))
    assert d.action == "none" and "not an NYSE session" in d.reason


def test_the_hard_stop_pass_stops_only_a_session_it_restarted() -> None:
    late = _at(16, 5)
    assert w.decide(_facts(now=late, restarts=1)).action == "hard_stop"
    assert w.decide(_facts(now=late, restarts=0)).action == "none"
    assert w.decide(_facts(now=late, restarts=1, session=STOPPED)).action == "none"


# --- reading the gates ---------------------------------------------------------------


class _NoSuchKey(Exception):
    pass


class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Paginator:
    def __init__(self, keys: set[str], broken: bool) -> None:
        self.keys, self.broken = keys, broken

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:  # noqa: N803
        if self.broken:
            raise _ClientError("AccessDenied")
        found = [{"Key": k} for k in sorted(self.keys) if k.startswith(Prefix)]
        return [{"Contents": found}] if found else [{"KeyCount": 0}]


class _S3:
    class exceptions:  # noqa: N801 -- mirrors boto3's client.exceptions
        NoSuchKey = _NoSuchKey

    def __init__(
        self,
        objects: dict[str, Any],
        *,
        broken_list: bool = False,
        failing: Sequence[str] = (),
        refuse_puts: bool = False,
    ) -> None:
        self.objects, self.broken_list, self.failing = objects, broken_list, set(failing)
        self.refuse_puts = refuse_puts
        self.puts: dict[str, tuple[bytes, str]] = {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if Key in self.failing:
            raise _ClientError("InternalError")
        if Key not in self.objects:
            raise _ClientError("AccessDenied")  # no ListBucket: absent reads as denied
        return {"Body": io.BytesIO(json.dumps(self.objects[Key]).encode())}

    def get_paginator(self, _name: str) -> _Paginator:
        return _Paginator(set(self.objects), self.broken_list)

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:  # noqa: N803
        if self.refuse_puts:
            raise _ClientError("AccessDenied")
        self.puts[Key] = (Body, ContentType)


def _store(objects: dict[str, Any], **kw: Any) -> Store:
    return Store(_S3({f"crucible/{k}": v for k, v in objects.items()}, **kw), "bucket", "crucible")


def test_the_kill_switch_reads_as_the_trader_reads_it() -> None:
    assert w.read_kill_switch(_store({}), DAY)[0] == "clear"
    off = {"engaged": False, "mode": "freeze"}
    assert w.read_kill_switch(_store({w.KILL_SWITCH_KEY: off}), DAY)[0] == "clear"
    freeze = {"engaged": True, "mode": "freeze", "trading_day": "2026-10-01", "since": "x"}
    assert w.read_kill_switch(_store({w.KILL_SWITCH_KEY: freeze}), DAY)[0] == "engaged"
    hold_today = {"engaged": True, "mode": "hold", "trading_day": DAY, "since": "x"}
    assert w.read_kill_switch(_store({w.KILL_SWITCH_KEY: hold_today}), DAY)[0] == "engaged"
    hold_old = {"engaged": True, "mode": "hold", "trading_day": "2026-11-09", "since": "x"}
    assert w.read_kill_switch(_store({w.KILL_SWITCH_KEY: hold_old}), DAY)[0] == "clear"
    broken = _store({}, failing=[f"crucible/{w.KILL_SWITCH_KEY}"])
    assert w.read_kill_switch(broken, DAY)[0] == "unreadable"


def test_the_chain_gate() -> None:
    linked = {"status": "failed", "money_path_link": {"index": 12}}
    assert w.read_chain(_store({}), None)[0] == "clear"
    assert w.read_chain(_store({}), {"status": "failed"})[0] == "clear"
    assert w.read_chain(_store({}), linked)[0] == "clear"
    own = {"runs/_money_path/claims/00000012.json": {}}
    assert w.read_chain(_store(own), linked)[0] == "clear"
    successor = {"runs/_money_path/claims/00000013.json": {}}
    assert w.read_chain(_store(successor), linked)[0] == "engaged"
    assert w.read_chain(_store({}, broken_list=True), linked)[0] == "unreadable"
    assert w.read_chain(_store({}), {"money_path_link": {"index": "12"}})[0] == "unreadable"


class _Box:
    """systemctl / journalctl / sudo answers, and a record of every command."""

    def __init__(
        self,
        session: dict[str, str],
        *,
        others: dict[str, str] | None = None,
        journal: str = "",
        journal_rc: int = 0,
        start_rc: int = 0,
    ) -> None:
        self.session, self.journal, self.journal_rc, self.start_rc = (
            session,
            journal,
            journal_rc,
            start_rc,
        )
        self.others = others or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        self.calls.append(args)
        if args[:3] == ["sudo", "-n", "journalctl"]:
            return subprocess.CompletedProcess(
                args, self.journal_rc, stdout=self.journal, stderr=""
            )
        if args[:3] == ["sudo", "-n", w.SYSTEMCTL]:
            return subprocess.CompletedProcess(
                args, self.start_rc, stdout="", stderr="denied" if self.start_rc else ""
            )
        assert args[:2] == [w.SYSTEMCTL, "show"]
        if args[2] == w.SESSION_UNIT:
            out = "\n".join(f"{k}={v}" for k, v in self.session.items())
        else:
            out = f"ActiveState={self.others.get(args[2], 'inactive')}"
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    @property
    def actions(self) -> list[list[str]]:
        return [c for c in self.calls if c[:3] == ["sudo", "-n", w.SYSTEMCTL]]


FAILED_PROPS = dict(FAILED.props)
STOPPED_PROPS = dict(STOPPED.props)


def test_stop_requested_reads_the_journal_since_the_run_began() -> None:
    box = _Box(FAILED_PROPS, journal="Starting x...\nStopping v2 trader daily session...\n")
    assert w.stop_requested(FAILED, box) is True
    since = box.calls[0][box.calls[0].index("--since") + 1]
    assert since == f"@{int(STARTED.timestamp()) + 1}"
    assert (
        w.stop_requested(FAILED, _Box(FAILED_PROPS, journal="Starting x...\nMain process exited\n"))
        is False
    )
    assert w.stop_requested(FAILED, _Box(FAILED_PROPS, journal_rc=1)) is None


def test_an_unreadable_neighbour_reads_as_busy() -> None:
    class _Broken(_Box):
        def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="")

    assert len(w.busy_units(_Broken({}))) == len(w.MONEY_PATH_UNITS)


# --- one tick, end to end ------------------------------------------------------------


class _Sends:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[tuple[str, str]] = []

    def __call__(self, text: str, *, auto_fix: str, **_kwargs: object) -> bool:
        self.sent.append((text, auto_fix))
        return self.ok


CMD = w.start_command("<box>", "us-east-1")


def _tick(
    box: _Box,
    sends: _Sends,
    tmp_path: Path,
    *,
    now: dt.datetime | None = None,
    objects: dict[str, Any] | None = None,
) -> w.Outcome:
    return w.tick(
        _store({BOOK_KEY: TODAYS_BOOK, **(objects or {})}),
        now=now or _at(12, 0),
        run=box,
        send=sends,
        state_dir=tmp_path,
        command=CMD,
    )


def test_a_failed_session_is_started_once_and_says_so(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS), _Sends()
    outcome = _tick(box, sends, tmp_path)
    assert outcome.decision.action == "start" and outcome.delivered
    assert box.actions == [["sudo", "-n", w.SYSTEMCTL, "start", "--no-block", w.SESSION_UNIT]]
    ((text, auto_fix),) = sends.sent
    assert "restarted the session at 12:00 ET" in auto_fix
    assert "adopts orders already at the broker" in auto_fix
    assert "Impact:" in text and "Auto-fix:" in text and "You:" in text
    state = json.loads((tmp_path / "2026-11-11.json").read_text())
    assert len(state["restarts"]) == 1


def test_a_stalled_session_is_restarted_not_started(tmp_path: Path) -> None:
    running = dict(RUNNING.props)
    watch = {f"trader/entry_watch/{DAY}.json": _watch(updated=_at(11, 30))}
    box, sends = _Box(running), _Sends()
    _tick(box, sends, tmp_path, objects=watch)
    assert box.actions == [["sudo", "-n", w.SYSTEMCTL, "restart", "--no-block", w.SESSION_UNIT]]


def test_the_cap_holds_across_ticks_and_the_give_up_is_sent_once(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS), _Sends()
    for minute in (0, 5, 10, 15, 20):
        _tick(box, sends, tmp_path, now=_at(12, minute))
    assert len(box.actions) == w.MAX_RESTARTS
    assert len(sends.sent) == w.MAX_RESTARTS + 1
    text, auto_fix = sends.sent[-1]
    assert auto_fix == "none left — 2 restarts used"
    assert "aws ssm send-command" in text and w.SESSION_UNIT in text


def test_a_refused_start_still_counts_against_the_cap(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS, start_rc=1), _Sends()
    outcome = _tick(box, sends, tmp_path)
    assert "failed" in outcome.decision.reason
    assert len(json.loads((tmp_path / "2026-11-11.json").read_text())["restarts"]) == 1


def test_an_operator_stop_is_reported_once_and_never_restarted(tmp_path: Path) -> None:
    box, sends = _Box(STOPPED_PROPS), _Sends()
    for minute in (0, 5, 10):
        outcome = _tick(box, sends, tmp_path, now=_at(12, minute))
        assert outcome.decision.report == "operator_stop"
    assert box.actions == []
    ((text, _),) = sends.sent
    assert "not restarted" in text and "stopped on purpose" in text
    assert "systemctl start --no-block" in text


def test_a_stop_request_in_the_journal_is_never_restarted(tmp_path: Path) -> None:
    box, sends = (
        _Box(FAILED_PROPS, journal="Stopping alpha-engine-trader-session.service - v2...\n"),
        _Sends(),
    )
    _tick(box, sends, tmp_path)
    assert box.actions == []


def test_the_kill_switch_is_honoured_end_to_end(tmp_path: Path) -> None:
    freeze = {
        w.KILL_SWITCH_KEY: {"engaged": True, "mode": "freeze", "trading_day": DAY, "since": "x"}
    }
    box, sends = _Box(FAILED_PROPS), _Sends()
    outcome = _tick(box, sends, tmp_path, objects=freeze)
    assert outcome.decision.report == "kill_switch"
    assert box.actions == []


def test_never_beside_the_reconcile_end_to_end(tmp_path: Path) -> None:
    box = _Box(FAILED_PROPS, others={"alpha-engine-trader-pin-smoke.service": "activating"})
    sends = _Sends()
    assert _tick(box, sends, tmp_path).decision.action == "wait"
    assert box.actions == [] and sends.sent == []


def test_a_completed_session_is_a_silent_no_op(tmp_path: Path) -> None:
    done = {f"trader/entry_watch/{DAY}.json": _watch("complete", _at(11, 0))}
    box, sends = _Box(STOPPED_PROPS), _Sends()
    assert _tick(box, sends, tmp_path, objects=done).decision.action == "none"
    assert box.actions == [] and sends.sent == []


def test_an_undelivered_notice_is_reported_and_retried(tmp_path: Path) -> None:
    box = _Box(STOPPED_PROPS)
    assert not _tick(box, _Sends(ok=False), tmp_path).delivered
    sends = _Sends()
    _tick(box, sends, tmp_path, now=_at(12, 5))
    assert len(sends.sent) == 1


def test_the_hard_stop_pass_stops_a_restarted_session(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS), _Sends()
    _tick(box, sends, tmp_path)
    box.session = dict(_session(started=_at(12, 0)).props)
    outcome = _tick(box, sends, tmp_path, now=_at(16, 5))
    assert outcome.decision.action == "hard_stop"
    assert box.actions[-1] == ["sudo", "-n", w.SYSTEMCTL, "stop", "--no-block", w.SESSION_UNIT]


def test_an_unreadable_state_file_counts_as_the_cap_reached(tmp_path: Path) -> None:
    (tmp_path / "2026-11-11.json").write_text("{not json")
    box, sends = _Box(FAILED_PROPS), _Sends()
    assert _tick(box, sends, tmp_path).decision.action == "give_up"
    assert box.actions == []


def test_main_does_nothing_outside_its_window() -> None:
    assert w.main([], now=_at(9, 0)) == 0
    assert w.main([], now=_at(12, 0, dt.date(2026, 11, 14))) == 0
    assert w.main(["x"]) == 2


def test_the_open_and_close_notices_name_the_watchdog_truthfully() -> None:
    from crucible_trader.box import market_alert as m

    assert (
        "session watchdog restarts" in m.OPEN_AUTO_FIX and "at most twice a day" in m.OPEN_AUTO_FIX
    )
    assert m.CLOSE_AUTO_FIX.startswith("none tonight") and "watchdog" in m.CLOSE_AUTO_FIX
    assert "nothing on the box retries or restarts" not in m.OPEN_AUTO_FIX + m.CLOSE_AUTO_FIX
    assert w.WINDOW_OPEN == dt.time(9, 45) and w.MAX_RESTARTS == 2  # the numbers those texts state


# --- back up after a down notice (Brian 2026-11-12) ----------------------------------


def test_a_running_session_after_a_down_notice_is_announced_once() -> None:
    d = w.decide(_facts(reported=frozenset({"give_up"})))
    assert d.action == "recovered" and "after the give up notice" in d.reason


def test_a_running_session_with_no_down_notice_stays_silent() -> None:
    assert w.decide(_facts(reported=frozenset())).action == "none"


def test_a_young_or_stale_session_is_not_announced_as_back() -> None:
    young = w.decide(_facts(session=_session(started=_at(11, 55)), reported=frozenset({"give_up"})))
    assert young.action == "none"
    stale = w.decide(_facts(watch=_watch(updated=_at(11, 30)), reported=frozenset({"give_up"})))
    assert stale.action != "recovered"


def test_back_up_after_out_of_restarts_end_to_end(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS), _Sends()
    for minute in (0, 5, 10):
        _tick(box, sends, tmp_path, now=_at(11, minute))
    assert sends.sent[-1][1] == "none left — 2 restarts used"
    # A manual start at 11:30; its watch writes.
    box.session = dict(_session(started=_at(11, 30)).props)
    watch = {f"trader/entry_watch/{DAY}.json": _watch(updated=_at(11, 58))}
    outcome = _tick(box, sends, tmp_path, now=_at(12, 0), objects=watch)
    assert outcome.decision.action == "recovered" and outcome.delivered
    text, auto_fix = sends.sent[-1]
    assert "running again" in text and auto_fix == "none needed"
    assert box.actions == [["sudo", "-n", w.SYSTEMCTL, "start", "--no-block", w.SESSION_UNIT]] * 2
    # Once: the next tick is silent.
    count = len(sends.sent)
    assert _tick(box, sends, tmp_path, now=_at(12, 5), objects=watch).decision.action == "none"
    assert len(sends.sent) == count


def test_a_second_death_after_recovery_is_announced_again(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS), _Sends()
    for minute in (0, 5, 10):
        _tick(box, sends, tmp_path, now=_at(11, minute))
    box.session = dict(_session(started=_at(11, 30)).props)
    watch = {f"trader/entry_watch/{DAY}.json": _watch(updated=_at(11, 58))}
    _tick(box, sends, tmp_path, now=_at(12, 0), objects=watch)
    box.session = dict(
        _session("failed", "exit-code", started=_at(11, 30), ended=_at(12, 30)).props
    )
    outcome = _tick(box, sends, tmp_path, now=_at(12, 35))
    assert outcome.decision.action == "give_up" and outcome.delivered
    assert sends.sent[-1][1] == "none left — 2 restarts used"


def test_an_undelivered_back_up_notice_is_retried(tmp_path: Path) -> None:
    state = tmp_path / "2026-11-11.json"
    state.write_text(json.dumps({"restarts": [], "reported": ["operator_stop"]}))
    box = _Box(dict(RUNNING.props))
    watch = {f"trader/entry_watch/{DAY}.json": _watch(updated=_at(11, 58))}
    assert not _tick(box, _Sends(ok=False), tmp_path, objects=watch).delivered
    sends = _Sends()
    _tick(box, sends, tmp_path, now=_at(12, 5), objects=watch)
    assert len(sends.sent) == 1 and json.loads(state.read_text())["reported"] == []


# --- a HELD session pages within one tick (alpha-engine-config-I14646) --------------
#
# The 2026-11 incident review (nous-ergon-ops-I2671): a session that holds (its
# ``ok`` run record's ``trader_session_served`` is 0, ``held: ...``) read as
# healthy. The watchdog now announces it on the first tick that sees it, from
# the 09:30 start to the close, once a day, and never in place of a retry. The
# 11-17 replay is synthetic: the reason is the shape the trader records.

RUN_KEY = f"runs/trader.session/{DAY}/run.json"
#: The 2026-11-17 hold: the session started at 09:30 and held at 09:31 because
#: the day's construction inputs were not yet published.
HELD_1117 = {
    "status": "ok",
    "calendar_date": TODAY.isoformat(),
    "metrics": [
        {
            "name": "trader_session_served",
            "value": 0.0,
            "status": "OK",
            "status_reason": "held: construction inputs for 2026-11-10 are not published",
        }
    ],
}


HOLD = _at(9, 31)


def _held(ended: dt.datetime = HOLD, result: str = "success") -> Any:
    return _session("inactive", result, ended=ended)


def _held_facts(**kw: Any) -> w.Facts:
    base: dict[str, Any] = {"session": _held(), "watch": None, "run": HELD_1117}
    base.update(kw)
    return _facts(**base)


def test_a_hold_is_paged_on_the_first_tick_after_the_start_before_the_restart_window() -> None:
    d = w.decide(_held_facts(now=_at(9, 35)))
    assert d.action == "page_held" and d.report == w.HELD
    assert "held at 09:31 ET and served nothing" in d.reason
    assert "construction inputs" in d.reason
    assert d.auto_fix.startswith("the watchdog starts it again from 09:51 ET, every 20 minutes")


def test_a_hold_inside_the_window_is_paged_before_its_retry_is_due() -> None:
    d = w.decide(_held_facts(now=_at(10, 0), session=_held(ended=_at(9, 50))))
    assert d.action == "page_held" and "from 10:10 ET" in d.auto_fix


def test_the_page_names_the_first_retry_at_the_window_open_at_the_earliest() -> None:
    d = w.decide(_held_facts(now=_at(9, 31), session=_held(ended=_at(9, 20))))
    assert d.action == "page_held" and "from 09:45 ET" in d.auto_fix


def test_a_due_retry_is_never_delayed_by_the_page() -> None:
    d = w.decide(_held_facts(now=_at(9, 55)))
    assert d.action == "retry_held"


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"stop_requested": True}, "did not end cleanly"),
        ({"session": _held(result="exit-code")}, "did not end cleanly"),
        ({"held_retries": w.MAX_HELD_RETRIES}, "held retries for today are used"),
        ({"kill_switch": ("engaged", "freeze since x")}, "kill switch is engaged"),
        ({"now": _at(15, 52), "session": _held(ended=_at(15, 51))}, "no retry is left today"),
    ],
)
def test_the_page_says_when_no_retry_follows(kw: dict[str, Any], why: str) -> None:
    base: dict[str, Any] = {"now": _at(9, 35)}
    base.update(kw)
    d = w.decide(_held_facts(**base))
    assert d.action == "page_held" and d.auto_fix.startswith("none: ") and why in d.auto_fix


@pytest.mark.parametrize(
    "kw",
    [
        {"reported": frozenset({w.HELD})},  # once a day
        {"run": SERVED_RUN},  # it served
        {"run": None},
        {"run": {**HELD_1117, "calendar_date": "2026-11-10"}},  # an after-hours hold
        {"session": _session()},  # running: a retry in flight
        {"session": _session("activating", started=_at(9, 30))},
        {"session": _session("inactive", started=_at(16, 0, dt.date(2026, 11, 10)))},
        {"session": _session("inactive", started=None)},
        {"watch": _watch("complete")},
        {"now": _at(9, 25)},  # before the session's start
    ],
)
def test_no_page_without_a_held_session_of_today(kw: dict[str, Any]) -> None:
    base: dict[str, Any] = {"now": _at(9, 35)}
    base.update(kw)
    assert w.decide(_held_facts(**base)).action != "page_held"


def test_a_record_without_a_calendar_date_still_pages() -> None:
    d = w.decide(_held_facts(now=_at(9, 35), run=HELD_RUN))
    assert d.action == "page_held"


def test_a_retry_that_runs_after_the_page_is_announced_as_running_again() -> None:
    d = w.decide(
        _facts(
            now=_at(10, 30),
            session=_session(started=_at(10, 11)),
            watch=_watch(updated=_at(10, 28)),
            reported=frozenset({w.HELD}),
        )
    )
    assert d.action == "recovered" and "after the held notice" in d.reason


def test_the_1117_hold_pages_within_fifteen_minutes_and_once(tmp_path: Path) -> None:
    """The 2026-11-17 day: held at 09:31, inputs late, a retry serves at 10:11."""
    box, sends = _Box(dict(_held().props)), _Sends()
    objects = {RUN_KEY: HELD_1117}

    page = _tick(box, sends, tmp_path, now=_at(9, 35), objects=objects)
    assert page.decision.action == "page_held" and page.delivered
    assert _at(9, 35) - HOLD <= dt.timedelta(minutes=15)
    ((text, auto_fix),) = sends.sent
    assert "HELD" in text and "construction inputs" in text and "You:" in text
    assert "systemctl start --no-block" in text and auto_fix in text
    assert box.actions == []

    for minute in (40, 45):  # the page is not repeated while the spacing runs
        assert _tick(box, sends, tmp_path, now=_at(9, minute), objects=objects).decision.action == (
            "none"
        )
    # The first retry is due at 09:51: it starts the session, quietly.
    retry = _tick(box, sends, tmp_path, now=_at(9, 51), objects=objects)
    assert retry.decision.action == "retry_held"
    assert len(box.actions) == 1 and len(sends.sent) == 1
    # The retry holds again at 09:52; the second retry at 10:12 is quiet too.
    box.session = dict(_session("inactive", started=_at(9, 51), ended=_at(9, 52)).props)
    assert _tick(box, sends, tmp_path, now=_at(10, 0), objects=objects).decision.action == "none"
    assert _tick(box, sends, tmp_path, now=_at(10, 12), objects=objects).decision.action == (
        "retry_held"
    )
    assert len(box.actions) == 2 and len(sends.sent) == 1
    # The inputs landed: that retry serves (its run record is ok from its start).
    box.session = dict(_session(started=_at(10, 12)).props)
    served = {RUN_KEY: SERVED_RUN}
    back = _tick(box, sends, tmp_path, now=_at(10, 15), objects=served)
    assert back.decision.action == "recovered" and back.delivered
    assert "running again" in sends.sent[-1][0] and "retry served" in sends.sent[-1][0]
    assert len(sends.sent) == 2
    state = json.loads((tmp_path / "2026-11-11.json").read_text())
    assert w.HELD not in state["reported"]
    # Once: the served day is then done and silent.
    assert _tick(box, sends, tmp_path, now=_at(10, 20), objects=served).decision.action == "none"
    assert len(sends.sent) == 2


def test_an_undelivered_page_is_sent_again_on_the_next_tick(tmp_path: Path) -> None:
    box = _Box(dict(_held().props))
    objects = {RUN_KEY: HELD_1117}
    assert not _tick(box, _Sends(ok=False), tmp_path, now=_at(9, 35), objects=objects).delivered
    sends = _Sends()
    assert _tick(box, sends, tmp_path, now=_at(9, 40), objects=objects).delivered
    assert len(sends.sent) == 1


def test_a_retry_notice_stands_in_for_an_undelivered_page(tmp_path: Path) -> None:
    """Telegram down at the page: the retry still runs, and its notice is the page."""
    box = _Box(dict(_held().props))
    objects = {RUN_KEY: HELD_1117}
    _tick(box, _Sends(ok=False), tmp_path, now=_at(9, 35), objects=objects)
    sends = _Sends()
    retry = _tick(box, sends, tmp_path, now=_at(9, 51), objects=objects)
    assert retry.decision.action == "retry_held" and len(box.actions) == 1
    ((text, _),) = sends.sent
    assert "held; retried" in text
    assert w.HELD in json.loads((tmp_path / "2026-11-11.json").read_text())["reported"]
    # It holds again: no separate page follows.
    box.session = dict(_session("inactive", started=_at(9, 51), ended=_at(9, 52)).props)
    assert _tick(box, sends, tmp_path, now=_at(9, 55), objects=objects).decision.action == "none"
    assert len(sends.sent) == 1


def test_a_refused_held_retry_is_still_reported_after_the_page(tmp_path: Path) -> None:
    box, sends = _Box(dict(_held().props), start_rc=1), _Sends()
    objects = {RUN_KEY: HELD_1117}
    _tick(box, sends, tmp_path, now=_at(9, 35), objects=objects)
    retry = _tick(box, sends, tmp_path, now=_at(9, 51), objects=objects)
    assert "failed" in retry.decision.reason and len(sends.sent) == 2


def test_main_pages_from_the_session_start(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dt.datetime] = []

    def tick(_store: object, *, now: dt.datetime, **_kw: object) -> w.Outcome:
        seen.append(now)
        return w.Outcome(w.Decision("page_held", "held"))

    monkeypatch.setattr(w, "read_env_file", lambda _path: {})
    monkeypatch.setattr(w, "open_store", lambda _env: _store({}))
    monkeypatch.setattr(w, "tick", tick)
    assert w.main([], now=_at(9, 30)) == 0 and seen == [_at(9, 30)]
    assert w.main([], now=_at(9, 29)) == 0 and seen == [_at(9, 30)]


# --- a missing book is judged from 09:31 (alpha-engine-config-I15808) ---------------

BOOK_KEY = f"trader/order_books/{DAY}.json"


def _book(written: dt.datetime) -> dict[str, Any]:
    """The decision day's book as the producer writes it, built at ``written``."""
    return order_book_document(
        target_book(DAY), previous_weights=None, written_at_utc=_iso(written)
    )


#: Today's book (session 2026-11-11), and one filed under the same key but built
#: for the session before it.
TODAYS_BOOK = _book(_at(9, 52))
OTHER_SESSION_BOOK = _book(_at(9, 52, dt.date(2026, 11, 10)))
PROGRESS_KEY = f"runs/trader.session/{DAY}/progress.json"


def _progress(*steps: tuple[str, dt.datetime], begun: dt.datetime = STARTED) -> dict[str, Any]:
    return {
        "schema_version": "trader_session_progress.v1",
        "trading_day": DAY,
        "attempts": [
            {
                "pid": 1,
                "started_at_utc": _iso(begun),
                "steps": [{"step": s, "at_utc": _iso(at)} for s, at in steps],
            }
        ],
    }


def _stalled(**kw: Any) -> w.Facts:
    """The 2026-12-09 shape: running since 09:30, no book, no watch, no progress."""
    base: dict[str, Any] = {"now": _at(9, 40), "watch": None, "book": "absent"}
    base.update(kw)
    return _facts(**base)


def test_a_running_session_with_no_book_and_no_progress_is_restarted_at_09_40() -> None:
    d = w.decide(_stalled())
    assert d.action == "restart"
    assert "started at 09:30 ET and has written no order book" in d.reason
    assert "no start-up step is on its progress record" in d.reason and "10 minutes ago" in d.reason


def test_the_stall_names_the_last_step_reached() -> None:
    progress = _progress(("started", _at(9, 31)), ("gateway_connected", _at(9, 32)))
    d = w.decide(_stalled(progress=progress))
    assert d.action == "restart"
    assert "its last start-up step was gateway_connected at 09:32 ET, 8 minutes ago" in d.reason


@pytest.mark.parametrize(
    "kw",
    [
        {"book": "present"},
        {"book": "unreadable"},  # unknown is not absent: the stale-watch rule still applies
        {"progress_readable": False},
        {"progress": _progress(("account_read", _at(9, 36)))},  # moving: six minutes not up
        {"progress": _progress(("book_saved", _at(9, 33)))},  # past the book: the watch rules
        {"watch": _watch(updated=_at(9, 34))},  # a watch is written after the book
        {"now": _at(9, 35)},  # five minutes from the start: too young to judge
        {"now": _at(9, 30)},  # before 09:31
        {"session": FAILED},  # not running: the restart window governs it
        {"session": _session(started=_at(15, 0, dt.date(2026, 11, 10)))},  # not today's run
        {"run": {"status": "ok"}},  # finished
    ],
)
def test_the_missing_book_rule_does_not_fire(kw: dict[str, Any]) -> None:
    # The 09:35 page already went out: only the restart rule is judged here.
    assert w.decide(_stalled(reported=frozenset({w.BOOK_ABSENT}), **kw)).action == "none"


def test_an_earlier_runs_progress_does_not_count_for_this_run() -> None:
    restarted = _session(started=_at(9, 41))
    earlier = _progress(("inputs_read", _at(9, 33)), begun=_at(9, 30))
    d = w.decide(_stalled(session=restarted, progress=earlier, now=_at(9, 50)))
    # Inside the window, where the stale-watch rule calls a 9-minute run too young.
    assert d.action == "restart" and "started at 09:41 ET" in d.reason
    assert "no start-up step" in d.reason


def test_every_guard_still_holds_the_early_restart() -> None:
    switch = w.decide(_stalled(kill_switch=("engaged", "freeze since x")))
    assert switch.action == "hold" and switch.report == "kill_switch"
    chain = w.decide(_stalled(chain=("engaged", "a later run claimed index 4")))
    assert chain.action == "hold" and chain.report == "chain"
    assert w.decide(_stalled(busy=("alpha-engine-trader-reconcile.service",))).action == "wait"
    capped = w.decide(_stalled(restarts=w.MAX_RESTARTS))
    assert capped.action == "give_up" and capped.report == "give_up"


def test_last_progress_reads_only_what_it_understands() -> None:
    since = _at(9, 30)
    assert w.last_progress(None, since) is None
    assert w.last_progress({"attempts": "x"}, since) is None
    assert w.last_progress({"attempts": ["x", {"started_at_utc": "bad"}]}, since) is None
    begun = _iso(_at(9, 31))
    assert w.last_progress({"attempts": [{"started_at_utc": begun, "steps": "x"}]}, since) is None
    steps = ["x", {"step": "started", "at_utc": "bad"}, {"step": "started", "at_utc": begun}]
    doc = {"attempts": [{"started_at_utc": begun, "steps": steps}]}
    assert w.last_progress(doc, since) == ("started", _at(9, 31))


def test_a_stalled_start_is_restarted_end_to_end_with_its_journal_saved(tmp_path: Path) -> None:
    box = _Box(dict(RUNNING.props), journal="09:30 Starting v2 trader daily session...\n")
    sends = _Sends()
    store = _store({PROGRESS_KEY: _progress(("started", _at(9, 31)))})
    outcome = w.tick(store, now=_at(9, 40), run=box, send=sends, state_dir=tmp_path, command=CMD)

    assert outcome.decision.action == "restart"
    assert box.actions == [["sudo", "-n", w.SYSTEMCTL, "restart", "--no-block", w.SESSION_UNIT]]
    journal = f"runs/trader.session/{DAY}/journal/20261111T144000Z.txt"
    s3 = cast(_S3, store.client)
    assert s3.puts == {
        f"crucible/{journal}": (
            b"09:30 Starting v2 trader daily session...\n",
            "text/plain; charset=utf-8",
        )
    }
    reads = [c for c in box.calls if c[:3] == ["sudo", "-n", "journalctl"]]
    assert reads and reads[-1][reads[-1].index("--lines") + 1] == str(w.JOURNAL_LINES)
    # The journal is read before the restart that ends the run it describes.
    assert box.calls.index(reads[-1]) < box.calls.index(box.actions[0])
    (_, _), (text, _) = sends.sent
    assert f"saved at {journal}" in text
    assert "its last start-up step was started at 09:31 ET" in text


def test_a_present_or_unreadable_book_is_left_to_the_other_rules(tmp_path: Path) -> None:
    """Never restarted early; an unreadable book is unknown, so it is paged (09:35 rule)."""
    for objects, failing, action in (
        ({BOOK_KEY: TODAYS_BOOK}, (), "none"),
        ({}, (f"crucible/{BOOK_KEY}",), "page_book"),
    ):
        box, sends = _Box(dict(RUNNING.props)), _Sends()
        store = _store(objects, failing=failing)
        outcome = w.tick(
            store, now=_at(9, 40), run=box, send=sends, state_dir=tmp_path / action, command=CMD
        )
        assert outcome.decision.action == action and box.actions == []


def test_an_unreadable_progress_record_is_left_to_the_other_rules(tmp_path: Path) -> None:
    box, sends = _Box(dict(RUNNING.props)), _Sends()
    store = _store({}, failing=[f"crucible/{PROGRESS_KEY}"])
    outcome = w.tick(store, now=_at(9, 40), run=box, send=sends, state_dir=tmp_path, command=CMD)
    # Not restarted early; the absent book is still paged.
    assert outcome.decision.action == "page_book" and box.actions == []


def test_a_journal_that_cannot_be_saved_never_stops_the_restart(tmp_path: Path) -> None:
    box, sends = _Box(FAILED_PROPS), _Sends()
    refused = w.tick(
        _store({}, refuse_puts=True),
        now=_at(12, 0),
        run=box,
        send=sends,
        state_dir=tmp_path,
        command=CMD,
    )
    assert refused.decision.action == "start" and len(box.actions) == 1
    assert "its journal tail was not saved (_ClientError: AccessDenied)" in refused.decision.reason

    unread = _Box(FAILED_PROPS, journal_rc=1)
    note = w.save_journal(_store({}), now=_at(12, 0), run=unread)
    assert note.startswith("its journal tail was not saved (journalctl exited 1")


def test_a_held_retry_saves_no_journal(tmp_path: Path) -> None:
    store = _store({RUN_KEY: HELD_1117})
    box, sends = _Box(dict(_held().props)), _Sends()
    outcome = w.tick(store, now=_at(9, 51), run=box, send=sends, state_dir=tmp_path, command=CMD)
    assert outcome.decision.action == "retry_held"
    assert cast(_S3, store.client).puts == {}


# --- a book still absent at 09:35 pages (alpha-engine-config-I15808) ----------------


def _due(**kw: Any) -> w.Facts:
    """09:35, the 2026-12-09 shape: running since 09:30, no book, no watch."""
    return _stalled(**{"now": _at(9, 35), **kw})


def test_a_book_absent_at_09_35_pages_once_with_where_the_session_is() -> None:
    d = w.decide_book(_due())
    assert d is not None and d.action == "page_book" and d.report == w.BOOK_ABSENT
    assert d.reason == (
        "at 09:35 ET today's order book is absent, due by 09:35 ET; the session is running "
        "since 09:30 ET; no start-up step is on its progress record yet"
    )
    assert d.auto_fix == w.SESSION_WATCHDOG_AUTO_FIX
    stepped = w.decide_book(_due(progress=_progress(("gateway_connected", _at(9, 31)))))
    assert stepped is not None
    assert "its last start-up step was gateway_connected at 09:31 ET" in stepped.reason
    unreadable = w.decide_book(_due(book="unreadable", book_problem="the read failed: x"))
    assert unreadable is not None
    assert "today's order book is not usable (the read failed: x)" in unreadable.reason


@pytest.mark.parametrize(
    ("session", "where"),
    [
        (_session("inactive", "success", started=None), "the session has not started today"),
        (
            _session("failed", "exit-code", ended=_at(9, 33)),
            "the session started at 09:30 ET and is failed (result exit-code)",
        ),
    ],
)
def test_a_session_that_is_not_running_is_named_on_the_page(session: Unit, where: str) -> None:
    d = w.decide_book(_due(session=session))
    assert d is not None and d.action == "page_book" and d.reason.endswith(where)


def test_the_page_says_the_kill_switch_holds_the_restart() -> None:
    d = w.decide_book(_due(kill_switch=("engaged", "freeze since x")))
    assert d is not None and d.action == "page_book"
    assert (
        d.auto_fix
        == "none: the kill switch is engaged (freeze since x), so the watchdog does not restart it"
    )


@pytest.mark.parametrize(
    "kw",
    [
        {"now": _at(9, 34)},  # before the book is due
        {"book": "present"},
        {"reported": frozenset({w.BOOK_ABSENT})},  # once a day
        # A done day whose record says the book was not written: crucible
        # alerts.evaluate_order_book pages that (trader.order_book), as it
        # does a record with no book row at all.
        {"run": {"status": "ok"}},
        {"run": {"status": "ok", "metrics": ["x", {"name": ORDER_BOOK_METRIC, "status": "FAIL"}]}},
        {"run": HELD_RUN},  # a held day: the held page owns it
        {"now": _at(15, 51)},  # after the last restart: the close notice owns the day
        {"now": _at(9, 35, dt.date(2026, 11, 26))},  # Thanksgiving: no session
    ],
)
def test_the_book_page_is_not_sent(kw: dict[str, Any]) -> None:
    assert w.decide_book(_due(**kw)) is None


@pytest.mark.parametrize(("start_rc", "notice_delivered"), [(1, True), (0, False)])
def test_failed_remediation_at_the_deadline_still_pages(
    tmp_path: Path, start_rc: int, notice_delivered: bool
) -> None:
    box = _Box(dict(_session(started=_at(9, 29)).props), start_rc=start_rc)
    sends = _Sends()

    def send(text: str, *, auto_fix: str, **_kwargs: object) -> bool:
        sends(text, auto_fix=auto_fix)
        return "order book MISSING" in text or notice_delivered

    outcome = w.tick(_store({}), now=_at(9, 35), run=box, send=send, state_dir=tmp_path)
    assert outcome.decision.action == "restart" and len(box.actions) == 1
    assert outcome.delivered is notice_delivered
    assert ("systemctl restart` failed" in outcome.decision.reason) == bool(start_rc)
    assert "order book MISSING at 09:35 ET" in sends.sent[0][0]
    assert len(sends.sent) == 2
    if start_rc:
        assert "session restart failed" in sends.sent[1][0]
    state = w.load_state(tmp_path / f"{TODAY}.json")
    assert state.reported == [w.BOOK_ABSENT] and w.restarts_used(state) == 1


def test_an_ok_run_that_says_its_book_was_written_still_pages_a_missing_book() -> None:
    """Nothing else pages this: the harness's book alarm reads the same OK row."""
    run = {"status": "ok", "metrics": [{"name": ORDER_BOOK_METRIC, "status": "OK"}]}
    d = w.decide_book(_due(run=run))
    assert d is not None and d.action == "page_book"


def test_a_book_key_holding_another_sessions_book_is_no_book_for_the_early_restart(
    tmp_path: Path,
) -> None:
    """The session has not written today's book; the progress guards still hold."""
    box, sends = _Box(dict(RUNNING.props)), _Sends()
    store = _store({BOOK_KEY: OTHER_SESSION_BOOK})
    outcome = w.tick(store, now=_at(9, 40), run=box, send=sends, state_dir=tmp_path, command=CMD)
    assert outcome.decision.action == "restart" and len(box.actions) == 1
    assert (
        "has written no order book for today (the book key holds: it is the book for session "
        "2026-11-10, not 2026-11-11)" in outcome.decision.reason
    )


def test_inside_the_window_a_quiet_tick_pages_the_missing_book() -> None:
    young = _session(started=_at(9, 55))  # started by hand, too young to judge
    d = w.decide_book(_due(session=young, now=_at(10, 0)))
    assert d is not None and d.action == "page_book" and "running since 09:55 ET" in d.reason


def test_the_09_35_page_end_to_end(tmp_path: Path) -> None:
    box, sends = _Box(dict(RUNNING.props)), _Sends()
    store = _store({PROGRESS_KEY: _progress(("started", _at(9, 31)))})
    page = w.tick(store, now=_at(9, 35), run=box, send=sends, state_dir=tmp_path, command=CMD)

    assert page.decision.action == "page_book" and page.delivered and box.actions == []
    ((text, auto_fix),) = sends.sent
    assert "order book MISSING at 09:35 ET" in text and "last start-up step was started" in text
    assert "You:" in text and "systemctl start --no-block" in text and auto_fix in text
    state = json.loads((tmp_path / "2026-11-11.json").read_text())
    assert w.BOOK_ABSENT in state["reported"]
    # A watch can be fresh while the book is unreadable, empty or another
    # session's. None of them is today's book: keep the alarm open.
    watch = {f"{w.ENTRY_WATCH_PREFIX}{DAY}.json": _watch(updated=_at(9, 45))}
    for minute, store in (
        (45, _store(watch, failing=[f"crucible/{BOOK_KEY}"])),
        (50, _store({**watch, BOOK_KEY: {}})),
        (55, _store({**watch, BOOK_KEY: OTHER_SESSION_BOOK})),
    ):
        outcome = w.tick(store, now=_at(9, minute), run=box, send=sends, state_dir=tmp_path)
        assert outcome.decision.action == "none" and len(sends.sent) == 1
        assert w.load_state(tmp_path / f"{TODAY}.json").reported == [w.BOOK_ABSENT]

    # Reading today's book closes the alarm even if there is no entry watch yet.
    present = _store({BOOK_KEY: TODAYS_BOOK})
    young = _Box(dict(_session(started=_at(9, 51)).props))
    for minute in (55, 56):
        w.tick(present, now=_at(9, minute), run=young, send=sends, state_dir=tmp_path)
    assert sum("order book available" in text for text, _ in sends.sent) == 1
    assert w.load_state(tmp_path / f"{TODAY}.json").reported == [
        w.BOOK_ABSENT,
        w.BOOK_RECOVERED,
    ]


@pytest.mark.parametrize(
    ("objects", "failing", "problem"),
    [
        ({BOOK_KEY: {}}, (), f"not the {DAY} order book"),
        ({BOOK_KEY: {**TODAYS_BOOK, "rows": [None]}}, (), "invalid order book row 0"),
        (
            {BOOK_KEY: {**TODAYS_BOOK, "rows": [{"ticker": "AAA", "target_weight": "0.5"}]}},
            (),
            "invalid order book row 0: fields do not match",
        ),
        *[
            ({BOOK_KEY: {**TODAYS_BOOK, "rows": rows}}, (), detail)
            for rows, detail in invalid_book_rows(TODAYS_BOOK["rows"])
        ],
        (
            {BOOK_KEY: OTHER_SESSION_BOOK},
            (),
            "it is the book for session 2026-11-10, not 2026-11-11",
        ),
        ({BOOK_KEY: {**TODAYS_BOOK, "session_date": None}}, (), "session_date None is not"),
        ({BOOK_KEY: {**TODAYS_BOOK, "schema_version": "x"}}, (), "schema_version 'x' is not"),
        ({}, (f"crucible/{BOOK_KEY}",), "the read failed: InternalError"),
    ],
)
def test_a_document_that_is_not_todays_book_pages_even_beside_a_complete_watch(
    tmp_path: Path, objects: dict[str, Any], failing: tuple[str, ...], problem: str
) -> None:
    """The producer's own check decides; a completed watch never stands in for the book."""
    watch = {f"{w.ENTRY_WATCH_PREFIX}{DAY}.json": _watch("complete", _at(9, 34))}
    store = _store({**objects, **watch}, failing=failing)
    box, sends = _Box(dict(RUNNING.props)), _Sends()
    page = w.tick(store, now=_at(9, 35), run=box, send=sends, state_dir=tmp_path, command=CMD)
    assert page.decision.action == "page_book" and page.delivered
    assert f"today's order book is not usable ({problem}" in page.decision.reason
    assert len(sends.sent) == 1 and box.actions == []
    outcome = w.tick(store, now=_at(9, 36), run=box, send=sends, state_dir=tmp_path)
    assert outcome.decision.action == "none" and len(sends.sent) == 1
    assert w.load_state(tmp_path / f"{TODAY}.json").reported == [w.BOOK_ABSENT]


def test_an_undelivered_book_page_is_sent_again(tmp_path: Path) -> None:
    box = _Box(dict(RUNNING.props))
    store = _store({})
    first = w.tick(
        store, now=_at(9, 35), run=box, send=_Sends(ok=False), state_dir=tmp_path, command=CMD
    )
    assert first.decision.action == "page_book" and not first.delivered

    def deliver_restart(text: str, *, auto_fix: str, **_kwargs: object) -> bool:
        return "restarted by the watchdog" in text

    restarted = w.tick(
        store, now=_at(9, 40), run=box, send=deliver_restart, state_dir=tmp_path, command=CMD
    )
    assert restarted.decision.action == "restart" and not restarted.delivered
    sends = _Sends()
    young = _Box(dict(_session(started=_at(9, 41)).props))
    second = w.tick(store, now=_at(9, 45), run=young, send=sends, state_dir=tmp_path, command=CMD)
    assert second.decision.action == "page_book" and len(sends.sent) == 1
