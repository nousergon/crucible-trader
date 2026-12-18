"""`crucible_trader.session_warmup`: the 09:00 check of the session's pinned venv.

alpha-engine-config-I15808. It imports what the 09:30 session imports and
connects to nothing; a failed step exits non-zero, naming the step.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest

from crucible_trader import session_warmup


class _Sdk:
    __version__ = "2.1.0"


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_warmup, "load_sdk", lambda: _Sdk)


def _refuse_network(*_: Any, **__: Any) -> Any:
    raise AssertionError("the warm-up opened a connection")


@pytest.mark.usefixtures("sdk")
def test_a_good_venv_says_ok_and_connects_to_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(socket, "create_connection", _refuse_network)
    monkeypatch.setattr(socket.socket, "connect", _refuse_network)
    monkeypatch.setenv("CRUCIBLE_CODE_SHA", "92cf2e8" + "0" * 33)
    assert session_warmup.main([]) == 0
    out = capsys.readouterr().out
    assert out == "session warm-up: ok; crucible release 92cf2e800000, ib_async 2.1.0\n"


def test_a_missing_broker_sdk_fails_naming_the_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing() -> Any:
        raise ModuleNotFoundError("No module named 'ib_async'")

    monkeypatch.setattr(session_warmup, "load_sdk", missing)
    assert session_warmup.main([]) == 1
    assert capsys.readouterr().err == (
        "session warm-up: FAILED at the broker SDK (the ib extra): "
        "ModuleNotFoundError: No module named 'ib_async'\n"
    )


@pytest.mark.usefixtures("sdk")
def test_a_session_module_that_does_not_import_fails_naming_the_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(session_warmup, "SESSION_MODULE", "crucible_trader.no_such_module")
    assert session_warmup.main([]) == 1
    assert "FAILED at the session's modules: ModuleNotFoundError" in capsys.readouterr().err


@pytest.mark.usefixtures("sdk")
def test_a_wheel_without_the_manifest_schema_fails_naming_the_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The 2026-12-09 failure page named `run_manifest.v2.json missing`."""

    def missing() -> Any:
        raise FileNotFoundError("run_manifest.v2.json")

    monkeypatch.setattr(session_warmup, "load_schema", missing)
    assert session_warmup.main([]) == 1
    assert "FAILED at the run-manifest schema the harness ships" in capsys.readouterr().err


@pytest.mark.usefixtures("sdk")
def test_an_unknown_release_and_sdk_version_still_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CRUCIBLE_CODE_SHA", raising=False)
    monkeypatch.setattr(session_warmup, "load_sdk", lambda: object())
    assert session_warmup.main([]) == 0
    assert "crucible release unknown, ib_async unknown" in capsys.readouterr().out


def test_it_takes_no_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    assert session_warmup.main(["--run-mode", "live"]) == 2
    assert "takes no arguments" in capsys.readouterr().err


def test_argv_defaults_to_the_command_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["session_warmup", "x"])
    assert session_warmup.main() == 2
    assert "got ['x']" in capsys.readouterr().err
