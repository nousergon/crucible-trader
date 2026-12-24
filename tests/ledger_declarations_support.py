"""Seed the trader's ledger declarations into a test store (`crucible.ledger_declarations`)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from crucible.keys import strategy_ledger_key
from crucible.ledger_declarations import (
    DIVIDEND_ENTITLEMENTS,
    DIVIDEND_WAIVERS,
    EARLY_DIVIDEND_CREDITS,
)
from crucible.store import Store


def seed_declarations(
    store: Store,
    *,
    entitlements: Sequence[Mapping[str, object]] = (),
    waivers: Sequence[Mapping[str, object]] = (),
    early_credits: Sequence[Mapping[str, object]] = (),
) -> None:
    """Write all three declarations, empty unless given, as the strategy tree publishes them."""
    for name, list_key, entries in (
        (DIVIDEND_ENTITLEMENTS, "entitlements", entitlements),
        (DIVIDEND_WAIVERS, "waivers", waivers),
        (EARLY_DIVIDEND_CREDITS, "early_credits", early_credits),
    ):
        key = strategy_ledger_key(name)
        document = {"schema_version": 1, list_key: [dict(e) for e in entries]}
        store.put_bytes(key, json.dumps(document).encode())
