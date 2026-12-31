"""The daily strategy-expectancy document (`alpha-engine-config-I15418`). All
figures are synthetic."""

from __future__ import annotations

import datetime as dt
import json
import math
import pathlib

import pytest
from crucible.runner import RunContext
from crucible.store import LocalStore, PointerConflictError

from crucible_trader import strategy_expectancy as se
from crucible_trader.exception_record import PAPER_FUND_TENANT
from crucible_trader.ledger import ledger_reconciliation_key

DAY = "2026-12-04"
NOW = "2026-12-04T21:00:00Z"


def ctx_for(store: LocalStore) -> RunContext:
    return RunContext(
        run_id="01JG0000000000000000000000",
        job="trader.reconcile",
        trading_day=dt.date.fromisoformat(DAY),
        calendar_date=dt.date.fromisoformat(DAY),
        store=store,
        seed=0,
        started=dt.datetime(2026, 12, 4, 21, 0, tzinfo=dt.UTC),
    )


@pytest.fixture
def store(tmp_path: pathlib.Path) -> LocalStore:
    return LocalStore(tmp_path)


DAYS = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
SPY = {"2026-12-01": 100.0, "2026-12-02": 101.0, "2026-12-03": 100.0, "2026-12-04": 102.0}
AAA = {"2026-12-01": 10.0, "2026-12-02": 10.5, "2026-12-03": 10.4, "2026-12-04": 10.9}


def seed_ledger(store: LocalStore, days: list[str] = DAYS) -> None:
    for d in days:
        store.put_bytes(
            ledger_reconciliation_key(PAPER_FUND_TENANT, d),
            json.dumps({"ledger_cash_cents": 500_000, "ledger_positions": {"AAA": 1000}}).encode(),
        )


def closes(day, tickers):
    table = {"SPY": SPY, "AAA": AAA}
    return {t: table[t][day] for t in tickers if t in table and day in table[t]}


class TestStatistics:
    def test_ratio_matches_the_definition(self):
        xs = [0.01, -0.005, 0.02, 0.0]
        mean = sum(xs) / 4
        sd = math.sqrt(sum((x - mean) ** 2 for x in xs) / 3)
        assert se.annualised_ratio(xs) == pytest.approx(mean / sd * math.sqrt(252))

    def test_undefined_cases_are_none(self):
        assert se.annualised_ratio([0.01]) is None
        assert se.annualised_ratio([0.01, 0.01, 0.01]) is None
        assert se.bootstrap_ci([0.01]) is None
        # every resample of a flat series has zero spread, so no draw is defined
        assert se.bootstrap_ci([0.01, 0.01, 0.01]) is None

    def test_the_interval_is_deterministic_and_brackets_a_clear_edge(self):
        xs = [0.01 + (0.002 if i % 2 else -0.002) for i in range(60)]
        lo, hi = se.bootstrap_ci(xs) or (0.0, 0.0)
        assert (lo, hi) == se.bootstrap_ci(xs)
        assert 0 < lo < se.annualised_ratio(xs) < hi


class TestBuild:
    def test_alpha_ir_sharpe_and_sample_sizes(self):
        navs = {d: 5_000_00 + round(1000 * AAA[d] * 100) for d in DAYS}
        doc = se.build_expectancy(navs, SPY, tenant="t", day=DAY)
        nav = [navs[d] for d in DAYS]
        port = [b / a - 1 for a, b in zip(nav, nav[1:], strict=False)]
        spy = [SPY[b] / SPY[a] - 1 for a, b in zip(DAYS, DAYS[1:], strict=False)]
        assert doc["status"] == "ok"
        assert doc["n_days"] == doc["alpha_n"] == 3
        assert doc["n_adequate"] is False
        assert doc["sizing_input"] is False
        assert doc["window"] == {"first_day": DAYS[0], "last_day": DAYS[-1]}
        assert doc["portfolio_return"] == pytest.approx(nav[-1] / nav[0] - 1, abs=1e-6)
        assert doc["alpha"] == pytest.approx(nav[-1] / nav[0] - SPY[DAY] / SPY[DAYS[0]], abs=1e-6)
        assert doc["sharpe"]["n"] == 3  # type: ignore[index]
        assert doc["sharpe"]["value"] == pytest.approx(se.annualised_ratio(port), abs=1e-4)  # type: ignore[index]
        ir = doc["information_ratio"]
        assert ir["value"] == pytest.approx(  # type: ignore[index]
            se.annualised_ratio([p - s for p, s in zip(port, spy, strict=True)]), abs=1e-4
        )
        assert ir["n"] == 3  # type: ignore[index]
        assert ir["ci_lower"] == ir["ci_95"][0]  # type: ignore[index]

    def test_too_few_days_is_stated_not_estimated(self):
        doc = se.build_expectancy({DAYS[0]: 100}, SPY, tenant="t", day=DAY)
        assert doc["status"] == "insufficient_data"
        assert doc["alpha"] is None
        assert doc["information_ratio"]["ci_lower"] is None  # type: ignore[index]

    def test_unmarkable_days_are_listed_and_the_return_chains_across_them(self):
        navs: dict[str, int | None] = {DAYS[0]: 100, DAYS[1]: None, DAYS[2]: 110, DAYS[3]: 121}
        spy: dict[str, float | None] = {**SPY, DAYS[3]: None}
        doc = se.build_expectancy(navs, spy, tenant="t", day=DAY)
        assert doc["excluded_days"] == [
            {"day": DAYS[1], "reason": "NAV not markable"},
            {"day": DAYS[3], "reason": "no SPY close"},
        ]
        assert doc["n_days"] == 1
        assert doc["portfolio_return"] == pytest.approx(0.1)

    def test_days_after_the_run_day_are_ignored(self):
        navs: dict[str, int | None] = {DAYS[0]: 100, DAYS[1]: 101, DAYS[2]: 102}
        assert se.build_expectancy(navs, SPY, tenant="t", day=DAYS[1])["n_days"] == 1

    def test_a_year_of_days_is_adequate(self):
        navs: dict[str, int | None] = {}
        spy: dict[str, float | None] = {}
        d0 = dt.date(2026, 1, 1)
        for i in range(130):
            d = (d0 + dt.timedelta(days=i)).isoformat()
            navs[d] = round(1_000_000 * (1.0004 + 0.0003 * (-1) ** i) ** i)
            spy[d] = 100 * (1.0002 + 0.0004 * (-1) ** i) ** i
        doc = se.build_expectancy(navs, spy, tenant="t", day=max(navs))
        assert doc["n_days"] == 129
        assert doc["n_adequate"] is True


