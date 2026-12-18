"""Restart a dead or stalled v2 trading session, the same day (alpha-engine-config-I12024).

Run by ``alpha-engine-v2-session-watchdog.timer`` every five minutes from 09:00
to 15:55 New York time on weekdays, and once more at 16:05. It acts only
between :data:`WINDOW_OPEN` (09:45) and ten minutes before the session's close
(:data:`WINDOW_CLOSE_BEFORE`), on an NYSE trading day, plus the 16:05 pass;
a running session with no order book is judged from :data:`EARLY_OPEN` (09:31),
and a book still absent at :data:`BOOK_DUE_BY` (09:35) is paged.

**Why this exists.** Brian 2026-11-11: the open notice said "Auto-fix: none;
nothing on the box retries or restarts the trader". His standing rule is no
holds: when a session has a problem, fix it and keep trading the same day; he
cannot receive alerts overnight, so the box must heal itself.

**What it restarts.** ``alpha-engine-trader-session.service`` when, and only
when, today's session has not finished (its entry/exit watch is not
``complete`` and its run record is not ``ok``) and either:

* the unit ended in FAILURE (``Result`` other than ``success``) with no stop
  request in its journal, or it never started today; or
* the unit is still running but its watch has not been written for
  :data:`STALE_AFTER` (the open/close notices use the same 15 minutes): it is
  stuck, so it is restarted; or
* the unit is still running, today's order book has not been written, and its
  start-up progress record (crucible-trader ``session_progress``) has not moved
  for :data:`EARLY_STALL_AFTER`: judged from :data:`EARLY_OPEN` (09:31), not
  from 09:45 (below).

**A missing book is judged from 09:31** (alpha-engine-config-I15808). On
2026-12-09 the 09:30 session wrote nothing for 15 minutes; the stale-watch rule
above could only call it stuck at 09:45, and the book landed at 09:54. A
session writes the day's book a few minutes after its start (2.6 minutes on
2026-12-08), recording each start-up step in
``runs/trader.session/{day}/progress.json`` on the way. So from 09:31 to the
last restart, a running session that has no order book for the day, has not
reached the book step, and whose last progress (or its start, when it recorded
none) is :data:`EARLY_STALL_AFTER` old, is restarted at once. It is one more
reason to restart, never a way past a guard: the kill switch, an operator stop,
the chain, the neighbours and :data:`MAX_RESTARTS` hold it exactly as they hold
the others. A document at the book key that is not today's book (below) is
no book: the session has not written today's, and the progress guards (no
``book_saved`` step, no watch since the start, no progress for
:data:`EARLY_STALL_AFTER`) and :data:`MAX_RESTARTS` keep a session that did
write it from being restarted again. A book whose read failed (other than
absent), or a progress record that cannot be read, is unknown and does not
trigger it; the stale-watch rule still applies. The timer fires every five
minutes, so a 09:30 start that stalls is restarted at the 09:40 tick.

**A book still absent at 09:35 pages** (alpha-engine-config-I15808, Brian's
ruling of 2026-12-17: the book keeps being built at the open, and a missing one
pages at 09:35). The first tick at or after :data:`BOOK_DUE_BY` (the time the
open notice calls a later book LATE) that finds no order book for the day, or
one it cannot use, sends one push notice (:data:`BOOK_ABSENT`) per day. It
says where the session is and what the watchdog does next. A document counts
as the book only when the producer's own check (crucible-trader
``order_book.order_book_session_date``) reads it as the decision day's
``order_book.v1`` book and its ``session_date`` is the session being watched:
``{}``, a malformed document or a book built for another session is not
today's book, so it reads as absent and the page names what the key holds
(market_alert ``book_problem``, the open notice's own check). A held session
keeps its own page. A session whose ok run record says its book was NOT
written (its ``trader_order_book_written`` metric is not ``OK``, or missing)
is paged by crucible ``alerts.evaluate_order_book`` (``trader.order_book``),
so it is not paged twice; an ok record that says the book was written while
none usable is at the key is paged here. A completed watch never stands in
for the book. The deadline notice is retried
until delivered, independently of any restart or restart notice. Once a page
has gone out, a read of today's book that passes that check triggers one
recovery notice. The 09:40 open checklist reminds readers of an outstanding
book deadline.

**The journal is kept before a restart.** Before it restarts or starts the
session, the watchdog copies the last :data:`JOURNAL_LINES` lines of the
session unit's journal to ``runs/trader.session/{day}/journal/{UTC stamp}.txt``
beside the progress record, so a killed session's last words can be read from
the store. A copy that fails never stops the restart; its notice says so.

**A HELD day is retried.** A session whose harness inputs were not yet
published (crucible-trader ``daily_session``: a ``ContractUnavailable`` hold)
exits cleanly and writes an ``ok`` run record whose ``trader_session_served``
metric reads ``held: ...``. Nothing is routed. That is not a finished day: on
2026-11-17 the inputs landed 40 minutes after the 09:30 start and the day
traded only because a human restarted it. So a held day, ended cleanly with no
stop request in its journal, is started again every :data:`HELD_RETRY_EVERY`
after its last exit, at most :data:`MAX_HELD_RETRIES` times a day. A retry
whose inputs are still missing holds again and routes nothing. Held retries
have their own cap, never spend a restart, and pass the same kill-switch,
chain and neighbour gates.

**A HELD day pages within one tick** (alpha-engine-config-I14646, the
2026-11 incident review: a held session read as healthy, nous-ergon-ops-I2671).
From the 09:30 start to the close, the first tick that sees a held run record
for a session that is not running sends one push notice (:data:`HELD`), even
before the restart window opens at 09:45 and while the retry spacing still
runs. The timer fires every five minutes, so a held day is announced within
about five minutes of the hold, and always inside fifteen. It says why the
session held, that nothing is routed while it is held, and whether and when
the watchdog retries it. It is sent once a day, never in place of a retry: a
tick whose retry is already due retries, and that retry's notice is the
announcement. Later held retries stay quiet. A retry that serves is announced
once as running again (its run record is ``ok`` from its start, so this is
said as soon as the record serves, not after the watch is judged).

**Why a rerun of the same day is safe** (crucible-trader ``order_router`` and
``order_intent``). Every order is keyed one per name per trading day, and an
immutable intent is created (create-if-absent) BEFORE it is submitted. A rerun
adopts every order the broker already knows by that key and never resends it;
a name whose intent exists but the broker does not know is UNKNOWN, refused,
and left to reconciliation. So a rerun only sends names never attempted. The
book is rebuilt against what the account actually holds, so what already
filled is not bought or sold twice.

**What it never does.**

* **Restart a session a human stopped.** ``systemctl stop`` on the session
  ends it ``inactive`` with ``Result=success`` (SIGTERM is a clean exit), and
  puts a ``Stopping ...`` job line in the unit's journal. Either one reads as
  an operator stop: reported once, never restarted. A journal it cannot read
  is treated the same way (fail closed toward the operator).
* **Restart under the kill switch.** ``trader/kill_switch.json`` engaged
  (flatten or freeze, or a hold for this day: crucible-trader
  ``assert_trading_permitted``) means no restart. An unreadable switch is read
  as engaged; an absent one reads as AccessDenied for the trader role (it has
  no ListBucket there), which is read as absent, as the notices do. The
  restarted trader itself re-reads the switch before every order.
* **Break the money-path chain.** A session that wrote its run record joined
  the money-path chain at an index N. A rerun rewrites that same record and is
  honoured at N only while no later run has claimed N+1 (crucible
  ``manifest._claim_index``); otherwise the rewrite would move it past its
  successor and break the chain the trader verifies before every session. So
  when the record carries a chain link and ``runs/_money_path/claims/`` lists
  N+1 (or cannot be listed), it does not restart.
* **Run beside another money-path job.** Not while the trader reconcile or the
  pin smoke (they share the trader's IB client id) is running or starting.
* **Restart more than :data:`MAX_RESTARTS` times a day.** Then it sends one
  message that no restarts are left, with the exact command to start it.

**The 16:05 pass.** The session's own hard stop is 16:05 ET from a 09:30
start (``TimeoutStartSec``). A session this watchdog restarted later carries a
later stop, and it shares the trader's IB client id with the 16:10 pin smoke.
So at 16:05 a session it restarted today that is still running is stopped.

Each restart sends one Telegram (Impact / Auto-fix / You). After a notice
that the session is down and staying down (out of restarts, an operator stop,
the kill switch, the chain, a held day), the first tick that sees it running again with a
fresh watch says so once, so the channel's last word is never a stale "down". The process exits
non-zero only when a message was not delivered, which pages through
``alpha-engine-trader-failed@``. It runs as ``ec2-user`` and starts or stops
the session through ``sudo -n systemctl --no-block``.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from zoneinfo import ZoneInfo

from krepis.telegram import brief_alert
from krepis.trading_calendar import is_trading_day, previous_trading_day, session_close_et

from crucible_trader.box.market_alert import (
    BOOK_DUE_BY,
    CONSOLE_URL,
    ENTRY_WATCH_PREFIX,
    MARKET_OPEN,
    SESSION_UNIT,
    Unit,
    book_problem,
)
from crucible_trader.box.notify import SESSION_WATCHDOG_SOURCE, send_trading_notice
from crucible_trader.box.trade_alert import (
    ORDER_BOOK_PREFIX,
    RUNS_PREFIX,
    SESSION_WATCHDOG_AUTO_FIX,
    TRADER_ENV,
    Doc,
    Store,
    open_store,
    read_env_file,
)
from crucible_trader.order_book import ORDER_BOOK_METRIC
from crucible_trader.session_progress import BOOK_SAVED, journal_key, progress_key

logger = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")

#: The first minute a dead session is restarted: 15 minutes after the 09:30
#: start, five after the 09:40 open notice.
WINDOW_OPEN = dt.time(9, 45)
#: The first minute a HELD session is announced: the session's own 09:30 start
#: (alpha-engine-config-I14646). Nothing is restarted before :data:`WINDOW_OPEN`.
PAGE_OPEN = MARKET_OPEN
#: The last restart is this long before the session's close (15:50 on a full
#: day): later, a rerun could not get anything out before the 15:55 expiry.
WINDOW_CLOSE_BEFORE = dt.timedelta(minutes=10)
#: The 16:05 pass: stop a session this watchdog restarted, at the hard stop a
#: 09:30 start has, before the 16:10 pin smoke needs the client id.
HARD_STOP_AT = dt.time(16, 5)
HARD_STOP_UNTIL = dt.time(16, 9)
#: The watch rewrites its document at least every 600 s (crucible-trader
#: ``entry_timing.HEARTBEAT_S``); the open/close notices call it stopped after
#: 15 minutes (``v2_market_alert.WATCH_STALE_AFTER``). A session younger than
#: this is not judged stale: it has not had the time to write.
STALE_AFTER = dt.timedelta(minutes=15)
#: The first minute a running session with no order book is judged
#: (alpha-engine-config-I15808): one minute after the 09:30 start.
EARLY_OPEN = dt.time(9, 31)
#: A running session with no order book whose start-up progress has not moved
#: for this long is stalled. Measured normal: the 2026-12-08 session wrote its
#: book 2.6 minutes after its start, its pinned-venv build included; six minutes
#: is more than twice that.
EARLY_STALL_AFTER = dt.timedelta(minutes=6)
#: How many of the session unit's journal lines are saved before a restart.
JOURNAL_LINES = 200
MAX_RESTARTS = 2
#: A held day is retried this long after its last exit (09:31 hold, first retry
#: 09:51), up to :data:`MAX_HELD_RETRIES` times (to about 12:30 ET).
HELD_RETRY_EVERY = dt.timedelta(minutes=20)
MAX_HELD_RETRIES = 8
#: The once-a-day report that today's order book was absent at
#: :data:`BOOK_DUE_BY` (alpha-engine-config-I15808). These two delivery
#: receipts stay in the day's state through session restarts and recoveries.
BOOK_ABSENT = "book_absent"
BOOK_RECOVERED = "book_recovered"
#: The ``kind`` a held retry is recorded under in the day's state file.
HELD_RETRY = "held_retry"
#: The once-a-day report that a held session has been announced
#: (alpha-engine-config-I14646). One of :data:`DOWN_REPORTS`.
HELD = "held"
#: crucible-trader ``daily_session``: the metric a session records whether or
#: not it served, and the prefix of its reason when it held.
SERVED_METRIC = "trader_session_served"
HELD_PREFIX = "held:"
#: ``Result`` of a start the session's ExecCondition= (session-hours-gate.sh,
#: alpha-engine-config-I13544) refused: inactive, nothing ran. The gate admits
#: 09:25-16:00 ET, which holds this watchdog's whole restart window.
SKIPPED_BY_GATE = "exec-condition"

#: Other money-path jobs on this box. Never restart beside one.
MONEY_PATH_UNITS = (
    "alpha-engine-trader-reconcile.service",
    "alpha-engine-trader-pin-smoke.service",
)
KILL_SWITCH_KEY = "trader/kill_switch.json"
_PERSISTENT_MODES = frozenset({"flatten", "freeze"})
#: crucible ``keys.MONEY_PATH_CLAIMS_PREFIX`` / ``money_path_claim_key``.
CLAIMS_PREFIX = "runs/_money_path/claims/"

STATE_DIR = Path("/home/ec2-user/.local/state/crucible-v2/session-watchdog")
INSTANCE_ID_FILE = Path("/var/lib/cloud/data/instance-id")
SYSTEMCTL = "/usr/bin/systemctl"

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=60, check=False)


# --- the facts ------------------------------------------------------------------

#: ``clear``; ``engaged`` (with the reason); ``unreadable`` (read as engaged).
Gate = tuple[Literal["clear", "engaged", "unreadable"], str]
#: Today's order book: written and today's; absent (no document, or one that is
#: not today's book); or unreadable (the read failed, so unknown).
BookState = Literal["present", "absent", "unreadable"]


@dataclass(frozen=True)
class Facts:
    """Everything one tick decides on. Gathered by :func:`gather`; pure data."""

    now: dt.datetime
    session: Unit
    watch: Doc | None = None
    run: Doc | None = None
    #: Whether the session's journal shows a stop request since its last start:
    #: ``True``/``False``, ``None`` when the journal could not be read.
    stop_requested: bool | None = False
    busy: tuple[str, ...] = ()
    kill_switch: Gate = ("clear", "")
    chain: Gate = ("clear", "")
    restarts: int = 0
    reported: frozenset[str] = field(default_factory=lambda: frozenset[str]())
    held_retries: int = 0
    #: Today's order book (alpha-engine-config-I15808). The default never
    #: triggers the missing-book rule.
    book: BookState = "present"
    #: What is at the book key instead of today's book, for the page; empty
    #: when nothing is.
    book_problem: str = ""
    #: The session's start-up progress record, ``None`` when absent.
    progress: Doc | None = None
    #: ``False`` when the progress record could not be read (other than absent).
    progress_readable: bool = True


Action = Literal[
    "none",
    "wait",
    "restart",
    "start",
    "retry_held",
    "give_up",
    "hold",
    "hard_stop",
    "recovered",
    "page_held",
    "page_book",
    "book_recovered",
]

#: The once-a-day reports that tell the channel the session is DOWN and staying
#: down. After one of them, a session seen running again is announced once
#: (:data:`RECOVERED`): Brian 2026-11-12, "we never updated the channel that it
#: is now working again" -- the last word in #trades was "out of restarts" for
#: a session a manual start had brought back an hour earlier.
DOWN_REPORTS = ("give_up", "operator_stop", "kill_switch", "chain", "held_out", HELD)
RECOVERED = "recovered"


@dataclass(frozen=True)
class Decision:
    """What to do, why, and (for ``hold``) which once-a-day report it is.

    ``auto_fix`` is what a ``page_held`` or ``page_book`` notice says the
    watchdog does next."""

    action: Action
    reason: str
    report: str = ""
    auto_fix: str = ""


def _when(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _hm(moment: dt.datetime) -> str:
    return moment.astimezone(NEW_YORK).strftime("%H:%M")


def held_reason(run: Doc | None) -> str | None:
    """Why an ``ok`` run record HELD (served nothing), or ``None`` when it did not."""
    if run is None or run.get("status") != "ok":
        return None
    metrics = run.get("metrics")
    if not isinstance(metrics, list):
        return None
    for raw in cast(list[object], metrics):
        if not isinstance(raw, dict):
            continue
        metric = cast(Mapping[str, object], raw)
        reason = metric.get("status_reason")
        if (
            metric.get("name") == SERVED_METRIC
            and isinstance(reason, str)
            and reason.startswith(HELD_PREFIX)
        ):
            return reason[len(HELD_PREFIX) :].strip()
    return None


def _finished(f: Facts) -> str | None:
    """Why today's session counts as done, or ``None``. A held run record is not done."""
    if f.watch is not None and f.watch.get("state") == "complete":
        return "its entry/exit watch is complete"
    if f.run is not None and f.run.get("status") == "ok" and held_reason(f.run) is None:
        return "its run record is ok"
    return None


