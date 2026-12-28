"""IB warning 2172: thresholds, dedup key, retry after a failed alert, a report that
never blocks the connect (alpha-engine-config-I16368)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import runpy
import subprocess
import sys
import time

import pytest

import crucible_trader.ib_desupport as d
from crucible_trader.alert_delivery import Delivery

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


class Launches:
    """A ``launch`` that records the texts it was handed."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, text: str) -> None:
        self.texts.append(text)


class TestWatch:
    def test_records_in_the_callback_and_launches_after_the_block(self) -> None:
        client, launched = _Client(), Launches()
        with d.desupport_watch(client, launch=launched):
            client.errorEvent.emit(-1, 2172, _text())
            client.errorEvent.emit(-1, 2172, _text())  # the same warning twice: one report
            client.errorEvent.emit(-1, 2104, "Market data farm connection is OK")
            assert launched.texts == [], "nothing is launched inside the SDK callback"
        assert launched.texts == [_text()]
        assert client.errorEvent.handlers == []

    def test_launches_even_when_the_block_raises(self) -> None:
        client, launched = _Client(), Launches()
        with pytest.raises(ConnectionError), d.desupport_watch(client, launch=launched):
            client.errorEvent.emit(-1, 2172, _text())
            raise ConnectionError("dropped")
        assert launched.texts == [_text()]

    def test_a_client_without_an_error_event_is_a_no_op(self) -> None:
        with d.desupport_watch(object()):
            pass

    def test_nothing_recorded_launches_nothing(self) -> None:
        launched = Launches()
        with d.desupport_watch(_Client(), launch=launched):
            pass
        assert launched.texts == []

    def test_the_default_launch_is_the_detached_replay(self, monkeypatch) -> None:
        launched, client = Launches(), _Client()
        monkeypatch.setattr(d, "_launch_replay", launched)
        with d.desupport_watch(client):
            client.errorEvent.emit(-1, "2172", _text())
        assert launched.texts == [_text()]

    def test_a_launch_that_fails_never_reaches_the_connect(self, caplog) -> None:
        def broken(_text: str) -> None:
            raise OSError("fork failed")

        client = _Client()
        with caplog.at_level(logging.WARNING, logger=d.__name__):
            with d.desupport_watch(client, launch=broken):
                client.errorEvent.emit(-1, 2172, _text())
        assert any("report not launched: OSError" in r.getMessage() for r in caplog.records)
        assert client.errorEvent.handlers == []

    def test_the_error_callback_never_raises(self) -> None:
        class Unequal:
            def __eq__(self, other: object) -> bool:
                raise ValueError("no comparison")

            __hash__ = object.__hash__

        client = _Client()
        with d.desupport_watch(client, launch=Launches()):
            client.errorEvent.emit(-1, 2172, Unequal())
            client.errorEvent.emit(-1, 2172, Unequal())  # the membership test raises


