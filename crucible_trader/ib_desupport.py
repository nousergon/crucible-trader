"""IB warning 2172: warn before IB retires the gateway build (alpha-engine-config-I16368).

**Why this exists.** On 2026-12-17 the trader's session failed because IB had
stopped accepting the installed IB Gateway build two days earlier: the gateway
never opened its API port (alpha-engine-config-I16299). IB had warned for two
months. Every API session on that build received warning 2172, "... will be
desupported on YYYYMMDD", and nothing on the trader read it.
:mod:`crucible_trader.broker_session` names a retired build after the date;
this module covers the weeks before it.

The contract matches the v1 executor's handler, so the two read the same:

* From :data:`DESUPPORT_ALERT_DAYS` days before the desupport date, a WARNING
  log line and an ops alert of severity ``warning``. That alert goes to the
  alert archive and intake, not to the operator's phone.
* From :data:`DESUPPORT_ACT_DAYS` days, severity ``error``, which pages and
  names the upgrade (:data:`UPGRADE_STEP`).
* The dedup key is ``ib-2172-<date>-<severity>-<UTC day>`` with a
  :data:`DEDUP_WINDOW_MIN` window, so a condition is reported at most once a
  day per severity however many sessions connect.
* An alert counts as delivered only when the publisher confirms a channel in
  that publish. The publisher records the dedup marker only after a confirmed
  delivery, so an undelivered alert is retried on the next connect.

The ``errorEvent`` callback only records the warning. :func:`desupport_watch`
reports after the connect has returned or raised, outside the SDK's event loop,
and :func:`report_ib_warning` never raises into a connect path.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import logging
import re
from collections.abc import Generator, Sequence
from typing import Protocol

logger = logging.getLogger(__name__)

#: IB's "this gateway build will be desupported on YYYYMMDD".
IB_WARNING_DESUPPORT = 2172
#: Report when the desupport date is this many days away or less.
DESUPPORT_ALERT_DAYS = 45
#: At this many days or less the alert pages and asks for the upgrade.
DESUPPORT_ACT_DAYS = 14
#: One delivery per dedup key in a rolling 24 hours.
DEDUP_WINDOW_MIN = 24 * 60
#: The alert source, shared with the v1 executor's handler so one alert class
#: covers both.
SOURCE = "ibgateway_desupport"
#: How the operator replaces a build IB is retiring or has retired. The one home
#: for this text on the trader: the 2172 alert and the port-never-opened reason
#: (:data:`crucible_trader.broker_session.RETIRED_BUILD_STEP`) both read it. The
#: gateway install belongs to crucible-executor, which documents it.
UPGRADE_STEP = (
    "install IBKR's current standalone IB Gateway build on the trader box "
    "(crucible-executor DOCS.md section 5)"
)

_DESUPPORT_DATE = re.compile(r"desupported\s+on\s+(\d{8})", re.IGNORECASE)


class Alert(Protocol):
    """An ops-alert sender: True only when a channel confirmed this delivery."""

    def __call__(
        self, message: str, *, severity: str, source: str, dedup_key: str, dedup_window_min: int
    ) -> bool: ...


def parse_desupport_date(message: str) -> dt.date | None:
    """The date in an IB 2172 warning text, or None if it carries none."""
    match = _DESUPPORT_DATE.search(message)
    if match is None:
        return None
    try:
        return dt.datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def dedup_key(when: dt.date, severity: str, today: dt.date) -> str:
    """``ib-2172-<desupport date>-<severity>-<UTC day>``."""
    return f"ib-{IB_WARNING_DESUPPORT}-{when.isoformat()}-{severity}-{today.isoformat()}"


def _default_alert(
    message: str, *, severity: str, source: str, dedup_key: str, dedup_window_min: int
) -> bool:
    from crucible_trader.box.notify import send_ops_alert

    return send_ops_alert(
        message,
        severity=severity,
        source=source,
        dedup_key=dedup_key,
        dedup_window_min=dedup_window_min,
    )


def _is_2172(code: object) -> bool:
    return isinstance(code, int | str) and str(code).strip() == str(IB_WARNING_DESUPPORT)


def report_ib_warning(
    code: object,
    message: object,
    *,
    today: dt.date | None = None,
    alert: Alert | None = None,
) -> bool:
    """Log and alert on IB warning 2172 when the desupport date is near.

    True only when this publish confirmed delivery. Never raises.
    """
    try:
        if not _is_2172(code):
            return False
        text = str(message)
        when = parse_desupport_date(text)
        if when is None:
            logger.warning("IB warning 2172 carried no desupport date: %s", text[:200])
            return False
        today = today or dt.datetime.now(dt.UTC).date()
        days = (when - today).days
        if days > DESUPPORT_ALERT_DAYS:
            logger.info(
                "IB Gateway build desupported on %s (%d days away): %s", when, days, text[:200]
            )
            return False
        logger.warning(
            "IB Gateway build will be desupported on %s, %d day(s) away (IB warning 2172): %s",
            when,
            days,
            text[:200],
        )
        act = days <= DESUPPORT_ACT_DAYS
        severity = "error" if act else "warning"
        body = (
            f"IB Gateway build desupported on {when.isoformat()} ({days} day(s) away)\n"
            f"IB warning 2172 on the v2 trader's broker session: {text[:300]}\n"
            "Impact: once IB stops accepting the build, the gateway never opens its API port "
            "and no session can trade.\n"
            + (
                f"You: {UPGRADE_STEP} before {when.isoformat()}."
                if act
                else f"You: plan the upgrade before that date: {UPGRADE_STEP}."
            )
        )
        delivered = (alert or _default_alert)(
            body,
            severity=severity,
            source=SOURCE,
            dedup_key=dedup_key(when, severity, today),
            dedup_window_min=DEDUP_WINDOW_MIN,
        )
        if not delivered:
            logger.warning(
                "IB warning 2172 alert not delivered (%s); the next connect retries", severity
            )
        return delivered
    except Exception as exc:  # noqa: BLE001 -- a connect path must never fail on this report
        logger.warning("IB warning 2172 check failed: %s: %s", type(exc).__name__, exc)
        return False


@contextlib.contextmanager
def desupport_watch(client: object, *, alert: Alert | None = None) -> Generator[None]:
    """Report IB warning 2172 for what ``client`` emits inside the block.

    The ``errorEvent`` handler only records the warning. The report and its
    alert run after the block ends, whether it returned or raised.
    """
    seen: list[tuple[object, object]] = []

    def on_error(_req_id: object, code: object, message: object = "", *_rest: object) -> None:
        if _is_2172(code) and (code, message) not in seen:
            seen.append((code, message))

    error_event = getattr(client, "errorEvent", None)
    if error_event is not None:
        error_event.connect(on_error)
    try:
        yield
    finally:
        if error_event is not None:
            error_event.disconnect(on_error)
        for code, message in seen:
            report_ib_warning(code, message, alert=alert)


def main(argv: Sequence[str] | None = None, *, alert: Alert | None = None) -> int:
    """``python -m crucible_trader.ib_desupport --replay "<2172 text>"``.

    A controlled replay of one 2172 warning through the same report and alert
    path a live session uses, for the run record. Prints the outcome as JSON.
    Exit 0 when the alert was delivered or none was due, 1 when it was due and
    not delivered.
    """
    parser = argparse.ArgumentParser(description="Replay IB warning 2172 through the alert path")
    parser.add_argument("--replay", required=True, help="the warning text, with its date")
    parser.add_argument("--today", type=dt.date.fromisoformat, help="UTC day (default: today)")
    args = parser.parse_args(argv)
    today: dt.date = args.today or dt.datetime.now(dt.UTC).date()
    text: str = args.replay
    when = parse_desupport_date(text)
    due = when is not None and (when - today).days <= DESUPPORT_ALERT_DAYS
    delivered = report_ib_warning(IB_WARNING_DESUPPORT, text, today=today, alert=alert)
    outcome = {
        "desupport_date": None if when is None else when.isoformat(),
        "today": today.isoformat(),
        "due": due,
        "delivered": delivered,
    }
    print(json.dumps(outcome, sort_keys=True))
    return 1 if due and not delivered else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
