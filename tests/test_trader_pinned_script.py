"""The box-side entry script for the daily session and the shadow books parses,
runs only its allowlisted entry points, and refuses before it touches anything.

The install-and-run half runs only on the executor box; what CI can grade is
that the script is valid bash and that its refusals fire before any download.
"""

from __future__ import annotations

import os
import pathlib
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "trader_pinned.sh"


def _run(*args: str, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    child = {"PATH": os.environ["PATH"], **(extra or {})}
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=child, check=False
    )


def test_the_script_is_valid_bash() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0


def test_only_the_allowlisted_entry_points_run() -> None:
    for args in ((), ("commands",), ("kill_switch",), ("daily_session; rm -rf /",)):
        result = _run(*args)
        assert result.returncode == 2 and "usage" in result.stderr


def test_the_session_refuses_without_its_gateway_by_name() -> None:
    result = _run("daily_session", extra={"CRUCIBLE_TRADER_STORE_URI": "file:///tmp/x"})
    assert result.returncode == 2 and "CRUCIBLE_TRADER_IB_HOST is unset" in result.stderr


def test_the_shadow_books_need_only_a_store() -> None:
    result = _run("shadow_books_daily")
    assert result.returncode == 2 and "CRUCIBLE_TRADER_STORE_URI is unset" in result.stderr


def test_the_session_warmup_needs_only_a_store_never_the_gateway() -> None:
    """alpha-engine-config-I15808: the 09:00 build connects to nothing, so it
    asks for no gateway address or client id."""
    result = _run("session_warmup")
    assert result.returncode == 2 and "CRUCIBLE_TRADER_STORE_URI is unset" in result.stderr
    text = SCRIPT.read_text(encoding="utf-8")
    assert "shadow_books_daily | session_warmup) required=(CRUCIBLE_TRADER_STORE_URI) ;;" in text


def test_nothing_in_the_script_turns_routing_on() -> None:
    """Routing is an operator decision (I11545 ruling 3): the script may
    mention the switch, never set it."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert "CRUCIBLE_TRADER_ORDER_ROUTING=" not in text.replace(
        "CRUCIBLE_TRADER_ORDER_ROUTING=ib_paper is set", ""
    )


# -- the work dir outlives the entry point (alpha-engine-config-I15808) -------------

_BEGIN = "# --- run-and-clean"
_END = "# --- end run-and-clean"

#: A stand-in entry point: on SIGTERM it takes a moment to shut down (as Python
#: does), then records whether the work dir -- its venv -- was still there.
_CHILD = """
import os, pathlib, signal, sys, time
work, seen = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
def stop(*_):
    time.sleep(0.5)
    seen.write_text(str(work.is_dir()))
    sys.exit(143)
signal.signal(signal.SIGTERM, stop)
(seen.parent / "ready").write_text("1")
time.sleep(30)
sys.exit(7)
"""


def _harness(tmp_path: pathlib.Path, child_exit: str | None = None) -> pathlib.Path:
    text = SCRIPT.read_text(encoding="utf-8")
    block = text[text.index(_BEGIN) : text.index(_END)]
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "child.py").write_text(_CHILD)
    command = (
        f'run_child python3 "{tmp_path}/child.py" "$work" "{tmp_path}/seen"'
        if child_exit is None
        else f"run_child python3 -c 'import sys; sys.exit({child_exit})'"
    )
    harness = tmp_path / "harness.sh"
    harness.write_text(f'set -euo pipefail\nwork="{work}"\n{block}\n{command}\n')
    return harness


def test_a_signalled_session_keeps_its_venv_until_the_entry_point_has_exited(tmp_path) -> None:
    import signal
    import time

    proc = subprocess.Popen(["bash", str(_harness(tmp_path))])
    deadline = time.monotonic() + 20
    while not (tmp_path / "ready").exists():
        assert time.monotonic() < deadline, "the stand-in entry point never started"
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)  # what a watchdog restart sends the unit

    assert proc.wait(timeout=20) == 143
    assert (tmp_path / "seen").read_text() == "True"  # the venv was there throughout
    assert not (tmp_path / "work").exists()  # and is removed once the entry point exited


def test_the_entry_points_own_status_is_the_scripts(tmp_path) -> None:
    proc = subprocess.run(["bash", str(_harness(tmp_path, "3"))], check=False)
    assert proc.returncode == 3
    assert not (tmp_path / "work").exists()


def test_the_entry_point_runs_as_a_waited_child() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "trap 'rm -rf \"$work\"' EXIT" not in text
    assert 'run_child "$work/venv/bin/python"' in text