def _started(session: Unit) -> dt.datetime | None:
    """When the current (or last) run of the unit began, ExecStartPre included."""
    return session.stamp("InactiveExitTimestamp") or session.stamp("ExecMainStartTimestamp")


def _exited(f: Facts) -> dt.datetime:
    """When the session's last run ended (its start, or now, when systemd has no exit)."""
    return f.session.stamp("ExecMainExitTimestamp") or _started(f.session) or f.now


def _held_why(f: Facts, held: str) -> str:
    return f"the session held at {_hm(_exited(f))} ET and served nothing ({held[:160]})"


def _held_plan(f: Facts, local: dt.datetime, last: dt.datetime) -> str:
    """What the watchdog does next about a held session: the page's Auto-fix line."""
    opens = dt.datetime.combine(local.date(), WINDOW_OPEN, tzinfo=NEW_YORK)
    retry_at = max(_exited(f) + HELD_RETRY_EVERY, opens, f.now)
    state, detail = f.kill_switch
    if f.session.result != "success" or f.stop_requested is not False:
        blocked = "the session did not end cleanly on its own, so a held retry does not apply"
    elif f.held_retries >= MAX_HELD_RETRIES:
        blocked = f"the {MAX_HELD_RETRIES} held retries for today are used"
    elif state != "clear":
        blocked = f"the kill switch is {state} ({detail})"
    elif retry_at > last:
        blocked = f"no retry is left today (the last restart is at {_hm(last)} ET)"
    else:
        every = int(HELD_RETRY_EVERY.total_seconds() // 60)
        return (
            f"the watchdog starts it again from {_hm(retry_at)} ET, every {every} minutes, up "
            f"to {MAX_HELD_RETRIES - f.held_retries} more time(s) today; a retry whose inputs "
            "are still missing holds again and routes nothing"
        )
    return f"none: {blocked}"


def _held_page(f: Facts, local: dt.datetime, last: dt.datetime) -> Decision | None:
    """The once-a-day ``page_held`` notice for today's held session, or ``None``.

    alpha-engine-config-I14646: a session that held (its ``ok`` run record's
    ``trader_session_served`` reads ``held: ...``) and is not running is
    announced on the first tick that sees it, whatever the retry spacing."""
    if HELD in f.reported or f.session.active not in ("inactive", "failed"):
        return None
    started = _started(f.session)
    if started is None or started.astimezone(NEW_YORK).date() != local.date():
        return None  # not run today: the run record is not today's session's
    if f.run is None or f.run.get("calendar_date") not in (None, local.date().isoformat()):
        return None  # a record written on another date (an after-hours hold)
    held = held_reason(f.run)
    if held is None or _finished(f) is not None:
        return None
    return Decision(
        "page_held", _held_why(f, held), report=HELD, auto_fix=_held_plan(f, local, last)
    )


def last_progress(progress: Doc | None, since: dt.datetime) -> tuple[str, dt.datetime] | None:
    """``(step, when)`` of the last step the newest attempt begun at or after ``since`` reached.

    ``since`` is when the unit's current run began: an attempt begun before it
    is a previous run's. ``None`` when no such attempt reached a step.
    """
    attempts = None if progress is None else progress.get("attempts")
    if not isinstance(attempts, list):
        return None
    for raw in reversed(cast(list[object], attempts)):
        if not isinstance(raw, dict):
            continue
        attempt = cast(Mapping[str, object], raw)
        begun = _when(attempt.get("started_at_utc"))
        if begun is None or begun < since:
            continue
        steps = attempt.get("steps")
        found: tuple[str, dt.datetime] | None = None
        for item in cast(list[object], steps) if isinstance(steps, list) else []:
            if not isinstance(item, dict):
                continue
            step = cast(Mapping[str, object], item)
            at = _when(step.get("at_utc"))
            if at is not None and (found is None or at >= found[1]):
                found = (str(step.get("step")), at)
        return found
    return None


def _missing_book(f: Facts, local: dt.datetime) -> tuple[Action, str] | None:
    """``("restart", why)`` for a running session stalled before its book, else ``None``.

    alpha-engine-config-I15808: today's order book absent, the session running
    for :data:`EARLY_STALL_AFTER`, no step at or past the book on its progress
    record, no watch written since it began, and no progress for
    :data:`EARLY_STALL_AFTER`.
    """
    if not f.session.running or f.book != "absent" or not f.progress_readable:
        return None
    if _finished(f) is not None:
        return None
    started = _started(f.session)
    if started is None or started.astimezone(NEW_YORK).date() != local.date():
        return None
    if f.now - started < EARLY_STALL_AFTER:
        return None
    watched = _when(None if f.watch is None else f.watch.get("updated_at_utc"))
    if watched is not None and watched >= started:
        return None  # the watch is written after the book: past the start-up
    reached = last_progress(f.progress, started)
    if reached is not None and reached[0] == BOOK_SAVED:
        return None  # the book step ran; a book it could not write is its own page
    moved = started if reached is None else max(reached[1], started)
    if f.now - moved < EARLY_STALL_AFTER:
        return None
    minutes = int((f.now - moved).total_seconds() // 60)
    where = (
        "no start-up step is on its progress record (the pinned venv build or the "
        "process start did not finish)"
        if reached is None
        else f"its last start-up step was {reached[0]} at {_hm(reached[1])} ET"
    )
    return (
        "restart",
        f"the session started at {_hm(started)} ET and has written no order book for "
        f"today{f' (the book key holds: {f.book_problem})' if f.book_problem else ''}; "
        f"{where}, {minutes} minutes ago",
    )


def _where(f: Facts, local: dt.datetime) -> str:
    """Where today's session is, for the missing-book page."""
    started = _started(f.session)
    if started is None or started.astimezone(NEW_YORK).date() != local.date():
        return "the session has not started today"
    if not f.session.running:
        return (
            f"the session started at {_hm(started)} ET and is {f.session.active} "
            f"(result {f.session.result})"
        )
    reached = last_progress(f.progress, started)
    step = (
        "no start-up step is on its progress record yet"
        if reached is None
        else f"its last start-up step was {reached[0]} at {_hm(reached[1])} ET"
    )
    return f"the session is running since {_hm(started)} ET; {step}"


def _book_write_failed(run: Doc | None) -> bool:
    """Whether an ok run record says the session did not write its order book.

    Exactly what crucible ``alerts.evaluate_order_book`` pages on: an ok
    manifest whose ``trader_order_book_written`` row is not ``OK``, or absent.
    """
    if run is None or run.get("status") != "ok":
        return False
    metrics = run.get("metrics")
    for raw in cast(list[object], metrics) if isinstance(metrics, list) else []:
        if isinstance(raw, dict):
            metric = cast(Mapping[str, object], raw)
            if metric.get("name") == ORDER_BOOK_METRIC:
                return metric.get("status") != "OK"
    return True


def decide_book(f: Facts) -> Decision | None:
    """Decide the book deadline notice independently of session remediation."""
    local = f.now.astimezone(NEW_YORK)
    if not is_trading_day(local.date()):
        return None
    if not BOOK_DUE_BY <= local.time() <= _last_restart(local).time():
        return None
    if f.book == "present":
        if BOOK_ABSENT in f.reported and BOOK_RECOVERED not in f.reported:
            return Decision(
                "book_recovered",
                f"the watchdog read today's order book at {_hm(f.now)} ET",
                report=BOOK_RECOVERED,
            )
        return None
    if BOOK_ABSENT in f.reported or held_reason(f.run) is not None:
        return None
    if _book_write_failed(f.run):
        return None  # crucible alerts.evaluate_order_book pages this (trader.order_book)
    state, detail = f.kill_switch
    auto_fix = (
        f"none: the kill switch is {state} ({detail}), so the watchdog does not restart it"
        if state != "clear"
        else SESSION_WATCHDOG_AUTO_FIX
    )
    book = f"is not usable ({f.book_problem})" if f.book_problem else "is absent"
    return Decision(
        "page_book",
        f"at {_hm(f.now)} ET today's order book {book}, due by {BOOK_DUE_BY:%H:%M} ET; "
        f"{_where(f, local)}",
        report=BOOK_ABSENT,
        auto_fix=auto_fix,
    )


def _problem(f: Facts, local: dt.datetime, last: dt.datetime) -> tuple[Action, str] | Decision:
    """``(restart|start, why)`` for a dead or stalled session, else the Decision that ends it.

    Always answers: a healthy session is a ``none`` Decision. ``last`` is the
    last restart time today."""
    done = _finished(f)
    if done is not None:
        if HELD in f.reported:
            # A held retry served: the run record a serving session writes at
            # its start is ok, so the day is done before its watch is judged.
            # Said once, after the held page (alpha-engine-config-I14646).
            return Decision(
                "recovered", f"a retry served after the held notice: {done}", report=RECOVERED
            )
        return Decision("none", f"today's session is done: {done}")
    started = _started(f.session)
    started_today = started is not None and started.astimezone(NEW_YORK).date() == local.date()
    if f.session.running:
        if started is None or f.now - started < STALE_AFTER:
            return Decision("none", "the session is running and too young to judge")
        updated = _when(None if f.watch is None else f.watch.get("updated_at_utc"))
        # A watch written before this run began is the previous run's.
        last = max(updated, started) if updated is not None else started
        if f.now - last <= STALE_AFTER:
            healthy = f"the session is running; its watch wrote at {_hm(last)} ET"
            down = [r for r in DOWN_REPORTS if r in f.reported]
            if down:
                return Decision(
                    "recovered",
                    f"{healthy}, after the {down[0].replace('_', ' ')} notice",
                    report=RECOVERED,
                )
            return Decision("none", healthy)
        return (
            "restart",
            f"the session is running but its watch has not written since {_hm(last)} ET",
        )
    if f.session.active not in ("inactive", "failed"):
        return Decision("none", f"the session is {f.session.active}; judged on the next tick")
    if not started_today:
        return "start", "the session has not run today"
    if f.session.result == SKIPPED_BY_GATE:
        # Its hours gate refused the last start (an ExecCondition= skip): no
        # step of the session ran, so it has not run today. Never an operator
        # stop, and inside this window the gate admits the start.
        return (
            "start",
            "the session has not run today (its last start was refused by its hours gate)",
        )
    held = held_reason(f.run)
    if held is not None and f.session.result == "success" and f.stop_requested is False:
        exited = _exited(f)
        why = _held_why(f, held)
        if f.now - exited < HELD_RETRY_EVERY:
            page = _held_page(f, local, last)
            if page is not None:
                return page
            return Decision("none", f"{why}; retried from {_hm(exited + HELD_RETRY_EVERY)} ET")
        return "retry_held", why
    if f.session.result == "success":
        return Decision(
            "hold",
            "the session was stopped at "
            f"{_hm(f.session.stamp('ExecMainExitTimestamp') or f.now)} ET "
            "without finishing (a clean stop is an operator stop)",
            report="operator_stop",
        )
    if f.stop_requested is None:
        return Decision(
            "hold",
            f"the session ended {f.session.result}, and its journal could not be read to rule "
            "out an operator stop",
            report="operator_stop",
        )
    if f.stop_requested:
        return Decision(
            "hold",
            f"the session ended {f.session.result} after a stop request (an operator stop)",
            report="operator_stop",
        )
    return (
        "start",
        f"the session ended {f.session.result} at "
        f"{_hm(f.session.stamp('ExecMainExitTimestamp') or f.now)} ET",
    )


def _last_restart(local: dt.datetime) -> dt.datetime:
    close = dt.datetime.combine(local.date(), session_close_et(local.date()), tzinfo=NEW_YORK)
    return close - WINDOW_CLOSE_BEFORE


def decide(f: Facts) -> Decision:
    """Facts to action. Pure: every rule of the module docstring, in order."""
    local = f.now.astimezone(NEW_YORK)
    if not is_trading_day(local.date()):
        return Decision("none", f"{local.date()} is not an NYSE session")
    if HARD_STOP_AT <= local.time() <= HARD_STOP_UNTIL:
        if f.session.running and (f.restarts > 0 or f.held_retries > 0):
            return Decision(
                "hard_stop", "a session this watchdog restarted is still running at 16:05 ET"
            )
        return Decision("none", "16:05 pass: nothing this watchdog restarted is running")
    last_at = _last_restart(local)
    close = last_at + WINDOW_CLOSE_BEFORE
    last = last_at.time()
    # A running session with no book is judged from 09:31, ahead of the window
    # (alpha-engine-config-I15808); every gate below still applies to it.
    early = _missing_book(f, local) if EARLY_OPEN <= local.time() <= last else None
    if early is None and not WINDOW_OPEN <= local.time() <= last:
        # Outside the restart window a held session is still announced, from
        # the session's own start to the close (alpha-engine-config-I14646).
        page = _held_page(f, local, last_at) if PAGE_OPEN <= local.time() < close.time() else None
        if page is not None:
            return page
        return Decision(
            "none", f"{local:%H:%M} ET is outside the {WINDOW_OPEN:%H:%M}-{last:%H:%M} ET window"
        )
    found = early if early is not None else _problem(f, local, last_at)
    if isinstance(found, Decision):
        return found
    action, why = found
    state, detail = f.kill_switch
    if state != "clear":
        return Decision(
            "hold",
            f"{why}; not restarting: the kill switch is {state} ({detail})",
            report="kill_switch",
        )
    state, detail = f.chain
    if state != "clear":
        return Decision("hold", f"{why}; not restarting: {detail}", report="chain")
    if f.busy:
        return Decision("wait", f"{why}; waiting: {', '.join(f.busy)} is running")
    if action == "retry_held":
        if f.held_retries >= MAX_HELD_RETRIES:
            return Decision(
                "hold",
                f"{why}; {MAX_HELD_RETRIES} held retries already used today",
                report="held_out",
            )
        return Decision(action, why)
    if f.restarts >= MAX_RESTARTS:
        return Decision(
            "give_up", f"{why}; {MAX_RESTARTS} restarts already used today", report="give_up"
        )
    return Decision(action, why)


# --- gathering ------------------------------------------------------------------

_PROPERTIES = (
    "ActiveState",
    "SubState",
    "Result",
    "InactiveExitTimestamp",
    "ExecMainStartTimestamp",
    "ExecMainExitTimestamp",
)


def session_state(run: Runner = _run) -> Unit:
    """``systemctl show`` of the session, with when its last start began."""
    proc = run(
        [SYSTEMCTL, "show", SESSION_UNIT, "--timestamp=unix", f"--property={','.join(_PROPERTIES)}"]
    )
    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _PROPERTIES:
            props[key] = value
    return Unit(props)


def busy_units(run: Runner = _run) -> tuple[str, ...]:
    """The other money-path units that are running or starting. Unreadable reads as busy."""
    busy: list[str] = []
    for unit in MONEY_PATH_UNITS:
        proc = run([SYSTEMCTL, "show", unit, "--property=ActiveState"])
        state = proc.stdout.strip().partition("=")[2]
        if proc.returncode != 0 or not state:
            busy.append(f"{unit} (state unreadable)")
        elif state in ("active", "activating", "deactivating", "reloading"):
            busy.append(unit)
    return tuple(busy)


def stop_requested(session: Unit, run: Runner = _run) -> bool | None:
    """Whether systemd logged a stop job for the session since its last start.

    systemd writes ``Stopping <unit or description>...`` only when a stop was
    requested (an operator's ``systemctl stop``, or a restart); a run that
    fails on its own does not. Read through ``sudo -n``, as the failure
    notifier does. ``None`` when it cannot be read.
    """
    started = _started(session)
    if started is None:
        return None
    # One second past the start: a watchdog restart's own ``Stopping`` line
    # lands in the second its new run begins, and belongs to the run before.
    since = f"@{int(started.timestamp()) + 1}"
    argv = ["sudo", "-n", "journalctl", "--unit", SESSION_UNIT, "--since", since]
    proc = run([*argv, "--output", "cat", "--no-pager"])
    if proc.returncode != 0:
        return None
    return any(line.startswith("Stopping ") for line in proc.stdout.splitlines())


def journal_tail(run: Runner = _run) -> tuple[str | None, str]:
    """``(text, "")`` of the session unit's last :data:`JOURNAL_LINES` lines, or ``(None, why)``.

    Read through ``sudo -n``, as :func:`stop_requested` reads it. The same
    unit's journal is what the failure page already carries, unredacted.
    """
    argv = ["sudo", "-n", "journalctl", "--unit", SESSION_UNIT, "--lines", str(JOURNAL_LINES)]
    proc = run([*argv, "--output", "short-iso", "--no-pager"])
    if proc.returncode != 0:
        return None, f"journalctl exited {proc.returncode}: {proc.stderr.strip()[:120]}"
    return proc.stdout, ""


def save_journal(store: Store, *, now: dt.datetime, run: Runner = _run) -> str:
    """Copy the session's journal tail to the store; say where, or why not. Never raises."""
    day = previous_trading_day(now.astimezone(NEW_YORK).date()).isoformat()
    key = journal_key(day, now)
    text, why = journal_tail(run)
    if text is None:
        return f"its journal tail was not saved ({why})"
    try:
        store.put_text(key, text)
    except Exception as exc:  # noqa: BLE001 -- the restart is the deliverable; see below
        # Failure mode swallowed: the journal copy could not be written. Why
        # the deliverable survives: the restart does not depend on it. Recording
        # surface: the restart notice's reason, which says it was not saved.
        return f"its journal tail was not saved ({type(exc).__name__}: {str(exc)[:120]})"
    return f"its last {JOURNAL_LINES} journal lines are saved at {key}"


def read_kill_switch(store: Store, day: str) -> Gate:
    """The kill switch as crucible-trader ``assert_trading_permitted`` reads it."""
    doc, reason = store.read(KILL_SWITCH_KEY)
    if reason in ("AccessDenied", "403"):
        return ("clear", "absent")
    if reason is not None:
        return ("unreadable", reason[:80])
    if doc is None or not doc.get("engaged"):
        return ("clear", "not engaged")
    mode = str(doc.get("mode"))
    if mode in _PERSISTENT_MODES or doc.get("trading_day") == day:
        return ("engaged", f"{mode} since {doc.get('since')}")
    return ("clear", f"a {mode} for {doc.get('trading_day')} has lapsed")


def read_chain(store: Store, run: Doc | None) -> Gate:
    """Whether a rerun can rewrite the session's run record at its own chain index."""
    link = None if run is None else run.get("money_path_link")
    if not isinstance(link, dict):
        return ("clear", "the run record is not in the money-path chain")
    index = cast(Mapping[str, object], link).get("index")
    if not isinstance(index, int) or isinstance(index, bool):
        return ("unreadable", "the run record's money-path index is not a number")
    successor = f"{CLAIMS_PREFIX}{index + 1:08d}.json"
    try:
        paginator = store.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=store.bucket, Prefix=store.key(successor)):
            if page.get("Contents"):
                return (
                    "engaged",
                    f"a later money-path run has claimed chain index {index + 1}, so a rerun "
                    "would move the session's record past it and break the chain",
                )
    except Exception as exc:  # noqa: BLE001 -- fail closed: no restart on a chain it could not read
        return ("unreadable", f"the money-path claims could not be listed ({type(exc).__name__})")
    return ("clear", f"chain index {index + 1} is unclaimed")


@dataclass
class State:
    """Today's restarts and the once-a-day reports already sent."""

    restarts: list[dict[str, str]] = field(default_factory=lambda: list[dict[str, str]]())
    reported: list[str] = field(default_factory=lambda: list[str]())


def load_state(path: Path) -> State:
    try:
        raw: object = json.loads(path.read_text())
    except FileNotFoundError:
        return State()
    except (OSError, ValueError):
        # Unreadable counts as the cap reached: never more restarts than allowed.
        return State(
            restarts=[{"at": "?", "why": "state unreadable"}] * MAX_RESTARTS
            + [{"at": "?", "why": "state unreadable", "kind": HELD_RETRY}] * MAX_HELD_RETRIES
        )
    doc = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    restarts = doc.get("restarts")
    reported = doc.get("reported")
    return State(
        restarts=[
            cast(dict[str, str], r) for r in cast(list[object], restarts) if isinstance(r, dict)
        ]
        if isinstance(restarts, list)
        else [],
        reported=[str(r) for r in cast(list[object], reported)]
        if isinstance(reported, list)
        else [],
    )


def restarts_used(state: State) -> int:
    """Restarts counted against :data:`MAX_RESTARTS`: every attempt but a held retry."""
    return sum(1 for r in state.restarts if r.get("kind") != HELD_RETRY)


def held_retries_used(state: State) -> int:
    """Held retries counted against :data:`MAX_HELD_RETRIES`."""
    return sum(1 for r in state.restarts if r.get("kind") == HELD_RETRY)


def save_state(path: Path, state: State) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"restarts": state.restarts, "reported": state.reported}, indent=2) + "\n"
    )
    tmp.replace(path)


