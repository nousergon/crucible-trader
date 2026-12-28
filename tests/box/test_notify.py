"""`crucible_trader.box.notify`: the three Telegram senders ported from the v1 executor notifier.

The expected strings below are literal output of the executor's own notifier
(`executor.notifier`, crucible-executor `main`, rendered locally with the
transport stubbed and no network), pasted rather than recomputed: the port must
produce the same bytes (alpha-engine-config-I14129).
"""

from __future__ import annotations

import logging
import re

import pytest

from crucible_trader.alert_delivery import Delivery
from crucible_trader.box import notify

Sent = list[tuple[str, dict[str, object]]]

TRADES, OPS = 11, 22


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("FLOW_DOCTOR_TELEGRAM_THREAD_CRITICAL", raising=False)
    for topic in ("CRITICAL", "OPS_HEALTH", "TRADES"):
        monkeypatch.delenv(f"TELEGRAM_TOPIC_{topic}", raising=False)
    monkeypatch.setenv("FLOW_DOCTOR_TELEGRAM_THREAD_TRADES", str(TRADES))
    monkeypatch.setenv("FLOW_DOCTOR_TELEGRAM_THREAD_OPS_HEALTH", str(OPS))
    monkeypatch.setattr(notify, "_REROUTE_REPORTED", set())
    monkeypatch.setattr(notify, "get_secret", lambda _name, **_kw: None)


def _transport(monkeypatch: pytest.MonkeyPatch, refuse: set[int | None] = frozenset()) -> Sent:  # type: ignore[assignment]
    sent: Sent = []

    def fake(text: str, **kwargs: object) -> bool:
        sent.append((text, kwargs))
        return kwargs.get("message_thread_id") not in refuse

    monkeypatch.setattr(notify, "send_message", fake)
    return sent


TRADE_CASES = [
    (
        dict(
            action="BUY",
            ticker="AAPL",
            shares=10,
            price=123.456,
            trigger="breakout",
            source="v2",
            fill_time="2026-11-20T14:35:07Z",
        ),
        "🟢 *BUY AAPL*\nShares: 10 @ $123.46\nTime: 2026-11-20 09:35:07 ET\nTrigger: "
        "breakout\nSource: v2",
    ),
    (
        dict(
            action="SELL",
            ticker="MSFT",
            shares=5,
            price=400.0,
            trigger="stop",
            source="v2",
            fill_time="2026-11-20T19:05:00",
            realized_pnl=-1234.5,
            realized_return_pct=-2.34,
            realized_alpha_pct=-1.26,
            days_held=12,
        ),
        "🔴 *SELL MSFT*\nShares: 5 @ $400.00\nTime: 2026-11-20 14:05:00 ET\nTrigger: "
        "stop\nSource: v2\n"
        "Realized P&L: $-1,234.50 (-2.3%)\nAlpha vs SPY: -1.3% | Held: 12d",
    ),
    (
        dict(
            action="REDUCE",
            ticker="NVDA",
            shares=3,
            price=99.5,
            fill_time="2026-07-06T13:30:00-04:00",
            realized_pnl=50.0,
        ),
        "🟡 *REDUCE NVDA*\nShares: 3 @ $99.50\nTime: 2026-07-06 13:30:00 ET\nTrigger: \nSource: "
        "daemon\n"
        "Realized P&L: $+50.00",
    ),
    (
        dict(
            action="COVER",
            ticker="XYZ",
            shares=1,
            price=1.0,
            fill_time="2026-01-15T15:00:00Z",
            realized_alpha_pct=3.0,
        ),
        "⚪ *COVER XYZ*\nShares: 1 @ $1.00\nTime: 2026-01-15 10:00:00 ET\nTrigger: \nSource: "
        "daemon\n"
        "Alpha vs SPY: +3.0%",
    ),
]


@pytest.mark.parametrize(("kwargs", "expected"), TRADE_CASES)
def test_trade_alert_text_is_the_executors(
    monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, object], expected: str
) -> None:
    sent = _transport(monkeypatch)
    assert notify.send_trade_alert(**kwargs) is True  # type: ignore[arg-type]
    assert sent == [
        (
            expected,
            {
                "message_thread_id": TRADES,
                "severity": "info",
                "source": "crucible-executor/trade-fill",
            },
        )
    ]


