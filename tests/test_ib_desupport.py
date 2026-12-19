"""IB warning 2172: thresholds, dedup key, retry after a failed alert, a report that
never blocks the connect (alpha-engine-config-I16368)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import runpy
import sys
import threading

import pytest

import crucible_trader.ib_desupport as d
from crucible_trader.box.notify import Delivery

TODAY = dt.date(2026, 11, 1)
WHEN = dt.date(2026, 12, 15)


def _text(when: dt.date = WHEN) -> str:
    return f"This version of IB Gateway will be desupported on {when:%Y%m%d}."


class Recorder:
    """An ops-alert sender that fails its first ``failures`` publishes, then
    returns ``then``."""

    def __init__(self, failures: int = 0, then: Delivery = Delivery.DELIVERED) -> None:
        self.failures = failures
        self.then = then
        self.calls: list[tuple[str, dict[str, object]]] = []

    def __call__(self, message: str, **kwargs: object) -> Delivery:
        self.calls.append((message, kwargs))
        return self.then if len(self.calls) > self.failures else Delivery.FAILED


def _inline(target) -> None:
    """A synchronous ``spawn`` for tests that assert on what was reported."""
    target()


def _days_before(days: int) -> dt.date:
    return WHEN - dt.timedelta(days=days)


class TestThresholds:
    def test_46_days_out_logs_info_and_sends_nothing(self, caplog) -> None:
        sent = Recorder()
        with caplog.at_level(logging.INFO, logger=d.__name__):
            assert d.report_ib_warning(2172, _text(), today=_days_before(46), alert=sent) is None
        assert sent.calls == []
        assert [r.levelno for r in caplog.records] == [logging.INFO]

    @pytest.mark.parametrize(
        ("days", "severity"),
        [(45, "warning"), (15, "warning"), (14, "error"), (0, "error"), (-3, "error")],
    )
    def test_from_45_days_a_warning_and_from_14_an_error(self, caplog, days, severity) -> None:
        sent, today = Recorder(), _days_before(days)
        with caplog.at_level(logging.WARNING, logger=d.__name__):
            assert d.report_ib_warning(2172, _text(), today=today, alert=sent) is Delivery.DELIVERED
        ((message, kwargs),) = sent.calls
        assert kwargs == {
            "severity": severity,
            "source": "ibgateway_desupport",
            "dedup_key": f"ib-2172-2026-12-15-{severity}",
            "dedup_window_min": 24 * 60,
        }
        assert f"({days} day(s) away)" in message and d.UPGRADE_STEP in message
        assert ("before 2026-12-15." in message) is (severity == "error")
        assert any("IB warning 2172" in r.getMessage() for r in caplog.records)

    def test_a_string_code_is_read_as_2172(self) -> None:
        sent = Recorder()
        assert d.report_ib_warning(" 2172 ", _text(), today=TODAY, alert=sent) is Delivery.DELIVERED
        assert len(sent.calls) == 1


class TestDedupKey:
    def test_the_key_is_the_executors_key_exactly(self) -> None:
        # crucible-executor executor/ibgateway_health.py:
        # f"ib-{IB_WARNING_DESUPPORT}-{when.isoformat()}-{severity}", source
        # ibgateway_desupport, 24 h window: one delivery from either covers both.
        assert d.dedup_key(WHEN, "warning") == "ib-2172-2026-12-15-warning"
        assert (d.SOURCE, d.DEDUP_WINDOW_MIN) == ("ibgateway_desupport", 24 * 60)

    def test_the_key_does_not_roll_with_the_day(self) -> None:
        sent = Recorder()
        d.report_ib_warning(2172, _text(), today=dt.date(2026, 11, 1), alert=sent)
        d.report_ib_warning(2172, _text(), today=dt.date(2026, 11, 2), alert=sent)
        keys = {str(kwargs["dedup_key"]) for _, kwargs in sent.calls}
        assert keys == {"ib-2172-2026-12-15-warning"}

    def test_the_default_day_is_the_utc_day(self) -> None:
        sent = Recorder()
        assert d.report_ib_warning(2172, _text(dt.date(2099, 1, 1)), alert=sent) is None
        assert sent.calls == []  # far out: nothing due, and no clock injected
        d.report_ib_warning(2172, _text(dt.date(2000, 1, 1)), alert=sent)
        assert sent.calls[0][1]["dedup_key"] == "ib-2172-2000-01-01-error"


class TestDelivery:
    def test_an_all_channel_failure_is_not_delivered_and_the_next_connect_retries(
        self, caplog
    ) -> None:
        sent = Recorder(failures=1)
        with caplog.at_level(logging.WARNING, logger=d.__name__):
            assert d.report_ib_warning(2172, _text(), today=TODAY, alert=sent) is Delivery.FAILED
        assert any("not delivered" in r.getMessage() for r in caplog.records)
        assert d.report_ib_warning(2172, _text(), today=TODAY, alert=sent) is Delivery.DELIVERED
        first, second = sent.calls
        assert first == second, "the retry carries the same key, so one delivery is counted"

    def test_a_publish_held_by_dedup_or_a_mute_is_not_a_failure(self, caplog) -> None:
        sent = Recorder(then=Delivery.HELD)
        with caplog.at_level(logging.WARNING, logger=d.__name__):
            assert d.report_ib_warning(2172, _text(), today=TODAY, alert=sent) is Delivery.HELD
        assert not any("not delivered" in r.getMessage() for r in caplog.records)

    def test_a_sender_that_raises_never_reaches_the_connect(self, caplog) -> None:
        def broken(message: str, **_kwargs: object) -> bool:
            raise RuntimeError("no route")

        with caplog.at_level(logging.WARNING, logger=d.__name__):
            assert d.report_ib_warning(2172, _text(), today=TODAY, alert=broken) is Delivery.FAILED
        assert any("check failed: RuntimeError" in r.getMessage() for r in caplog.records)

    def test_the_default_sender_is_the_box_ops_alert(self, monkeypatch) -> None:
        from crucible_trader.box import notify

        calls: list[dict[str, object]] = []

        def fake(message: str, **kwargs: object) -> Delivery:
            calls.append({"message": message, **kwargs})
            return Delivery.DELIVERED

        monkeypatch.setattr(notify, "send_ops_alert", fake)
        assert d.report_ib_warning(2172, _text(), today=TODAY) is Delivery.DELIVERED
        assert calls[0]["severity"] == "warning" and calls[0]["source"] == d.SOURCE


class TestNotReported:
    @pytest.mark.parametrize("code", [2104, "2158", None, 2172.0])
    def test_other_codes_are_ignored(self, code) -> None:
        sent = Recorder()
        assert d.report_ib_warning(code, _text(), today=TODAY, alert=sent) is None
        assert sent.calls == []

    @pytest.mark.parametrize("text", ["will be desupported soon", "desupported on 20261399"])
    def test_a_2172_without_a_valid_date_is_logged_not_sent(self, caplog, text) -> None:
        sent = Recorder()
        with caplog.at_level(logging.WARNING, logger=d.__name__):
            assert d.report_ib_warning(2172, text, today=TODAY, alert=sent) is None
        assert sent.calls == []
        assert any("no desupport date" in r.getMessage() for r in caplog.records)


class _Event:
    def __init__(self) -> None:
        self.handlers: list = []

    def connect(self, handler) -> None:
        self.handlers.append(handler)

    def disconnect(self, handler) -> None:
        self.handlers.remove(handler)

    def emit(self, *args) -> None:
        for handler in list(self.handlers):
            handler(*args)


class _Client:
    def __init__(self) -> None:
        self.errorEvent = _Event()


class TestWatch:
    def test_records_in_the_callback_and_reports_after_the_block(self, monkeypatch) -> None:
        client, sent = _Client(), Recorder()
        monkeypatch.setattr(d, "report_ib_warning", _reporting_into(sent))
        with d.desupport_watch(client, alert=sent, spawn=_inline):
            client.errorEvent.emit(-1, 2172, _text())
            client.errorEvent.emit(-1, 2172, _text())  # the same warning twice: one report
            client.errorEvent.emit(-1, 2104, "Market data farm connection is OK")
            assert sent.calls == [], "nothing is published inside the SDK callback"
        assert len(sent.calls) == 1
        assert client.errorEvent.handlers == []

    def test_reports_even_when_the_block_raises(self, monkeypatch) -> None:
        client, sent = _Client(), Recorder()
        monkeypatch.setattr(d, "report_ib_warning", _reporting_into(sent))
        with pytest.raises(ConnectionError), d.desupport_watch(client, alert=sent, spawn=_inline):
            client.errorEvent.emit(-1, 2172, _text())
            raise ConnectionError("dropped")
        assert len(sent.calls) == 1

    def test_a_client_without_an_error_event_is_a_no_op(self) -> None:
        with d.desupport_watch(object()):
            pass

    def test_the_block_returns_while_the_publisher_is_blocked(self, monkeypatch) -> None:
        """A degraded AWS must never stall a connect (the kill switch, the open's
        order session) behind this informational alert."""
        client, started, release, done = _Client(), *(threading.Event() for _ in range(3))
        monkeypatch.setattr(d, "report_ib_warning", _reporting_into(Recorder()))

        threads: list[threading.Thread] = []

        def blocked(message: str, **_kwargs: object) -> Delivery:
            threads.append(threading.current_thread())
            started.set()
            release.wait(timeout=10)
            done.set()
            return Delivery.DELIVERED

        with d.desupport_watch(client, alert=blocked):
            client.errorEvent.emit(-1, 2172, _text())
        # The block has exited; the publish is still blocked on its own thread.
        assert started.wait(timeout=5), "the publish started"
        assert not done.is_set(), "the connect returned while the publish was blocked"
        (thread,) = threads
        assert thread is not threading.main_thread() and thread.name == "ib-2172-report"
        assert thread.daemon, "a process exit never waits on the publish"
        release.set()
        thread.join(timeout=5)
        assert done.is_set()

    def test_nothing_recorded_starts_no_thread(self) -> None:
        spawned: list[object] = []
        with d.desupport_watch(_Client(), spawn=spawned.append):
            pass
        assert spawned == []

    def test_a_spawn_that_fails_never_reaches_the_connect(self, caplog) -> None:
        def broken(_target) -> None:
            raise RuntimeError("can't start new thread")

        client = _Client()
        with caplog.at_level(logging.WARNING, logger=d.__name__):
            with d.desupport_watch(client, spawn=broken):
                client.errorEvent.emit(-1, 2172, _text())
        assert any("report not started: RuntimeError" in r.getMessage() for r in caplog.records)
        assert client.errorEvent.handlers == []

    def test_the_error_callback_never_raises(self) -> None:
        class Unequal:
            def __eq__(self, other: object) -> bool:
                raise ValueError("no comparison")

            __hash__ = object.__hash__

        client, sent = _Client(), Recorder()
        with d.desupport_watch(client, alert=sent, spawn=lambda _target: None):
            client.errorEvent.emit(-1, 2172, Unequal())
            client.errorEvent.emit(-1, 2172, Unequal())  # the membership test raises


def _reporting_into(sent: Recorder):
    real = d.report_ib_warning

    def report(code, message, *, alert=None, today=None):
        return real(code, message, today=TODAY, alert=alert)

    return report


class TestReplay:
    def test_a_due_warning_delivered_exits_0(self, capsys) -> None:
        sent = Recorder()
        assert d.main(["--replay", _text(), "--today", "2026-11-01"], alert=sent) == 0
        out = json.loads(capsys.readouterr().out)
        assert out == {
            "delivery": "delivered",
            "desupport_date": "2026-12-15",
            "due": True,
            "today": "2026-11-01",
        }

    def test_a_due_warning_that_failed_exits_1(self, capsys) -> None:
        assert d.main(["--replay", _text(), "--today", "2026-12-10"], alert=Recorder(9)) == 1
        assert json.loads(capsys.readouterr().out)["delivery"] == "failed"

    def test_a_due_warning_held_by_dedup_exits_0(self, capsys) -> None:
        held = Recorder(then=Delivery.HELD)
        assert d.main(["--replay", _text(), "--today", "2026-12-10"], alert=held) == 0
        assert json.loads(capsys.readouterr().out)["delivery"] == "held"

    def test_a_warning_without_a_date_is_not_due(self, capsys) -> None:
        assert d.main(["--replay", "no date here"], alert=Recorder()) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["desupport_date"] is None and out["due"] is False and out["delivery"] is None

    def test_the_module_runs_as_a_script(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(sys, "argv", ["ib_desupport", "--replay", _text(dt.date(2099, 1, 1))])
        monkeypatch.delitem(sys.modules, "crucible_trader.ib_desupport", raising=False)
        with pytest.raises(SystemExit) as exited:
            runpy.run_module("crucible_trader.ib_desupport", run_name="__main__")
        assert exited.value.code == 0
        assert json.loads(capsys.readouterr().out)["due"] is False