def gather(store: Store, *, now: dt.datetime, state: State, run: Runner = _run) -> Facts:
    """Read everything :func:`decide` needs. The store reads are the notices' own."""
    day = previous_trading_day(now.astimezone(NEW_YORK).date()).isoformat()
    session = session_state(run)
    watch, _ = store.read(f"{ENTRY_WATCH_PREFIX}{day}.json")
    record, _ = store.read(f"{RUNS_PREFIX}{day}/run.json")
    book, book_reason = store.read(f"{ORDER_BOOK_PREFIX}{day}.json")
    book_state, book_problem = _book_state(
        book, book_reason, day=day, session=now.astimezone(NEW_YORK).date()
    )
    progress, progress_reason = store.read(progress_key(day))
    return Facts(
        now=now,
        session=session,
        watch=watch,
        run=record,
        stop_requested=False if session.running else stop_requested(session, run),
        busy=busy_units(run),
        kill_switch=read_kill_switch(store, day),
        chain=read_chain(store, record),
        restarts=restarts_used(state),
        reported=frozenset(state.reported),
        held_retries=held_retries_used(state),
        book=book_state,
        book_problem=book_problem,
        progress=progress,
        progress_readable=progress_reason is None or progress_reason in _ABSENT,
    )


#: What a GET of an absent key returns to the trader's role, which has no ListBucket.
_ABSENT = ("AccessDenied", "403")


