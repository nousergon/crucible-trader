"""A six-name `TargetBook` the order-book producer can write.

Shared by the order-book tests and the session watchdog's book-deadline tests,
which judge a book `crucible_trader.order_book.order_book_document` itself
built rather than a hand-written document.
"""

from __future__ import annotations

from crucible.slots.strategy import BookUniverse

from crucible_trader.construction import TargetBook


def target_book(trading_day: str = "2026-11-05") -> TargetBook:
    tickers = ("AAA", "BBB", "CCC", "DDD", "SPY", "$CASH")
    universe = BookUniverse(
        tickers=tickers, sectors=("t", "t", "f", "f", "idx", "cash"), benchmark_idx=4, cash_idx=5
    )
    return TargetBook(
        trading_day=trading_day,
        s_champion="s:arm:x",
        m_champion="m:arm:y",
        u_champion=None,
        universe=universe,
        weights={"AAA": 0.6, "BBB": 0.0, "CCC": 0.3, "DDD": 0.0, "SPY": 0.0, "$CASH": 0.1},
        turnover_one_way_ratio=0.5,
        cost_bps=3.0,
        portfolio_notional_usd=100_000.0,
        evidence={},
        metric={},
        session_inputs_key="k",
        alpha={"AAA": 0.02, "BBB": 0.01, "CCC": 0.015, "DDD": -0.01, "SPY": 0.0, "$CASH": 0.0},
        eligible={"AAA": True, "BBB": True, "CCC": True, "DDD": False, "SPY": False, "$CASH": True},
    )


def invalid_book_rows(
    rows: list[dict[str, object]],
) -> list[tuple[list[dict[str, object]], str]]:
    row = rows[0]
    return [
        ([], "invalid order book rows: List should have at least 1 item after validation, not 0"),
        ([row, row], "invalid order book rows: Value error, duplicate symbols"),
        *[
            (
                [{**row, "target_weight": weight}],
                "invalid order book row 0: fields do not match order_book.v1",
            )
            for weight in (float("nan"), float("inf"), float("-inf"))
        ],
    ]
