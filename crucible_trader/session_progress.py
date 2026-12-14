"""The session's start-up progress record (alpha-engine-config-I15808).

On 2026-12-09 the 09:30 ET session started on time and wrote nothing for 15
minutes; the watchdog restarted it at 09:45 and the book landed at 09:54. Which
start-up step stalled could not be told: the only record was the box journal,
which no agent can read. So the session now files one small document per
trading day, rewritten at every start-up step, at
``runs/trader.session/{day}/progress.json`` (:func:`progress_key`):

* beside the run manifest of the same day (`crucible.keys.manifest_key`), under
  the prefix the trader's role already writes; a ``runs/{job}/`` listing reads
  manifests through `crucible.keys.is_manifest_key`, which this key fails;
* one ``attempt`` per process (a watchdog restart is a second attempt), each
  with its own ``started_at_utc`` and its steps in order, each step with the
  UTC time it was reached. A stalled attempt therefore names the last step it
  reached and when.

The steps (:data:`STEPS`) are the session's start-up path: the process is up
(the pinned venv is built), the gateway is connected, the account is read, the
day's inputs are read, the book is constructed, the hard-risk record is
written, and the order book is saved. After ``book_saved`` the session's
entry/exit watch is its heartbeat, and the watchdog judges it by that.

The session watchdog (`crucible_trader.box.session_watchdog`) reads it to
restart a session that has written no order book and made no progress, and
saves the session's journal tail beside it (:func:`journal_key`) before it
restarts one.

**A progress write never fails the session.** The record is diagnosis; the
session's deliverable is the book and its orders. See :meth:`SessionProgress.__call__`.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys
from collections.abc import Callable

from crucible.store import Store

__all__ = [
    "BOOK_SAVED",
    "PROGRESS_SCHEMA_VERSION",
    "STEPS",
    "Progress",
    "SessionProgress",
    "journal_key",
    "no_progress",
    "progress_key",
]

log = logging.getLogger(__name__)

PROGRESS_SCHEMA_VERSION = "trader_session_progress.v1"

#: The session job's run area (`crucible.keys.manifest_prefix("trader.session", day)`).
SESSION_RUNS_PREFIX = "runs/trader.session/"

STARTED = "started"
GATEWAY_CONNECTED = "gateway_connected"
ACCOUNT_READ = "account_read"
INPUTS_READ = "inputs_read"
BOOK_CONSTRUCTED = "book_constructed"
HARD_RISK_WRITTEN = "hard_risk_written"
BOOK_SAVED = "book_saved"

#: Every start-up step, in the order a session reaches them. ``hard_risk_written``
#: is reached only by a session with a broker (a live router).
STEPS = (
    STARTED,
    GATEWAY_CONNECTED,
    ACCOUNT_READ,
    INPUTS_READ,
    BOOK_CONSTRUCTED,
    HARD_RISK_WRITTEN,
    BOOK_SAVED,
)

#: Marks one step. The session's code calls it; the default does nothing.
Progress = Callable[[str], None]


def no_progress(step: str) -> None:
    """The :data:`Progress` of a caller that keeps no record (tests, staging)."""
    del step


def progress_key(trading_day: str) -> str:
    """``runs/trader.session/{day}/progress.json``; ``day`` is the run's trading day."""
    dt.date.fromisoformat(trading_day)  # raises on anything but an ISO day
    return f"{SESSION_RUNS_PREFIX}{trading_day}/progress.json"


def journal_key(trading_day: str, at: dt.datetime) -> str:
    """``runs/trader.session/{day}/journal/{UTC stamp}.txt``: a journal tail saved at ``at``."""
    dt.date.fromisoformat(trading_day)
    stamp = at.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{SESSION_RUNS_PREFIX}{trading_day}/journal/{stamp}.txt"


def _utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SessionProgress:
    """This process's attempt at the day's session, written to :func:`progress_key`.

    Earlier attempts the same day (a restarted session) are read once and kept,
    so the record shows every attempt. An absent record is the first attempt.
    """

    def __init__(
        self,
        store: Store,
        trading_day: str,
        *,
        clock: Callable[[], dt.datetime],
        pid: int | None = None,
    ) -> None:
        self._store = store
        self._day = trading_day
        self._key = progress_key(trading_day)
        self._clock = clock
        self._earlier, self._earlier_unreadable = self._read_earlier()
        self._attempt: dict[str, object] = {
            "pid": os.getpid() if pid is None else pid,
            "started_at_utc": _utc(clock()),
            "steps": [],
        }
        self._steps: list[dict[str, str]] = []
        self._attempt["steps"] = self._steps

    @property
    def key(self) -> str:
        return self._key

    def _read_earlier(self) -> tuple[list[object], str | None]:
        try:
            raw = self._store.get_bytes(self._key)
        except KeyError:
            return [], None
        except Exception as exc:  # noqa: BLE001 - see below
            # Failure mode swallowed: the earlier attempts' record could not be
            # read (the trader's role reads an absent key as AccessDenied, as it
            # has no ListBucket). Why the deliverable survives: only the
            # history of earlier attempts is lost; this attempt is recorded in
            # full. Recording surface: `earlier_unreadable` in the document.
            return [], f"{type(exc).__name__}: {exc}"[:200]
        try:
            loaded: object = json.loads(raw)
        except ValueError as exc:
            return [], f"not JSON: {exc}"[:200]
        if not isinstance(loaded, dict):
            return [], "not a JSON object"
        attempts = loaded.get("attempts")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(attempts, list):
            return [], "no attempts list"
        return list(attempts), None  # pyright: ignore[reportUnknownArgumentType]

    def document(self) -> dict[str, object]:
        """The ``trader_session_progress.v1`` document as it now stands."""
        document: dict[str, object] = {
            "schema_version": PROGRESS_SCHEMA_VERSION,
            "trading_day": self._day,
            "attempts": [*self._earlier, self._attempt],
        }
        if self._earlier_unreadable is not None:
            document["earlier_unreadable"] = self._earlier_unreadable
        return document

    def __call__(self, step: str) -> None:
        """Record ``step`` as reached now and rewrite the document. Never raises."""
        if step not in STEPS:
            raise ValueError(f"unknown session progress step {step!r}; one of {STEPS}")
        self._steps.append({"step": step, "at_utc": _utc(self._clock())})
        payload = json.dumps(self.document(), indent=2, sort_keys=True).encode("utf-8")
        try:
            self._store.put_bytes(self._key, payload)
        except Exception as exc:  # noqa: BLE001 - a diagnostic write must never stop the session
            # Failure mode swallowed: the progress record could not be written.
            # Why the deliverable survives: the record only diagnoses a stall;
            # the book and its orders do not depend on it, and the watchdog
            # still judges the session by its order book and its watch.
            # Recording surface: this line in the session's journal (which the
            # watchdog saves before any restart), and a record that stops at
            # the last step that did land.
            log.warning("session progress %s not recorded at %s: %s", step, self._key, exc)
            print(
                f"daily_session: progress {step} not recorded at {self._key} "
                f"({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