def _book_state(
    doc: Doc | None, reason: str | None, *, day: str, session: dt.date
) -> tuple[BookState, str]:
    """``(state, problem)`` of the document at the decision ``day``'s book key.

    ``present`` only for ``day``'s order book built for ``session``
    (:func:`book_problem`, the open notice's check); any other document is
    ``absent``, with what it is."""
    if doc is None:
        if reason is None or reason in _ABSENT:
            return "absent", ""
        return "unreadable", f"the read failed: {reason}"
    problem = book_problem(doc, day=day, session=session)
    return ("present", "") if problem is None else ("absent", problem)


# --- messages -------------------------------------------------------------------


def start_command(instance_id: str, region: str) -> str:
    """The exact command that starts the session on this box from a laptop."""
    return (
        f"aws ssm send-command --region {region} --instance-ids {instance_id} "
        "--document-name AWS-RunShellScript "
        f"--parameters 'commands=[\"sudo systemctl start --no-block {SESSION_UNIT}\"]'"
    )


def _instance_id(path: Path = INSTANCE_ID_FILE) -> str:
    try:
        return path.read_text().strip() or "<trading box instance id>"
    except OSError:
        return "<trading box instance id>"


def message(
    d: Decision,
    *,
    now: dt.datetime,
    restarts: int,
    command: str,
    held_retries: int = 0,
    command_failed: bool = False,
) -> tuple[str, str]:
    """``(text, auto_fix)`` for a decision that is reported."""
    at = _hm(now)
    if d.action == "page_held":
        body = f"*v2 trading session HELD: no orders until it serves*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="no orders go out while the session is held",
            auto_fix=d.auto_fix,
            action=(
                "publish what the hold names (the day's predictions feed, champion pointer or "
                "construction inputs); the next held retry then trades the day. To start it "
                f"at once after that: {command}"
            ),
        ), d.auto_fix
    if d.action == "page_book":
        body = f"*v2 order book MISSING at {BOOK_DUE_BY:%H:%M} ET*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="no order the day's book needs goes out until the book is written",
            auto_fix=d.auto_fix,
            action=(
                "nothing unless a later notice says the watchdog cannot restart the session; "
                "the stalled step is on runs/trader.session/<day>/progress.json. "
                f"To start a session that is not running: {command}"
            ),
        ), d.auto_fix
    if d.action == "book_recovered":
        auto_fix = "none needed"
        body = f"*v2 order book available*\n{d.reason}."
        return brief_alert(body, CONSOLE_URL, auto_fix=auto_fix), auto_fix
    if d.action == "retry_held":
        auto_fix = (
            f"started the session again at {at} ET (held retry {held_retries} of "
            f"{MAX_HELD_RETRIES} today); "
            "if its inputs are still missing it holds again and routes nothing"
        )
        body = f"*v2 trading session held; retried by the watchdog*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact=(
                "no orders went out while it was held; "
                "once its inputs are published, today's book can"
            ),
            auto_fix=auto_fix,
            action=(
                "nothing unless another notice follows; "
                "the watchdog retries a held day up to its daily cap."
            ),
        ), auto_fix
    if d.action in ("restart", "start") and command_failed:
        auto_fix = f"systemctl refused the {d.action} (attempt {restarts} of {MAX_RESTARTS} today)"
        body = f"*v2 trading session {d.action} failed*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="orders that depend on the session may be delayed",
            auto_fix=auto_fix,
            action=f"fix the systemctl failure, then start the session: {command}",
        ), auto_fix
    if d.action in ("restart", "start"):
        auto_fix = (
            f"restarted the session at {at} ET (restart {restarts} of {MAX_RESTARTS} today); "
            "it adopts orders already at the broker and never resends one"
        )
        body = f"*v2 trading session restarted by the watchdog*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="orders were not going out while it was down; the rest of today's book now can",
            auto_fix=auto_fix,
            action=(
                "nothing unless another notice follows; the watchdog retries up to its daily cap."
            ),
        ), auto_fix
    if d.action == "give_up":
        auto_fix = f"none left — {MAX_RESTARTS} restarts used"
        body = f"*v2 trading session DOWN — watchdog out of restarts*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="orders still waiting on their triggers will not go out today",
            auto_fix=auto_fix,
            action=f"after the cause in the session's failure page is fixed, start it: {command}",
        ), auto_fix
    if d.action == "recovered":
        auto_fix = "none needed"
        body = f"*v2 trading session running again*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="orders still waiting on their triggers go out again for the rest of today",
            auto_fix=auto_fix,
            action="nothing.",
        ), auto_fix
    if d.action == "hard_stop":
        auto_fix = f"stopped the restarted session at {at} ET, the hard stop a 09:30 start has"
        body = f"*v2 trading session stopped at its hard stop*\nWhy: {d.reason}."
        return brief_alert(
            body,
            CONSOLE_URL,
            impact="orders it had not sent did not go out; those it sent are on the record",
            auto_fix=auto_fix,
            action="nothing; the 16:10 pin smoke and the 16:45 reconcile now have the client id.",
        ), auto_fix
    # hold
    auto_fix = "none — the watchdog does not restart this session"
    why = {
        "operator_stop": "the session was stopped on purpose; it is left stopped",
        "kill_switch": "the kill switch holds trading; the session is left down",
        "chain": "a rerun now would break the money-path chain the trader verifies",
        "held_out": "its inputs never arrived within the watchdog's held retries",
    }.get(d.report, "the watchdog will not restart it")
    body = f"*v2 trading session not restarted*\nWhy: {d.reason}."
    return brief_alert(
        body,
        CONSOLE_URL,
        impact=f"no orders go out for the rest of today; {why}",
        auto_fix=auto_fix,
        action=f"to resume trading today, start it: {command}",
    ), auto_fix


