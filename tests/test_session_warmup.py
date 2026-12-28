"""`crucible_trader.session_warmup`: the 09:00 check of the session's pinned venv.

alpha-engine-config-I15808. It imports what the 09:30 session imports and
connects to nothing; a failed step exits non-zero, naming the step.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from crucible_trader import session_warmup


class _Sdk:
    __version__ = "2.1.0"


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_warmup, "load_sdk", lambda: _Sdk)


# Substitute the pin/download and package installation boundary. The launcher
# still constructs the child command and the child imports the real modules.
_UV = """#!/bin/bash
set -euo pipefail
case "$1" in
  run)
    if [[ "${@: -2:1}" == "-" ]]; then
      touch "${@: -1}/crucible.whl"
      echo "crucible.whl 92cf2e8000000000000000000000000000000000"
    else
      cat "${@: -1}"
    fi
    ;;
  export) echo "ib-async==2.1.0" ;;
  venv)
    mkdir -p "${@: -1}/bin"
    cat > "${@: -1}/bin/python" <<'SH'
#!/bin/bash
exec "$TEST_PYTHON" "$@"
SH
    chmod +x "${@: -1}/bin/python"
    ;;
  pip) [[ "$2" == "install" ]] ;;
  *) exit 99 ;;
esac
"""

_CHILD_SETUP = """
import os
import socket
from crucible_trader import session_warmup

def refuse_connection(*args, **kwargs):
    raise AssertionError("the warm-up opened a connection")

socket.create_connection = refuse_connection
socket.socket.connect = refuse_connection
socket.socket.connect_ex = refuse_connection

def load_sdk():
    if os.environ["TEST_WARMUP_FAILURE"] == "sdk":
        raise ModuleNotFoundError("No module named 'ib_async'")
    return type("SDK", (), {"__version__": "2.1.0"})

def missing_schema():
    raise FileNotFoundError("run_manifest.v2.json")

session_warmup.load_sdk = load_sdk
if os.environ["TEST_WARMUP_FAILURE"] == "schema":
    session_warmup.load_schema = missing_schema
"""


@pytest.fixture
def launch_warmup(tmp_path: Path) -> Callable[[str], subprocess.CompletedProcess[str]]:
    repo = Path(__file__).resolve().parents[1]
    uv = tmp_path / "uv"
    uv.write_text(_UV)
    uv.chmod(0o755)
    (tmp_path / "sitecustomize.py").write_text(_CHILD_SETUP)

    def launch(failure: str) -> subprocess.CompletedProcess[str]:
        child = {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": os.pathsep.join((str(tmp_path), str(repo))),
            "TEST_PYTHON": sys.executable,
            "TEST_WARMUP_FAILURE": failure,
            "CRUCIBLE_TRADER_STORE_URI": tmp_path.as_uri(),
        }
        return subprocess.run(
            ["bash", str(repo / "scripts" / "trader_pinned.sh"), "session_warmup"],
            env=child,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    return launch


def test_the_pinned_warmup_runs_without_a_gateway(
    launch_warmup: Callable[[str], subprocess.CompletedProcess[str]],
) -> None:
    result = launch_warmup("")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "session warm-up: ok; crucible release 92cf2e800000, ib_async 2.1.0\n"


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("sdk", "the broker SDK (the ib extra): ModuleNotFoundError: No module named 'ib_async'"),
        (
            "schema",
            "the run-manifest schema the harness ships: FileNotFoundError: run_manifest.v2.json",
        ),
    ],
)
def test_the_pinned_warmup_propagates_an_actionable_failure(
    launch_warmup: Callable[[str], subprocess.CompletedProcess[str]], failure: str, message: str
) -> None:
    result = launch_warmup(failure)
    assert result.returncode == 1, result.stderr
    assert f"session warm-up: FAILED at {message}" in result.stderr


@pytest.mark.usefixtures("sdk")
def test_a_session_module_that_does_not_import_fails_naming_the_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        session_warmup,
        "DAILY_MODULES",
        ("crucible_trader.daily_session", "crucible_trader.no_such_module"),
    )
    assert session_warmup.main([]) == 1
    err = capsys.readouterr().err
    assert "FAILED at the daily module crucible_trader.no_such_module: ModuleNotFoundError" in err


def test_the_warmup_imports_the_reconcile_entry_point() -> None:
    # trader_reconcile.sh runs crucible_trader.commands on the same pinned
    # release; a checkout it cannot import must fail the 09:00 warm-up.
    assert "crucible_trader.commands" in session_warmup.DAILY_MODULES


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
