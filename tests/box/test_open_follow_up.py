"""The market-open notice's one follow-up once its failed book lines recover.

alpha-engine-config-I15808: on 2026-12-09 the 09:40 open said "❌ No order book"
and "❌ Entry/exit watch has written nothing yet"; the book landed at 09:54 with
one buy held for its trigger, and nothing said so."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from krepis.telegram import INFORMATIONAL

from crucible_trader.box import market_alert as m
from crucible_trader.box import release_alert as r
from tests.box.test_market_alert import (
    _S3,
    BOOK,
    DAY,
    OPEN_AT,
    PREDICTIONS,
    PUBLISHED,
    RUNNING,
    _notify,
    _Sent,
    _store,
)

TODAY = dt.date(2026, 11, 11)
NY = m._NEW_YORK  # pyright: ignore[reportPrivateUsage]
BOOK_KEY = f"trader/order_books/{DAY}.json"
WATCH_KEY = f"trader/entry_watch/{DAY}.json"
PRED_KEY = f"predictions/{DAY}.json"


def _at(hour: int, minute: int) -> dt.datetime:
    return dt.datetime(2026, 11, 11, hour, minute, tzinfo=NY).astimezone(dt.UTC)


def _iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _book(written: dt.datetime, actions: dict[str, int] | None = None) -> dict[str, Any]:
    """The producer's identity fields and the two the open reads."""
    return {
        **{k: BOOK[k] for k in ("schema_version", "trading_day", "session_date", "rows")},
        "written_at_utc": _iso(written),
        "summary": {"actions": {"enter": 1} if actions is None else actions},
    }


def _entry(symbol: str, status: str = "waiting", side: str = "buy", qty: int = 75) -> dict:
    return {"symbol": symbol, "side": side, "status": status, "quantity": qty}


def _watch(*entries: dict[str, Any], updated: dt.datetime | None = None) -> dict[str, Any]:
    return {
        "state": "watching",
        "updated_at_utc": _iso(updated or _at(9, 54)),
        "schedule": {
            "graduated_at": "2026-11-11T15:30:00-05:00",
            "expires_at": "2026-11-11T15:55:00-05:00",
        },
        "entries": list(entries),
    }


def _landed(written: dt.datetime | None = None, *entries: dict[str, Any]) -> dict[str, Any]:
    return {
        PRED_KEY: PREDICTIONS,
        BOOK_KEY: _book(written or _at(9, 54)),
        WATCH_KEY: _watch(*(entries or (_entry("ANET"),))),
    }


def _failed_open(tmp_path: Path) -> None:
    """The 09:40 open, sent with no book and no watch yet."""
    outcome, sent = _notify(
        "open",
        _store({PRED_KEY: PREDICTIONS}, modified={f"crucible/{PRED_KEY}": PUBLISHED}),
        tmp_path,
        now=OPEN_AT,
        session=RUNNING,
    )
    assert outcome.outcome == "sent"
    ((text, _),) = sent.calls
    assert f"⏳ No order book for {DAY} (watchdog page due at {m.BOOK_DUE_BY:%H:%M} ET)" in text


def _follow(tmp_path: Path, objects: dict[str, Any], now: dt.datetime, ok: bool = True):
    sent = _Sent(ok)
    return m.follow_up_open(_store(objects), now=now, send=sent, sent_dir=tmp_path), sent