# --- one tick -------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    decision: Decision
    delivered: bool = True


def act(
    d: Decision,
    *,
    now: dt.datetime,
    state: State,
    state_path: Path,
    run: Runner = _run,
    send: Callable[..., bool],
    command: str,
    store: Store | None = None,
) -> Outcome:
    """Carry out one decision; sends at most one message.

    ``store`` is where a restart or start first saves the session's journal tail.
    """
    if d.action in ("none", "wait"):
        return Outcome(d)
    if d.action == "recovered":
        text, auto_fix = message(
            d,
            now=now,
            restarts=restarts_used(state),
            held_retries=held_retries_used(state),
            command=command,
        )
        delivered = send(
            text,
            auto_fix=auto_fix,
            severity="warning",
            source=SESSION_WATCHDOG_SOURCE,
        )
        if delivered:
            # Clearing the down report is what makes this once: the next tick
            # sees nothing to announce, and a later death is announced afresh.
            # The restart cap is untouched; it counts restarts, not notices.
            state.reported[:] = [r for r in state.reported if r not in DOWN_REPORTS]
            save_state(state_path, state)
        return Outcome(d, delivered)
    if d.action in ("hold", "give_up", "page_held", "page_book", "book_recovered"):
        if d.report in state.reported:
            return Outcome(d)
        text, auto_fix = message(
            d,
            now=now,
            restarts=restarts_used(state),
            held_retries=held_retries_used(state),
            command=command,
        )
        delivered = send(
            text,
            auto_fix=auto_fix,
            severity="warning",
            source=SESSION_WATCHDOG_SOURCE,
        )
        if delivered:
            state.reported.append(d.report)
            save_state(state_path, state)
        return Outcome(d, delivered)
    if d.action == "hard_stop":
        result = run(["sudo", "-n", SYSTEMCTL, "stop", "--no-block", SESSION_UNIT])
        if result.returncode != 0:
            d = Decision(
                "hard_stop", f"{d.reason}; the stop was refused ({result.stderr.strip()[:120]})"
            )
        text, auto_fix = message(
            d,
            now=now,
            restarts=restarts_used(state),
            held_retries=held_retries_used(state),
            command=command,
        )
        return Outcome(
            d,
            send(
                text,
                auto_fix=auto_fix,
                severity="warning",
                source=SESSION_WATCHDOG_SOURCE,
            ),
        )
    # restart / start / retry_held: the attempt counts against its cap whether or not it took.
    verb = "restart" if d.action == "restart" else "start"
    entry = {"at": now.astimezone(dt.UTC).isoformat(), "why": d.reason}
    if d.action == "retry_held":
        entry["kind"] = HELD_RETRY
    state.restarts.append(entry)
    save_state(state_path, state)
    if store is not None and d.action in ("restart", "start"):
        d = Decision(d.action, f"{d.reason}; {save_journal(store, now=now, run=run)}")
    result = run(["sudo", "-n", SYSTEMCTL, verb, "--no-block", SESSION_UNIT])
    if result.returncode != 0:
        d = Decision(
            d.action, f"{d.reason}; but `systemctl {verb}` failed ({result.stderr.strip()[:120]})"
        )
    elif d.action == "retry_held" and (held_retries_used(state) > 1 or HELD in state.reported):
        # One notice per held day: the held page (or the first retry, when the
        # page has not gone out) says it; later retries are logged, not sent,
        # so the channel is not paged every 20 minutes while the inputs are
        # late. A retry that serves is announced as running again; one that
        # never does ends in the held_out notice.
        return Outcome(d)
    text, auto_fix = message(
        d,
        now=now,
        restarts=restarts_used(state),
        held_retries=held_retries_used(state),
        command=command,
        command_failed=result.returncode != 0,
    )
    delivered = send(
        text,
        auto_fix=auto_fix,
        severity="warning",
        source=SESSION_WATCHDOG_SOURCE,
    )
    if delivered and d.action == "retry_held" and HELD not in state.reported:
        # This retry's notice announced the held day: no separate page follows.
        state.reported.append(HELD)
        save_state(state_path, state)
    return Outcome(d, delivered)


