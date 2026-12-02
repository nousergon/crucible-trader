"""Keep the box alerts' own-disk markers out of the real home directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from crucible_trader.box import trade_alert


@pytest.fixture(autouse=True)
def _trade_alert_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trade_alert, "STATE_DIR", tmp_path / "trade-alert-state")
