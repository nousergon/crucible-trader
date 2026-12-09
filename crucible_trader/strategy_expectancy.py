"""The daily strategy-expectancy document: live alpha vs SPY, IR and Sharpe of the
traded v2 book (`alpha-engine-config-I15418`, Brian's ruling C on
`alpha-engine-config-I15338`).

**Report only.** Nothing on the sizing side reads this document. The v1 rule it
would feed (`expectancy_derisk_gate`) is decided later (re-exam 2026-12-28).

**Definitions (v1's, as the fleet's perf tracker and risk-ratio CI state them).**
Daily return = NAV_t / NAV_{t-1} - 1 over consecutive ledger days. Alpha = the
chained portfolio return minus the chained SPY return over the same days. Sharpe
= sample-stdev annualised mean / stdev x sqrt(252), risk-free 0. Information
ratio = the same on the daily (portfolio - SPY) series. The IR's 95% interval is
a moving-block bootstrap (block 5, 2000 resamples, seed 976, percentile 2.5 /
97.5), the construction of ``analysis.risk_ratio_ci``; ``ci_lower`` is its lower
bound. Every figure carries its sample size, and ``n_adequate`` is False below
the 126-day floor.

**NAV basis.** Ledger cash plus ledger shares at the settled close, per ledger
reconciliation day. Dividend receivables and interest accruals are not marked,
and the paper fund has no external flow (the statement refuses a close that
carries one). SPY is its settled PRICE return, as in the monthly statement. A
day whose NAV cannot be marked (a held name with no close) or whose SPY close is
missing is listed under ``excluded_days``; the return chains across it.

**Failure isolation.** :func:`file_strategy_expectancy` NEVER raises; it reports
through one MetricRecord (:data:`EXPECTANCY_METRIC`). A day's document is
created once and never rewritten.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import random
from collections.abc import Mapping, Sequence
from typing import Any, cast

from crucible.store import ETAG_ABSENT, PointerConflictError, Store

from crucible_trader.benchmark_closes import with_benchmark_closes
from crucible_trader.exception_record import PAPER_FUND_TENANT
from crucible_trader.ledger import LEDGER_RECONCILIATION_PREFIX
from crucible_trader.month_end_close import CloseSource, panel_close_source

EXPECTANCY_PREFIX = "trader/ledger/expectancy/"
EXPECTANCY_SCHEMA_VERSION = "strategy_expectancy.v1"
EXPECTANCY_METRIC = "strategy_expectancy"
BENCHMARK = "SPY"
TRADING_DAYS_PER_YEAR = 252
SAMPLE_FLOOR = 126
BLOCK_LEN = 5
N_BOOTSTRAP = 2000
SEED = 976

NAV_BASIS = (
    "ledger cash + ledger shares at the settled close; receivables and accruals not marked; "
    "no external flow (paper fund)"
)
BENCHMARK_BASIS = "SPY settled-close price return"
DEFINITIONS = {
    "daily_return": "NAV_t / NAV_{t-1} - 1 over consecutive ledger days",
    "alpha": "chained portfolio return - chained SPY return over the same days",
    "sharpe": f"mean / sample stdev of daily returns x sqrt({TRADING_DAYS_PER_YEAR}), risk-free 0",
    "information_ratio": "the same on the daily (portfolio - SPY) return series",
    "ci_95": f"moving-block bootstrap, block {BLOCK_LEN}, {N_BOOTSTRAP} resamples, seed {SEED}",
}


def expectancy_key(tenant: str, day: str) -> str:
    dt.date.fromisoformat(day)
    if not tenant or "/" in tenant:
        raise ValueError(f"bad tenant {tenant!r}")
    return f"{EXPECTANCY_PREFIX}{tenant}/{day}.json"


def annualised_ratio(xs: Sequence[float]) -> float | None:
    """Annualised mean / sample stdev; ``None`` below two points or at zero spread."""
    n = len(xs)
    if n < 2:
        return None
    mean = math.fsum(xs) / n
    var = math.fsum((x - mean) ** 2 for x in xs) / (n - 1)
    if var <= 0.0 or not math.isfinite(var):
        return None
    return mean / math.sqrt(var) * math.sqrt(TRADING_DAYS_PER_YEAR)


def bootstrap_ci(xs: Sequence[float]) -> tuple[float, float] | None:
    """95% moving-block bootstrap interval of :func:`annualised_ratio`."""
    n = len(xs)
    if n < 2:
        return None
    rng, block = random.Random(SEED), min(BLOCK_LEN, n)
    n_blocks, draws = math.ceil(n / block), list[float]()
    for _ in range(N_BOOTSTRAP):
        sample: list[float] = []
        for _b in range(n_blocks):
            start = rng.randint(0, n - block)
            sample.extend(xs[start : start + block])
        value = annualised_ratio(sample[:n])
        if value is not None and math.isfinite(value):
            draws.append(value)
    if len(draws) < 2:
        return None
    draws.sort()

    def pct(q: float) -> float:
        pos = q * (len(draws) - 1)
        lo = math.floor(pos)
        hi = min(lo + 1, len(draws) - 1)
        return draws[lo] + (draws[hi] - draws[lo]) * (pos - lo)

    return pct(0.025), pct(0.975)


def _chain(xs: Sequence[float]) -> float:
    total = 1.0
    for x in xs:
        total *= 1.0 + x
    return total - 1.0


def _r(value: float | None, places: int = 6) -> float | None:
    return None if value is None or not math.isfinite(value) else round(value, places)


def build_expectancy(
    navs: Mapping[str, int | None],
    spy: Mapping[str, float | None],
    *,
    tenant: str,
    day: str,
) -> dict[str, object]:
    """The document of ``tenant`` as of ``day``. ``navs`` is the marked NAV in
    cents per ledger day (``None`` where it could not be marked), ``spy`` the
    SPY settled close per day."""
    excluded: list[dict[str, str]] = []
    usable: list[str] = []
    for d in sorted(x for x in navs if x <= day):
        nav, close = navs[d], spy.get(d)
        if nav is None or nav <= 0:
            excluded.append({"day": d, "reason": "NAV not markable"})
        elif close is None or close <= 0:
            excluded.append({"day": d, "reason": "no SPY close"})
        else:
            usable.append(d)
    port: list[float] = []
    bench: list[float] = []
    for prev, cur in zip(usable, usable[1:], strict=False):
        p0, p1 = cast("int", navs[prev]), cast("int", navs[cur])
        b0, b1 = cast("float", spy[prev]), cast("float", spy[cur])
        port.append(p1 / p0 - 1.0)
        bench.append(b1 / b0 - 1.0)
    active = [p - b for p, b in zip(port, bench, strict=True)]
    n = len(port)
    ok = n >= 2
    ir = annualised_ratio(active)
    ci = bootstrap_ci(active) if ok else None
    return {
        "schema_version": EXPECTANCY_SCHEMA_VERSION,
        "tenant": tenant,
        "trading_day": day,
        "status": "ok" if ok else "insufficient_data",
        "sizing_input": False,
        "n_days": n,
        "sample_floor": SAMPLE_FLOOR,
        "n_adequate": n >= SAMPLE_FLOOR,
        "window": {
            "first_day": usable[0] if usable else None,
            "last_day": usable[-1] if usable else None,
        },
        "portfolio_return": _r(_chain(port)) if n else None,
        "spy_return": _r(_chain(bench)) if n else None,
        "alpha": _r(_chain(port) - _chain(bench)) if n else None,
        "alpha_n": n,
        "sharpe": {"value": _r(annualised_ratio(port), 4), "n": n},
        "information_ratio": {
            "value": _r(ir, 4),
            "n": n,
            "ci_95": [_r(ci[0], 4), _r(ci[1], 4)] if ci else None,
            "ci_lower": _r(ci[0], 4) if ci else None,
        },
        "excluded_days": excluded,
        "nav_basis": NAV_BASIS,
        "benchmark_basis": BENCHMARK_BASIS,
        "definitions": DEFINITIONS,
    }


def mark_navs(
    store: Store, tenant: str, day: str, closes: CloseSource
) -> tuple[dict[str, int | None], dict[str, float | None]]:
    """NAV cents per ledger reconciliation day up to ``day``, and SPY closes."""
    prefix = f"{LEDGER_RECONCILIATION_PREFIX}{tenant}/"
    navs: dict[str, int | None] = {}
    spy: dict[str, float | None] = {}
    for key in sorted(store.list_keys(prefix)):
        stem = key[len(prefix) :]
        if "/" in stem or not stem.endswith(".json") or stem[: -len(".json")] > day:
            continue
        d = stem[: -len(".json")]
        view = cast("Mapping[str, Any]", json.loads(store.get_bytes(key).decode("utf-8")))  # pyright: ignore[reportExplicitAny]
        cash = view.get("ledger_cash_cents")
        positions = cast("Mapping[str, int]", view.get("ledger_positions") or {})
        held = sorted(t for t, q in positions.items() if q)
        px = closes(d, [BENCHMARK, *held])
        spy[d] = px.get(BENCHMARK)
        if not isinstance(cash, int) or any(t not in px for t in held):
            navs[d] = None
        else:
            navs[d] = cash + sum(round(positions[t] * px[t] * 100) for t in held)
    return navs, spy


def file_strategy_expectancy(
    ctx: Any,  # pyright: ignore[reportExplicitAny]  # crucible.runner.RunContext
    *,
    day: str,
    now: str,
    tenant: str = PAPER_FUND_TENANT,
    closes: CloseSource | None = None,
) -> dict[str, object] | None:
    """File ``day``'s document unless it exists. NEVER raises; returns it or ``None``."""
    key: str | None = None
    try:
        key = expectancy_key(tenant, day)
        store = ctx.store
        if store.exists(key):
            return None
        source = with_benchmark_closes(store, closes or panel_close_source(store))
        navs, spy = mark_navs(store, tenant, day, source)
        document = build_expectancy(navs, spy, tenant=tenant, day=day)
        payload = json.dumps(document, indent=2, sort_keys=True).encode("utf-8")
        try:
            ctx.record_output_cas(key, ETAG_ABSENT, payload, EXPECTANCY_SCHEMA_VERSION)
        except PointerConflictError:
            return None
    except Exception as exc:  # noqa: BLE001 - must never change what the job decides or pages
        _metric(ctx, now, key, "FAIL", None, f"expectancy NOT filed: {type(exc).__name__}: {exc}")
        return None
    ir = cast("Mapping[str, object]", document["information_ratio"])
    _metric(
        ctx,
        now,
        key,
        "OK",  # filed; the sample floor is stated on the document, not paged
        cast("float | None", document["alpha"]),
        f"{day}: alpha {document['alpha']} IR {ir['value']} (ci_lower {ir['ci_lower']}) "
        f"Sharpe {cast('Mapping[str, object]', document['sharpe'])['value']} "
        f"n={document['n_days']}/{SAMPLE_FLOOR}",
    )
    return document


def _metric(
    ctx: Any,  # pyright: ignore[reportExplicitAny]
    now: str,
    key: str | None,
    status: str,
    value: float | None,
    reason: str,
) -> None:
    try:
        ctx.record_metric(
            {
                "name": EXPECTANCY_METRIC,
                "module": "crucible_trader.strategy_expectancy",
                "metric_type": "operational",
                "value": value,
                "unit": "ratio" if value is not None else None,
                "n_floor": SAMPLE_FLOOR,
                "status": status,
                "status_reason": reason[:400],
                "source_path": key or EXPECTANCY_PREFIX,
                "last_updated_utc": now,
            }
        )
    except Exception:  # noqa: BLE001, S110 - a metric must not raise into the trader either
        pass


__all__ = [
    "EXPECTANCY_METRIC",
    "EXPECTANCY_PREFIX",
    "EXPECTANCY_SCHEMA_VERSION",
    "annualised_ratio",
    "bootstrap_ci",
    "build_expectancy",
    "expectancy_key",
    "file_strategy_expectancy",
    "mark_navs",
]
