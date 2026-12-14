"""`crucible_trader.session_progress`: the session's start-up progress record.

alpha-engine-config-I15808: on 2026-12-09 the session stalled for 15 minutes and
which step stalled could only be read from the box journal."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from crucible.keys import is_manifest_key
from crucible.store import LocalStore

from crucible_trader.session_progress import (
    PROGRESS_SCHEMA_VERSION,
    STEPS,
    SessionProgress,
    journal_key,
    no_progress,
    progress_key,
)

DAY = "2026-12-08"
T0 = dt.datetime(2026, 12, 9, 14, 30, tzinfo=dt.UTC)


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> dt.datetime:
        self.now += dt.timedelta(seconds=30)
        return self.now


def _read(store: LocalStore) -> dict:
    return json.loads(store.get_bytes(progress_key(DAY)))


def test_the_keys_sit_beside_the_manifest_and_are_never_read_as_one() -> None:
    assert progress_key(DAY) == f"runs/trader.session/{DAY}/progress.json"
    at = dt.datetime(2026, 12, 9, 9, 40, 5, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
    assert journal_key(DAY, at) == f"runs/trader.session/{DAY}/journal/20261209T144005Z.txt"
    assert not is_manifest_key(progress_key(DAY))
    assert not is_manifest_key(journal_key(DAY, at))
    with pytest.raises(ValueError):
        progress_key("12/08")
    with pytest.raises(ValueError):
        journal_key("today", at)


def test_each_step_is_written_with_its_time(tmp_path) -> None:
    store = LocalStore(tmp_path)
    progress = SessionProgress(store, DAY, clock=_Clock(), pid=41)
    assert progress.key == progress_key(DAY)
    progress("started")
    progress("gateway_connected")

    doc = _read(store)
    assert doc["schema_version"] == PROGRESS_SCHEMA_VERSION and doc["trading_day"] == DAY
    assert "earlier_unreadable" not in doc
    assert doc["attempts"] == [
        {
            "pid": 41,
            "started_at_utc": "2026-12-09T14:30:30Z",
            "steps": [
                {"step": "started", "at_utc": "2026-12-09T14:31:00Z"},
                {"step": "gateway_connected", "at_utc": "2026-12-09T14:31:30Z"},
            ],
        }
    ]


def test_a_restarted_session_keeps_the_earlier_attempt(tmp_path) -> None:
    store = LocalStore(tmp_path)
    SessionProgress(store, DAY, clock=_Clock(), pid=1)("started")
    second = SessionProgress(store, DAY, clock=_Clock(), pid=2)
    second("started")
    assert [a["pid"] for a in _read(store)["attempts"]] == [1, 2]


def test_an_unknown_step_is_a_programming_error(tmp_path) -> None:
    progress = SessionProgress(LocalStore(tmp_path), DAY, clock=_Clock())
    with pytest.raises(ValueError, match="unknown session progress step"):
        progress("lunch")
    assert STEPS[0] == "started" and STEPS[-1] == "book_saved"


def test_no_progress_does_nothing() -> None:
    assert no_progress("started") is None


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (b"{not json", "not JSON"),
        (b"[]", "not a JSON object"),
        (b'{"attempts": 3}', "no attempts list"),
    ],
)
def test_a_malformed_earlier_record_is_named_not_kept(tmp_path, body, why) -> None:
    store = LocalStore(tmp_path)
    store.put_bytes(progress_key(DAY), body)
    SessionProgress(store, DAY, clock=_Clock())("started")
    doc = _read(store)
    assert doc["earlier_unreadable"].startswith(why) and len(doc["attempts"]) == 1


class _Store:
    """A store whose reads or writes fail the way S3 does for the trader's role."""

    def __init__(self, *, read: Exception | None = None, write: Exception | None = None) -> None:
        self.read, self.write = read, write
        self.puts: list[tuple[str, bytes]] = []

    def get_bytes(self, key: str) -> bytes:
        raise self.read or KeyError(key)

    def put_bytes(self, key: str, payload: bytes) -> str:
        if self.write is not None:
            raise self.write
        self.puts.append((key, payload))
        return ""


def test_an_unreadable_earlier_record_starts_fresh_and_says_so() -> None:
    store = _Store(read=PermissionError("AccessDenied"))
    SessionProgress(store, DAY, clock=_Clock())("started")
    ((key, payload),) = store.puts
    assert key == progress_key(DAY)
    assert json.loads(payload)["earlier_unreadable"] == "PermissionError: AccessDenied"


def test_a_refused_write_never_stops_the_session(capsys) -> None:
    store = _Store(write=PermissionError("AccessDenied"))
    progress = SessionProgress(store, DAY, clock=_Clock())
    progress("started")  # does not raise
    assert "progress started not recorded" in capsys.readouterr().err
    assert progress.document()["attempts"][0]["steps"][0]["step"] == "started"
