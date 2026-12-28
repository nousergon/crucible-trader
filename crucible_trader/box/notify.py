"""Senders for the v2 box: the three Telegram senders the alert modules use, and
the ops-alert sender (:func:`send_ops_alert`).

A port of ``send_trade_alert``, ``send_daemon_status`` and ``send_trading_notice``
from the v1 executor's notifier (alpha-engine-config-I14129, part of
alpha-engine-config-I14079). Signatures and message text are byte-identical to
that notifier, and the credentials and topic ids come from the same places: the
bot token and chat id are resolved by :func:`krepis.telegram.send_message`
(``TELEGRAM_BOT_TOKEN`` / ``TELEGRAM_CHAT_ID``, else the secret store behind
:func:`krepis.telegram.get_secret`), and the forum topics from the
``TELEGRAM_TOPIC_*`` environment variables, else the executor's older
``FLOW_DOCTOR_TELEGRAM_THREAD_*`` variables, else the parameters of that older
name in the same secret store the bot token comes from (where the executor's
own topic ids live; the box units set no topic variable). flow-doctor is being
retired. No new secret name.

**flow-doctor is not a dependency of this package.** The executor notifier
routed trade alerts and daemon status through flow-doctor and fell back to the
transport only when flow-doctor was inactive or past its daily cap. Here there
is no flow-doctor, so every message is sent through ``krepis.telegram``
directly, to the topic flow-doctor would have chosen for its severity (trades:
``#trades``; daemon status: ops-health). That makes every message behave like
an executor message that flow-doctor's cap held back: ``essential=True`` status
messages walk the re-route order (own topic, ops-health, the bare chat) and a
non-essential one is a single attempt.

:func:`send_ops_alert` is not a v1 port. It publishes an operator alert
through :func:`krepis.alerts.publish` with an explicit severity and source, for
a condition that has a dedup key (IB warning 2172, alpha-engine-config-I16368).

Nothing here raises on a failed send: each Telegram sender returns whether the
message was delivered, :func:`send_ops_alert` returns a
:class:`~crucible_trader.alert_delivery.Delivery`, and
each logs why not.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from krepis.secrets import get_secret
from krepis.telegram import send_message

from crucible_trader.alert_delivery import Delivery

logger = logging.getLogger(__name__)

TRADE_FILL_SOURCE = "crucible-executor/trade-fill"
SESSION_SUMMARY_SOURCE = "crucible-executor/session-summary"
MARKET_ALERT_SOURCE = "crucible-executor/v2-market-alert"
RELEASE_ALERT_SOURCE = "crucible-executor/release-alert"
SESSION_WATCHDOG_SOURCE = "crucible-executor/session-watchdog"

_ET = ZoneInfo("America/New_York")

_TOPIC_BY_SEVERITY = {
    "critical": "CRITICAL",
    "error": "OPS_HEALTH",
    "warning": "OPS_HEALTH",
    "info": "TRADES",
}
#: Each topic's variable, then the executor's older name for the same topic.
_TOPIC_ENV_PREFIXES = ("TELEGRAM_TOPIC_", "FLOW_DOCTOR_TELEGRAM_THREAD_")
# One ERROR per process per refusing topic; later re-routes stay WARNING so a
# broken topic is reported once a day, not once per trade.
_REROUTE_REPORTED: set[int | None] = set()


def _topic_thread_id(severity: str) -> int | None:
    topic = _TOPIC_BY_SEVERITY.get(severity)
    if topic is None:
        return None
    raw = next(
        (v for prefix in _TOPIC_ENV_PREFIXES if (v := os.environ.get(prefix + topic, "")).strip()),
        "",
    )
    if not raw.strip():
        # The store keeps the topic ids under the executor's name only.
        raw = get_secret(_TOPIC_ENV_PREFIXES[-1] + topic, required=False) or ""
    try:
        return int(raw) if raw.strip() else None
    except ValueError:
        return None


def _routes(severity: str) -> list[int | None]:
    """The message's own topic, then ops-health, then the chat with no topic."""
    primary = _topic_thread_id(severity)
    routes: list[int | None] = [primary]
    ops_health = _topic_thread_id("warning")
    if ops_health is not None and ops_health not in routes:
        routes.append(ops_health)
    if None not in routes:
        routes.append(None)
    return routes