class TestLaunchReplay:
    @pytest.fixture(autouse=True)
    def _state_home(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    def test_the_child_is_the_replay_detached_with_no_shared_descriptors(
        self, monkeypatch, caplog, tmp_path
    ) -> None:
        calls: list[tuple[list[str], dict[str, object]]] = []

        class FakePopen:
            pid = 4242

            def __init__(self, args: list[str], **kwargs: object) -> None:
                calls.append((args, kwargs))

        monkeypatch.setattr(d.subprocess, "Popen", FakePopen)
        text = "-leading dash: " + _text()
        with caplog.at_level(logging.INFO, logger=d.__name__):
            d._launch_replay(text)  # pyright: ignore[reportPrivateUsage]
        ((args, kwargs),) = calls
        # `--replay=<text>`: a text that starts with a dash is still the value.
        assert args == [sys.executable, "-m", "crucible_trader.ib_desupport", f"--replay={text}"]
        log = kwargs.pop("stdout")
        assert kwargs.pop("stderr") is log, "outcome and log lines share the replay log"
        assert getattr(log, "name", None) == str(
            tmp_path / "crucible-v2" / "ib-desupport" / "replay.log"
        )
        assert getattr(log, "mode", None) == "ab" and getattr(log, "closed", False)
        assert kwargs == {
            "stdin": subprocess.DEVNULL,
            "close_fds": True,
            "start_new_session": True,
        }
        (record,) = caplog.records
        assert record.levelno == logging.INFO and "launched (pid 4242)" in record.getMessage()

    def test_the_replay_log_defaults_under_the_home_state_tree(self, monkeypatch) -> None:
        monkeypatch.delenv("XDG_STATE_HOME")
        expected = d.Path.home() / ".local/state/crucible-v2/ib-desupport/replay.log"
        assert d.replay_log_path() == expected

    def test_a_replay_log_that_cannot_be_opened_falls_back_to_devnull(
        self, monkeypatch, caplog, tmp_path
    ) -> None:
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        monkeypatch.setenv("XDG_STATE_HOME", str(blocker))
        calls: list[dict[str, object]] = []

        class FakePopen:
            pid = 7

            def __init__(self, _args: list[str], **kwargs: object) -> None:
                calls.append(kwargs)

        monkeypatch.setattr(d.subprocess, "Popen", FakePopen)
        with caplog.at_level(logging.INFO, logger=d.__name__):
            d._launch_replay(_text())  # pyright: ignore[reportPrivateUsage]
        ((kwargs),) = calls
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        warning, launched = caplog.records
        assert (
            warning.levelno == logging.WARNING and "replay log not opened" in warning.getMessage()
        )
        assert "launched (pid 7)" in launched.getMessage()

    def test_a_popen_failure_still_closes_the_replay_log(self, monkeypatch) -> None:
        opened: list[object] = []
        real_open = d._open_replay_log  # pyright: ignore[reportPrivateUsage]

        def tracking_open():
            log = real_open()
            opened.append(log)
            return log

        def broken(*_args: object, **_kwargs: object) -> None:
            raise OSError("fork failed")

        monkeypatch.setattr(d, "_open_replay_log", tracking_open)
        monkeypatch.setattr(d.subprocess, "Popen", broken)
        with pytest.raises(OSError, match="fork failed"):
            d._launch_replay(_text())  # pyright: ignore[reportPrivateUsage]
        (log,) = opened
        assert getattr(log, "closed", False)

    def test_a_replay_log_past_its_limit_is_rotated_to_one_generation(
        self, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(d, "REPLAY_LOG_MAX_BYTES", 10)
        path = d.replay_log_path()
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 11)
        (path.parent / "replay.log.1").write_bytes(b"older")
        log = d._open_replay_log()  # pyright: ignore[reportPrivateUsage]
        assert log is not None
        log.close()
        assert (path.parent / "replay.log.1").read_bytes() == b"x" * 11
        assert path.read_bytes() == b""

    def test_the_childs_outcome_lands_in_the_replay_log(self) -> None:
        """The real launch and the real child: its JSON outcome and its log lines
        are on record, not discarded."""
        d._launch_replay(_text(dt.date(2099, 1, 1)))  # pyright: ignore[reportPrivateUsage]
        path = d.replay_log_path()
        deadline = time.monotonic() + 60
        outcome: dict[str, object] | None = None
        while outcome is None and time.monotonic() < deadline:
            for line in path.read_text().splitlines() if path.exists() else []:
                if line.startswith("{"):
                    outcome = json.loads(line)
            time.sleep(0.1)
        assert outcome is not None, path.read_text() if path.exists() else "no replay log"
        assert (outcome["due"], outcome["delivery"], outcome["desupport_date"]) == (
            False,
            None,
            "2099-01-01",
        )
        assert "INFO crucible_trader.ib_desupport:" in path.read_text(), "log lines are kept"

    def test_the_connect_returns_while_the_child_is_still_running(self, monkeypatch) -> None:
        """A degraded AWS must never stall a connect (the kill switch, the open's
        order session) behind this informational alert: the real launch, with a
        child that blocks, returns at once."""
        real_popen = subprocess.Popen
        children: list[subprocess.Popen[bytes]] = []

        def blocking_child(_args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            child = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)  # type: ignore[call-overload]
            children.append(child)
            return child

        monkeypatch.setattr(d.subprocess, "Popen", blocking_child)
        client = _Client()
        started = time.monotonic()
        try:
            with d.desupport_watch(client):
                client.errorEvent.emit(-1, 2172, _text())
            assert time.monotonic() - started < 10
            (child,) = children
            assert child.poll() is None, "the block returned while the child still runs"
            assert os.getsid(child.pid) == child.pid, "the child leads its own session"
        finally:
            for child in children:
                child.kill()
                child.wait(timeout=10)

    def test_the_replay_child_applies_the_thresholds(self) -> None:
        """The command the launch runs, run for real: far out, nothing is due and
        nothing is published."""
        done = subprocess.run(  # noqa: S603 -- our own interpreter and module
            [
                sys.executable,
                "-m",
                "crucible_trader.ib_desupport",
                f"--replay={_text(dt.date(2099, 1, 1))}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        out = json.loads(done.stdout)
        assert (out["due"], out["delivery"]) == (False, None)


class TestReplay:
    def test_a_due_warning_delivered_exits_0(self, capsys) -> None:
        sent = Recorder()
        assert d.main(["--replay", _text(), "--today", "2026-11-01"], alert=sent) == 0
        out = json.loads(capsys.readouterr().out)
        assert dt.datetime.fromisoformat(out.pop("at")).tzinfo is not None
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