@pytest.mark.parametrize("fill_time", [None, "not a time"])
def test_a_missing_or_unparseable_fill_time_renders_now_in_eastern(
    monkeypatch: pytest.MonkeyPatch, fill_time: str | None
) -> None:
    sent = _transport(monkeypatch)
    notify.send_trade_alert("BUY", "AAPL", 1, 2.0, fill_time=fill_time)
    time_line = sent[0][0].split("\n")[2]
    assert time_line.startswith("Time: 20") and time_line.endswith(" ET")


def test_a_trade_alert_re_routes_in_the_executors_order(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sent = _transport(monkeypatch, refuse={TRADES, OPS})
    with caplog.at_level(logging.WARNING):
        assert notify.send_trade_alert(**TRADE_CASES[0][0]) is True  # type: ignore[arg-type]
    body = TRADE_CASES[0][1]
    note = f"[re-routed: Telegram topic {TRADES} refused this message]\n{body}"
    assert sent == [
        (
            body,
            {
                "message_thread_id": TRADES,
                "severity": "info",
                "source": "crucible-executor/trade-fill",
            },
        ),
        (
            note,
            {
                "message_thread_id": OPS,
                "severity": "info",
                "source": "crucible-executor/trade-fill",
            },
        ),
        (
            note,
            {
                "message_thread_id": None,
                "severity": "info",
                "source": "crucible-executor/trade-fill",
            },
        ),
    ]
    assert "delivered via topic None" in caplog.text


def test_the_second_re_route_of_a_refusing_topic_is_only_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _transport(monkeypatch, refuse={TRADES})
    with caplog.at_level(logging.WARNING):
        notify.send_trade_alert(**TRADE_CASES[0][0])  # type: ignore[arg-type]
        caplog.clear()
        notify.send_trade_alert(**TRADE_CASES[0][0])  # type: ignore[arg-type]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_a_message_no_route_accepts_is_not_delivered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sent = _transport(monkeypatch, refuse={TRADES, OPS, None})
    with caplog.at_level(logging.ERROR):
        assert notify.send_trade_alert(**TRADE_CASES[0][0]) is False  # type: ignore[arg-type]
    assert [kw["message_thread_id"] for _, kw in sent] == [TRADES, OPS, None]
    assert "NOT delivered on any route" in caplog.text


def test_essential_status_text_and_route_order(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _transport(monkeypatch, refuse={OPS})
    assert notify.send_daemon_status("*Order book written*\nline two", essential=True) is True
    assert sent == [
        (
            "*Order book written*\nline two",
            {
                "message_thread_id": OPS,
                "severity": "warning",
                "source": "crucible-executor/session-summary",
            },
        ),
        (
            f"[re-routed: Telegram topic {OPS} refused this message]\n*Order book written*\nline "
            "two",
            {
                "message_thread_id": None,
                "severity": "warning",
                "source": "crucible-executor/session-summary",
            },
        ),
    ]


def test_non_essential_status_is_one_attempt_to_ops_health(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _transport(monkeypatch, refuse={OPS})
    assert notify.send_daemon_status("plain status") is False
    assert sent == [
        (
            "plain status",
            {
                "message_thread_id": OPS,
                "severity": "warning",
                "source": "crucible-executor/session-summary",
            },
        )
    ]


def test_trading_notice_text_and_route_order(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _transport(monkeypatch, refuse={TRADES, OPS})
    assert notify.send_trading_notice("*Market open*\nall good", auto_fix="Not needed") is True
    assert sent == [
        (
            "*Market open*\nall good",
            {
                "message_thread_id": TRADES,
                "auto_fix": "Not needed",
                "severity": "warning",
                "source": "crucible-executor/v2-market-alert",
            },
        ),
        (
            "*Market open*\nall good",
            {
                "message_thread_id": OPS,
                "auto_fix": "Not needed",
                "severity": "warning",
                "source": "crucible-executor/v2-market-alert",
            },
        ),
        (
            "*Market open*\nall good",
            {
                "message_thread_id": None,
                "auto_fix": "Not needed",
                "severity": "warning",
                "source": "crucible-executor/v2-market-alert",
            },
        ),
    ]


def test_a_silent_trading_notice_is_sent_without_a_push(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _transport(monkeypatch)
    assert notify.send_trading_notice("m", auto_fix="x", silent=True) is True
    assert sent == [
        (
            "m",
            {
                "message_thread_id": TRADES,
                "auto_fix": "x",
                "severity": "warning",
                "source": "crucible-executor/v2-market-alert",
                "disable_notification": True,
            },
        )
    ]


def test_trading_notice_to_the_first_route_logs_nothing_and_a_total_failure_is_false(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _transport(monkeypatch)
    with caplog.at_level(logging.WARNING):
        assert notify.send_trading_notice("m", auto_fix="x") is True
    assert caplog.records == []
    _transport(monkeypatch, refuse={TRADES, OPS, None})
    with caplog.at_level(logging.ERROR):
        assert notify.send_trading_notice("m", auto_fix="x") is False
    assert "NOT delivered on any route" in caplog.text


def test_unset_or_malformed_topic_ids_fall_back_to_the_bare_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FLOW_DOCTOR_TELEGRAM_THREAD_TRADES", "not-a-number")
    monkeypatch.delenv("FLOW_DOCTOR_TELEGRAM_THREAD_OPS_HEALTH")
    sent = _transport(monkeypatch)
    assert notify.send_trading_notice("m", auto_fix="x") is True
    assert sent == [
        (
            "m",
            {
                "message_thread_id": None,
                "auto_fix": "x",
                "severity": "warning",
                "source": "crucible-executor/v2-market-alert",
            },
        )
    ]
    assert notify._topic_thread_id("no-such-severity") is None  # pyright: ignore[reportPrivateUsage]


def test_trade_fill_records_info_severity_and_source(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _transport(monkeypatch)
    assert notify.send_trade_alert("BUY", "AAPL", 1, 2.0) is True
    _, kwargs = sent[0]
    assert kwargs["severity"] == "info"
    assert kwargs["source"] == "crucible-executor/trade-fill"


def test_session_summary_records_info_severity_and_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from crucible_trader.box import trade_alert as alert
    from tests.box.test_trade_alert import NOW, _store

    sent = _transport(monkeypatch)
    outcome = alert.run_alerts(
        _store({"status": "ok"}),
        now=NOW,
        trade=lambda *_a, **_k: True,
        status=notify.send_daemon_status,
        state_dir=tmp_path,
    )
    assert outcome.delivered == 3 and not outcome.failed
    summary_calls = [kw for text, kw in sent if "orders filled" in text]
    assert len(summary_calls) == 1
    assert summary_calls[0]["severity"] == "info"
    assert summary_calls[0]["source"] == "crucible-executor/session-summary"


def test_market_open_close_records_info_severity_and_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from krepis.telegram import INFORMATIONAL

    from crucible_trader.box import market_alert as ma

    sent = _transport(monkeypatch)
    assert ma.send_market_notice("healthy", auto_fix=INFORMATIONAL) is True
    _, kwargs = sent[0]
    assert kwargs["severity"] == "info"
    assert kwargs["source"] == "crucible-executor/v2-market-alert"


def test_a_failure_notice_records_warning_or_above(monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible_trader.box import market_alert as ma

    sent = _transport(monkeypatch)
    assert ma.send_market_notice("failed", auto_fix="the watchdog restarts it") is True
    _, kwargs = sent[0]
    assert kwargs["severity"] in ("warning", "error", "critical")
    assert kwargs["source"] == "crucible-executor/v2-market-alert"


def test_the_topic_name_without_flow_doctor_wins_over_the_old_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flow-doctor is being retired: ``TELEGRAM_TOPIC_*`` is the name, and the
    executor's ``FLOW_DOCTOR_TELEGRAM_THREAD_*`` is read only when it is unset."""
    monkeypatch.setenv("TELEGRAM_TOPIC_TRADES", "33")
    monkeypatch.setenv("TELEGRAM_TOPIC_OPS_HEALTH", "  ")
    assert notify._topic_thread_id("info") == 33  # pyright: ignore[reportPrivateUsage]
    assert notify._topic_thread_id("warning") == OPS  # pyright: ignore[reportPrivateUsage]


def test_a_topic_no_variable_names_comes_from_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The box units set no topic variable: the store holds the ids under the
    executor's name, as it holds the bot token."""
    monkeypatch.delenv("FLOW_DOCTOR_TELEGRAM_THREAD_TRADES")
    asked: list[tuple[str, dict[str, object]]] = []

    def store(name: str, **kw: object) -> str | None:
        asked.append((name, kw))
        return "44" if name == "FLOW_DOCTOR_TELEGRAM_THREAD_TRADES" else None

    monkeypatch.setattr(notify, "get_secret", store)
    assert notify._topic_thread_id("info") == 44  # pyright: ignore[reportPrivateUsage]
    assert asked == [("FLOW_DOCTOR_TELEGRAM_THREAD_TRADES", {"required": False})]
    # A variable that is set is never overridden by the store.
    assert notify._topic_thread_id("warning") == OPS  # pyright: ignore[reportPrivateUsage]
    assert len(asked) == 1


def test_no_flow_doctor_import_and_no_new_secret_names() -> None:
    import pathlib

    text = pathlib.Path(notify.__file__).read_text(encoding="utf-8")
    assert "flow_doctor" not in text.replace("FLOW_DOCTOR_TELEGRAM_THREAD_", "")
    assert set(re.findall(r'"([A-Z_]+_)"', text)) == {
        "TELEGRAM_TOPIC_",
        "FLOW_DOCTOR_TELEGRAM_THREAD_",
    }
    assert set(re.findall(r'"(CRITICAL|OPS_HEALTH|TRADES)"', text)) == {
        "CRITICAL",
        "OPS_HEALTH",
        "TRADES",
    }
    assert not re.search(r"^\s*(from|import)\s+(boto3|flow_doctor|nousergon_lib)", text, re.M)


# --- send_ops_alert (alpha-engine-config-I16368) --------------------------------


def _publish(monkeypatch: pytest.MonkeyPatch, result: object) -> list[dict[str, object]]:
    from krepis import alerts

    calls: list[dict[str, object]] = []

    def fake(message: str, **kwargs: object) -> object:
        calls.append({"message": message, **kwargs})
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(alerts, "publish", fake)
    return calls


def _result(**kwargs: object) -> object:
    from krepis.alerts import ChannelResult, PublishResult

    sns = kwargs.pop("sns", False)
    return PublishResult(sns=ChannelResult(ok=bool(sns), detail="t"), **kwargs)  # type: ignore[arg-type]


OPS_ALERT = {"severity": "error", "source": "s", "dedup_key": "k", "dedup_window_min": 1440}


@pytest.mark.parametrize(("severity", "pages"), [("error", True), ("warning", False)])
def test_an_ops_alert_pages_only_at_error(
    monkeypatch: pytest.MonkeyPatch, severity: str, pages: bool
) -> None:
    calls = _publish(monkeypatch, _result(sns=True))
    delivery = notify.send_ops_alert("body", **{**OPS_ALERT, "severity": severity})  # type: ignore[arg-type]
    assert delivery is Delivery.DELIVERED
    (call,) = calls
    assert call["telegram"] is pages and call["sns"] is True
    assert call["destination"] == ("operator_chat" if pages else None)
    assert (call["severity"], call["source"], call["dedup_key"]) == (severity, "s", "k")
    assert call["dedup_window_min"] == 1440 and call["raise_on_total_failure"] is False


@pytest.mark.parametrize(
    ("result", "delivery", "level"),
    [
        ({"sns": False}, Delivery.FAILED, logging.ERROR),
        ({"dedup_skipped": True}, Delivery.HELD, logging.INFO),
        ({"muted": True}, Delivery.HELD, logging.INFO),
    ],
    ids=["no-channel", "dedup-held", "muted"],
)
def test_an_ops_alert_not_confirmed_by_this_publish_is_held_or_failed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    result: dict[str, object],
    delivery: Delivery,
    level: int,
) -> None:
    _publish(monkeypatch, _result(**result))
    with caplog.at_level(logging.INFO, logger=notify.__name__):
        assert notify.send_ops_alert("body", **OPS_ALERT) is delivery  # type: ignore[arg-type]
    assert [r.levelno for r in caplog.records] == [level]


def test_an_ops_alert_publish_that_raises_is_not_delivered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _publish(monkeypatch, RuntimeError("sns down"))
    assert notify.send_ops_alert("body", **OPS_ALERT) is Delivery.FAILED  # type: ignore[arg-type]
    assert "NOT published" in caplog.text and "RuntimeError" in caplog.text