def _send_routed(
    message: str,
    *,
    severity: str,
    source: str,
    label: str,
    route_severity: str | None = None,
) -> bool:
    """Deliver ``message`` on the first route Telegram accepts, saying which worked.

    ``route_severity`` picks the forum topic; ``severity`` is recorded on the
    alert event. They differ only when a message's topic must stay fixed while
    its event severity is informational (the session summary).
    """
    routes = _routes(route_severity or severity)
    primary = routes[0]
    for i, thread in enumerate(routes):
        text = (
            message
            if i == 0
            else f"[re-routed: Telegram topic {primary} refused this message]\n{message}"
        )
        if not send_message(text, message_thread_id=thread, severity=severity, source=source):
            continue
        if i == 0:
            logger.info("Telegram message sent: %s", label)
        elif primary not in _REROUTE_REPORTED:
            _REROUTE_REPORTED.add(primary)
            logger.error(
                "Telegram topic %s refused a message; delivered via topic %s instead: %s",
                primary,
                thread,
                label,
            )
        else:
            logger.warning(
                "Telegram message re-routed from topic %s to %s: %s", primary, thread, label
            )
        return True
    logger.error("Telegram message NOT delivered on any route (tried topics %s): %s", routes, label)
    return False


def _format_fill_time(fill_time: str | None) -> str:
    """Render a trade's execution timestamp in US/Eastern for the alert.

    Falls back to "now" (ET) when ``fill_time`` is missing or unparseable.
    """
    if fill_time:
        try:
            parsed = datetime.fromisoformat(str(fill_time).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            parsed = parsed.astimezone(_ET)
        except ValueError:
            parsed = datetime.now(_ET)
    else:
        parsed = datetime.now(_ET)
    return parsed.strftime("%Y-%m-%d %H:%M:%S ET")


def _format_trade_message(
    action: str,
    ticker: str,
    shares: int,
    price: float,
    trigger: str,
    source: str,
    fill_time: str | None = None,
    realized_pnl: float | None = None,
    realized_return_pct: float | None = None,
    realized_alpha_pct: float | None = None,
    days_held: int | None = None,
) -> str:
    emoji = {"BUY": "\U0001f7e2", "SELL": "\U0001f534", "REDUCE": "\U0001f7e1"}.get(action, "⚪")
    lines = [
        f"{emoji} *{action} {ticker}*",
        f"Shares: {shares} @ ${price:.2f}",
        f"Time: {_format_fill_time(fill_time)}",
        f"Trigger: {trigger}",
        f"Source: {source}",
    ]
    # Realized P&L only applies to closing/reducing trades; an entry has no
    # prior fill to compare against, so realized_pnl stays None.
    if realized_pnl is not None:
        pct_str = f" ({realized_return_pct:+.1f}%)" if realized_return_pct is not None else ""
        lines.append(f"Realized P&L: ${realized_pnl:+,.2f}{pct_str}")
    if realized_alpha_pct is not None:
        held_str = f" | Held: {days_held}d" if days_held is not None else ""
        lines.append(f"Alpha vs SPY: {realized_alpha_pct:+.1f}%{held_str}")
    return "\n".join(lines)


def send_trade_alert(
    action: str,
    ticker: str,
    shares: int,
    price: float,
    trigger: str = "",
    source: str = "daemon",
    fill_time: str | None = None,
    realized_pnl: float | None = None,
    realized_return_pct: float | None = None,
    realized_alpha_pct: float | None = None,
    days_held: int | None = None,
) -> bool:
    """Send a Telegram push notification for a trade execution (``#trades`` topic)."""
    msg = _format_trade_message(
        action,
        ticker,
        shares,
        price,
        trigger,
        source,
        fill_time=fill_time,
        realized_pnl=realized_pnl,
        realized_return_pct=realized_return_pct,
        realized_alpha_pct=realized_alpha_pct,
        days_held=days_held,
    )
    return _send_routed(msg, severity="info", source=TRADE_FILL_SOURCE, label=f"{action} {ticker}")


def send_daemon_status(
    message: str,
    *,
    essential: bool = False,
    severity: str = "warning",
    source: str = SESSION_SUMMARY_SOURCE,
) -> bool:
    """Send a general status message (daemon start/stop, errors, IB events).

    Sends through ``krepis.telegram`` directly; flow-doctor is not a dependency
    of this package, so there is no daily cap in the path. ``essential=True``
    marks a message the operator acts on (the daily order book, a crash, a
    failed order): it is sent directly on every route in turn (ops-health, then
    the bare chat) instead of being dropped when the topic refuses it. A
    non-essential message is one attempt to the ops-health topic.

    Routing stays on the ops-health topic; ``severity`` is what the alert
    event records (the session summary is ``info`` when healthy, a failure
    keeps ``warning``).
    """
    if essential:
        label = message.split("\n", 1)[0].replace("*", "").strip()
        return _send_routed(
            message,
            severity=severity,
            source=source,
            label=label,
            route_severity="warning",
        )
    return bool(
        send_message(
            message,
            message_thread_id=_topic_thread_id("warning"),
            severity=severity,
            source=source,
        )
    )


def send_trading_notice(
    message: str,
    *,
    auto_fix: str,
    silent: bool = False,
    severity: str = "warning",
    source: str = MARKET_ALERT_SOURCE,
) -> bool:
    """Send a daily trading notice straight to the ``#trades`` topic.

    For the v2 market-open and market-close notices (alpha-engine-config-I12024):
    they carry exactly the footer their sender declares (``auto_fix``;
    ``INFORMATIONAL`` carries none). Routes, in order: the ``#trades`` topic,
    the ops-health topic, then the chat with no topic.

    ``silent`` sends without a phone push. ``severity`` is recorded on the
    alert event: a healthy OPEN/CLOSED notice is ``info``; one with a failed
    check keeps ``warning`` or above (alpha-engine-config-I14071).
    """
    routes = _routes("info")
    primary = routes[0]
    label = message.split("\n", 1)[0].replace("*", "").strip()
    for i, thread in enumerate(routes):
        if (
            send_message(
                message,
                message_thread_id=thread,
                auto_fix=auto_fix,
                severity=severity,
                source=source,
                disable_notification=True,
            )
            if silent
            else send_message(
                message,
                message_thread_id=thread,
                auto_fix=auto_fix,
                severity=severity,
                source=source,
            )
        ):
            if i:
                logger.warning(
                    "Trading notice re-routed from topic %s to %s: %s", primary, thread, label
                )
            return True
    logger.error("Trading notice NOT delivered on any route (tried topics %s): %s", routes, label)
    return False


def send_ops_alert(
    message: str,
    *,
    severity: str,
    source: str,
    dedup_key: str,
    dedup_window_min: int,
) -> Delivery:
    """Publish an operator alert through :func:`krepis.alerts.publish`.

    ``error`` and ``critical`` page the operator chat and go to SNS. Any other
    severity goes to SNS and the alert intake only: it is a record, not a page.

    :attr:`Delivery.DELIVERED` only when a channel confirmed THIS publish.
    :attr:`Delivery.HELD` when the dedup window or an operator mute held it,
    which is not a failure. :attr:`Delivery.FAILED` when it reached no channel or
    the publish raised; krepis records the dedup marker only after a confirmed
    delivery, so the caller's next attempt retries a failed alert.
    """
    from krepis import alerts

    page = severity.lower() in alerts.SEVERITY_PHONE_PUSH
    try:
        # krepis types `episode_attributes` as a bare `dict`; this call does not pass it.
        result = alerts.publish(  # pyright: ignore[reportUnknownMemberType]
            message,
            severity=severity,
            source=source,
            sns=True,
            telegram=page,
            destination=alerts.DESTINATION_OPERATOR_CHAT if page else None,
            dedup_key=dedup_key,
            dedup_window_min=dedup_window_min,
            # The caller retries; a total failure is returned and logged, not raised.
            raise_on_total_failure=False,
        )
    except Exception as exc:  # noqa: BLE001 -- a sender never raises (module docstring)
        logger.error("Ops alert NOT published (%s): %s: %s", source, type(exc).__name__, exc)
        return Delivery.FAILED
    if result.dedup_skipped or result.muted:
        logger.info("Ops alert held (%s, key=%s): already delivered or muted", source, dedup_key)
        return Delivery.HELD
    if not result.any_ok:
        logger.error("Ops alert NOT delivered on any channel (%s, key=%s)", source, dedup_key)
        return Delivery.FAILED
    logger.info("Ops alert delivered (%s, key=%s)", source, dedup_key)
    return Delivery.DELIVERED