def tick(
    store: Store,
    *,
    now: dt.datetime,
    run: Runner = _run,
    send: Callable[..., bool],
    state_dir: Path = STATE_DIR,
    command: str = "",
) -> Outcome:
    local = now.astimezone(NEW_YORK)
    state_path = state_dir / f"{local.date().isoformat()}.json"
    state = load_state(state_path)
    if not is_trading_day(local.date()):
        return Outcome(Decision("none", f"{local.date()} is not an NYSE session"))
    facts = gather(store, now=now, state=state, run=run)
    session = decide(facts)
    book = decide_book(facts)
    if book is not None and session.action in ("none", "wait"):
        session, book = book, None
    book_delivered = True
    if book is not None:
        # Page even if starting the session or sending its notice fails.
        book_delivered = act(
            book, now=now, state=state, state_path=state_path, send=send, command=command
        ).delivered
        if not book_delivered:
            logger.error("v2 session watchdog: the %s notice was not delivered", book.action)
    outcome = act(
        session,
        now=now,
        state=state,
        state_path=state_path,
        run=run,
        send=send,
        command=command,
        store=store,
    )
    return Outcome(outcome.decision, outcome.delivered and book_delivered)


def main(argv: list[str] | None = None, *, now: dt.datetime | None = None) -> int:
    """``python -m crucible_trader.box.session_watchdog``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print(f"usage: v2_session_watchdog; got {args!r}", file=sys.stderr)
        return 2
    moment = now or dt.datetime.now(dt.UTC)
    local = moment.astimezone(NEW_YORK)
    in_window = PAGE_OPEN <= local.time() <= HARD_STOP_UNTIL
    if not in_window or not is_trading_day(local.date()):
        logger.info(
            "v2 session watchdog: %s ET is not a trading-day window; nothing to do",
            f"{local:%Y-%m-%d %H:%M}",
        )
        return 0
    env = read_env_file(TRADER_ENV)
    command = start_command(_instance_id(), os.environ.get("AWS_REGION", "us-east-1"))
    outcome = tick(open_store(env), now=moment, send=send_trading_notice, command=command)
    d = outcome.decision
    log = logger.info if d.action in ("none", "wait") else logger.warning
    log("v2 session watchdog: %s: %s", d.action, d.reason)
    if not outcome.delivered:
        logger.error("v2 session watchdog: one or more notices were not delivered")
        return 1
    return 0


__all__ = [
    "Decision",
    "Facts",
    "decide",
    "gather",
    "held_reason",
    "last_progress",
    "main",
    "message",
    "save_journal",
    "tick",
]


if __name__ == "__main__":
    from krepis.logging import guard_entrypoint, setup_logging

    setup_logging("v2-session-watchdog")
    with guard_entrypoint():
        code = main(sys.argv[1:])
    sys.exit(code)