def test_the_open_records_which_recheckable_lines_failed(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    record = json.loads((tmp_path / f"open-failed-{TODAY}.json").read_text())
    assert record == {"failed": ["book", "watch"]}


def test_a_healthy_open_leaves_no_record(tmp_path: Path) -> None:
    _notify("open", _store(_landed(_at(9, 32))), tmp_path, now=OPEN_AT, session=RUNNING)
    assert not (tmp_path / f"open-failed-{TODAY}.json").exists()
    out, sent = _follow(tmp_path, _landed(), _at(9, 55))
    assert out.outcome == "nothing_to_follow" and not sent.calls


def test_the_first_pass_that_sees_the_book_sends_once(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    out, sent = _follow(tmp_path, {PRED_KEY: PREDICTIONS}, _at(9, 45))
    assert out.outcome == "waiting" and "book" in out.reason and not sent.calls
    out, sent = _follow(tmp_path, _landed(), _at(9, 55))
    assert out.outcome == "sent" and not out.failed
    ((text, auto_fix),) = sent.calls
    assert auto_fix == INFORMATIONAL
    assert sent.kwargs[-1]["severity"] == "info"
    assert sent.kwargs[-1]["source"] == "crucible-executor/v2-market-alert"
    lines = text.splitlines()
    assert lines[0] == "*Market OPEN update, book LATE — v2 trading day 2026-11-11 (Wed)*"
    assert (
        "✅ Order book built 09:54 ET — 1 target change (1 enter), 1 order planned (0 sell, 1 buy)"
        " — LATE (24 min after the 09:30 open, due by 09:35 ET)" in lines
    )
    assert "✅ Entry/exit watch live — last write 09:54 ET" in lines
    assert (
        "✅ 1 order waiting on its trigger: BUY ANET 75 — graduated window from 15:30 ET, "
        "forced by 15:55 ET" in lines
    )
    assert "❌" not in text and "Impact" not in text
    # The next pass, and a restart (a fresh call on the same disk), are silent.
    out, sent = _follow(tmp_path, _landed(), _at(10, 0))
    assert out.outcome == "already_sent" and not sent.calls


def test_the_release_tick_drives_the_follow_up_once(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    send = _Sent()
    store = _store(_landed())
    out = r.tick(store, now=_at(9, 55), send=send, state_dir=tmp_path, follow_up_dir=tmp_path)
    assert out.follow_up.outcome == "sent" and not out.failed and len(send.calls) == 1
    out = r.tick(store, now=_at(10, 0), send=send, state_dir=tmp_path, follow_up_dir=tmp_path)
    assert out.follow_up.outcome == "already_sent" and len(send.calls) == 1


def test_an_on_time_book_is_not_late(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    _, sent = _follow(tmp_path, _landed(_at(9, 34)), _at(9, 55))
    ((text, _),) = sent.calls
    assert "LATE" not in text and "Order book built 09:34 ET" in text


def test_a_book_with_no_orders_says_nothing_waits(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    objects = _landed()
    objects[WATCH_KEY] = {**_watch(), "state": "complete"}
    objects[BOOK_KEY] = _book(_at(9, 54), {})
    _, sent = _follow(tmp_path, objects, _at(9, 55))
    ((text, _),) = sent.calls
    assert "✅ Order book built 09:54 ET — 0 target changes" in text
    assert "✅ Nothing waiting on a trigger" in text


def test_many_waiting_names_sent_ones_and_no_schedule(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    entries = [_entry(f"N{i:02d}", qty=10 + i) for i in range(12)]
    entries += [_entry("MU", side="sell", qty=33), _entry("SOLD", status="sent")]
    objects = _landed(_at(9, 54), *entries)
    del objects[WATCH_KEY]["schedule"]
    _, sent = _follow(tmp_path, objects, _at(9, 55))
    ((text, _),) = sent.calls
    assert "13 orders waiting on their triggers: BUY N00 10" in text
    assert "BUY N09 19, +3 more; 1 already sent" in text
    assert "forced by" not in text
    objects[WATCH_KEY]["entries"] = [_entry("SOLD", status="sent")]
    facts = m.gather_store(_store(objects), now=_at(9, 55))
    assert m._waiting_check(facts).text == "Nothing waiting on a trigger; 1 already sent"  # pyright: ignore[reportPrivateUsage]


def test_a_book_without_a_write_time_is_not_called_late() -> None:
    objects = _landed()
    objects[BOOK_KEY]["written_at_utc"] = None
    facts = m.gather_store(_store(objects), now=_at(9, 55))
    assert "LATE" not in m.render_open_update(facts)


@pytest.mark.parametrize("key", [WATCH_KEY, BOOK_KEY])
def test_an_unreadable_document_waits(tmp_path: Path, key: str) -> None:
    _failed_open(tmp_path)
    objects = {f"crucible/{k}": v for k, v in _landed().items()}
    store = m.Store(_S3(objects, denied=[f"crucible/{key}"]), "bucket", "crucible")
    sent = _Sent()
    out = m.follow_up_open(store, now=_at(9, 55), send=sent, sent_dir=tmp_path)
    assert out.outcome == "waiting" and "InternalError" in out.reason and not sent.calls


def test_never_recovering_sends_nothing(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    for minute in (45, 50, 55):
        out, sent = _follow(tmp_path, {PRED_KEY: PREDICTIONS}, _at(15, minute))
        assert out.outcome == "waiting" and not out.failed and not sent.calls


def test_an_undelivered_follow_up_is_retried(tmp_path: Path) -> None:
    _failed_open(tmp_path)
    out, _ = _follow(tmp_path, _landed(), _at(9, 55), ok=False)
    assert out.failed and not (tmp_path / f"open-update-{TODAY}").exists()
    out, sent = _follow(tmp_path, _landed(), _at(10, 0))
    assert out.outcome == "sent" and len(sent.calls) == 1


@pytest.mark.parametrize("body", ["{not json", "[]", '{"failed": []}', '{"failed": "book"}'])
def test_an_unreadable_record_fails_and_sends_nothing(tmp_path: Path, body: str) -> None:
    (tmp_path / f"open-failed-{TODAY}.json").write_text(body)
    out, sent = _follow(tmp_path, _landed(), _at(9, 55))
    assert out.failed and not sent.calls


def test_a_holiday_sends_nothing(tmp_path: Path) -> None:
    thanksgiving = dt.datetime(2026, 11, 26, 15, 0, tzinfo=dt.UTC)
    out, sent = _follow(tmp_path, _landed(), thanksgiving)
    assert out.outcome == "not_a_trading_day" and not sent.calls


def test_a_raising_follow_up_never_holds_back_a_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> m.Outcome:
        raise OSError("disk full")

    monkeypatch.setattr(r, "follow_up_open", boom)
    released = {
        "symbol": "ANET",
        "side": "buy",
        "quantity": 75,
        "status": "sent",
        "released_at_utc": _iso(_at(10, 11)),
        "trigger": "time_expiry",
        "order_key": f"crucible-trader|{DAY}|ANET",
    }
    store = _store({WATCH_KEY: {"session_date": TODAY.isoformat(), "entries": [released]}})
    send = _Sent()
    out = r.tick(store, now=_at(10, 15), send=send, state_dir=tmp_path, follow_up_dir=tmp_path)
    assert out.sent == 1 and out.failed and "raised OSError" in out.follow_up.reason