class TestMarkAndFile:
    def test_navs_are_cash_plus_shares_at_the_close(self, store):
        seed_ledger(store)
        navs, spy = se.mark_navs(store, PAPER_FUND_TENANT, DAY, closes)
        assert navs["2026-12-01"] == 500_000 + 1000 * 1000
        assert navs[DAY] == 500_000 + 1000 * 1090
        assert spy == SPY

    def test_a_held_name_without_a_close_leaves_the_nav_unmarked(self, store):
        seed_ledger(store)
        navs, _ = se.mark_navs(store, PAPER_FUND_TENANT, DAY, lambda d, t: {"SPY": 1.0})
        assert set(navs.values()) == {None}

    def test_the_views_directory_and_later_days_are_skipped(self, store):
        seed_ledger(store, DAYS[:2])
        store.put_bytes(
            f"trader/ledger/reconciliation/{PAPER_FUND_TENANT}/views/{DAYS[0]}.json", b"{}"
        )
        navs, _ = se.mark_navs(store, PAPER_FUND_TENANT, DAYS[0], closes)
        assert list(navs) == [DAYS[0]]

    def test_files_once_with_a_metric_and_never_rewrites(self, store):
        seed_ledger(store)
        ctx = ctx_for(store)
        doc = se.file_strategy_expectancy(ctx, day=DAY, now=NOW, closes=closes)
        assert doc is not None
        key = se.expectancy_key(PAPER_FUND_TENANT, DAY)
        stored = json.loads(store.get_bytes(key).decode())
        assert stored["schema_version"] == "strategy_expectancy.v1"
        assert stored["n_days"] == 3
        assert ctx.metrics[-1]["name"] == se.EXPECTANCY_METRIC
        assert ctx.metrics[-1]["status"] == "OK"  # under the floor is stated, not paged
        assert se.file_strategy_expectancy(ctx, day=DAY, now=NOW, closes=closes) is None

    def test_a_failure_is_a_metric_not_a_raise(self, store):
        ctx = ctx_for(store)

        def boom(_d, _t):
            raise RuntimeError("panel down")

        store.put_bytes(
            ledger_reconciliation_key(PAPER_FUND_TENANT, DAY),
            json.dumps({"ledger_cash_cents": 1, "ledger_positions": {}}).encode(),
        )
        assert se.file_strategy_expectancy(ctx, day=DAY, now=NOW, closes=boom) is None
        assert ctx.metrics[-1]["status"] == "FAIL"

    def test_a_concurrent_filing_and_a_dead_metric_sink_are_swallowed(self, store):
        class Racing:
            def __init__(self) -> None:
                self.store = store

            def record_output_cas(self, *_a, **_k):
                raise PointerConflictError("raced")

            def record_metric(self, _m):
                raise RuntimeError("metrics down")

        seed_ledger(store)
        assert se.file_strategy_expectancy(Racing(), day=DAY, now=NOW, closes=closes) is None
        assert se.file_strategy_expectancy(Racing(), day="bad", now=NOW, closes=closes) is None

    def test_key_validation(self):
        with pytest.raises(ValueError):
            se.expectancy_key("a/b", DAY)
        with pytest.raises(ValueError):
            se.expectancy_key("t", "not-a-day")
