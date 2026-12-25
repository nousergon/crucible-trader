"""Build and check the session's pinned venv before the open (alpha-engine-config-I15808).

Run inside the venv ``scripts/trader_pinned.sh session_warmup`` builds, by the
executor box's ``alpha-engine-trader-warmup`` unit at 09:00 New York time.

**Why this exists.** Brian ruled on 2026-12-17 that the order book keeps being
built at the 09:30 open. So everything the 09:30 session needs before its book
is built at 09:30: the checkout sync and the trader environment
(``trader-provision.sh``), then a fresh venv from the pinned release wheel.
Until this module, a pin with no published wheel, a lock the wheel cannot
install beside, or a venv the session cannot import from showed only when the
session failed at the open. A 09:00 build runs the same script, so the same
failure fails the warm-up unit and pages through the trader's failure notifier
half an hour before the open.

**What the 09:30 session reuses.** Not the venv: ``trader_pinned.sh`` builds a
fresh one for every run, by design, and a venv kept from 09:00 could be the
wrong one if the pin or the checkout moved in between. It reuses what the build
downloads and compiles (uv's package cache, shared by every run as this user)
and the provisioned checkout environment, so its own build makes no package
download that the warm-up already made.

**What it never does.** It connects to nothing: no IB Gateway, no account read,
no store read or write (the pin and wheel are read by the script, before this
runs). It imports the daily units' modules and the broker SDK, and reads one file
the harness ships, and that is all. The gateway's port is checked by the
executor's own pre-open check.
"""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Sequence

from crucible.manifest import load_schema

from crucible_trader.broker_session import load_sdk

#: The modules the box's daily units run on the same pinned release: the 09:30
#: session (``trader_pinned.sh daily_session``), the shadow books, and the
#: 16:45 reconcile (``trader_reconcile.sh``, which runs ``commands``). The
#: reconcile builds its venv the same way, so a checkout that needs a newer
#: release than the pin fails here at 09:00, not at 16:45 (measured 2026-12-24:
#: the checkout read ``crucible.ledger_declarations``, which the pinned release
#: predates).
DAILY_MODULES = (
    "crucible_trader.daily_session",
    "crucible_trader.shadow_books_daily",
    "crucible_trader.commands",
)


def main(argv: Sequence[str] | None = None) -> int:
    """Import what the session imports; exit non-zero, naming the step, if one fails."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print(f"usage: session_warmup (takes no arguments); got {args!r}", file=sys.stderr)
        return 2
    step = "the session's modules"
    try:
        for module in DAILY_MODULES:
            step = f"the daily module {module}"
            importlib.import_module(module)
        step = "the broker SDK (the ib extra)"
        sdk = load_sdk()
        step = "the run-manifest schema the harness ships"
        load_schema()
    except Exception as exc:  # noqa: BLE001 - named and returned: the unit's exit pages it
        print(f"session warm-up: FAILED at {step}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    release = os.environ.get("CRUCIBLE_CODE_SHA", "unknown")[:12]
    version = getattr(sdk, "__version__", "unknown")
    print(f"session warm-up: ok; crucible release {release}, ib_async {version}")
    return 0


__all__ = ["main"]
