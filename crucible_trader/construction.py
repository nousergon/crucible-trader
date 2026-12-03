"""The trader's book, constructed by the grade's own engine on the grade's own inputs.

`alpha-engine-config-I10654`; plan §10.6 row 2: *"One portfolio-construction
engine shared by grading and trading (`crucible.portfolio`) ... The S-slot grade
and the trader call the same function on the same inputs."*

**The function** is `crucible.slots.strategy.construct_book` — the one route by
which the S grade builds a book. **The inputs** are resolved by
`crucible.slots.inputs.resolve_strategy_sessions`, the function
`crucible.slots.strategy.grade` itself resolves every arm's inputs with: the
`session_inputs.v1` document `experiment.run --slot s` recorded for the S
champion on the decision day (the M champion's predictions as alpha, the U
champion's cut as eligibility, the stance caps), the price panel compiled for
that day, the book universe, and the day's `dollar_volume_20d_raw` as ADV.
Nothing in this module sizes, prices a trade,
estimates a covariance or joins an input. A second implementation of any of
those here would make the traded book and the graded book two different
objects, which is the failure this module exists to remove.

**It refuses to construct with no attested champion.** The S champion is read
through `crucible_trader.contract.read_slot_champion`, which calls the harness's
`read_champion` — absent is :class:`ContractUnavailable` (hold), a failed
producing run or an attestation that is not `PASS` is :class:`ContractRefusal`
(page now). The M champion is read the same way, and the recorded session must
name that attested M champion's predictions as its alpha and the current U
champion's cut (or its recorded absence) as its eligibility — a session
recorded under a champion that has since been demoted is refused, not traded.

**A ruled M bench is accepted as the session's alpha source, and only as
ruled** (`alpha-engine-config-I12024`, Brian's ruling of 2026-10-18: the M slot
temporarily benched at zero weight, a cutover mechanic). While `slots/m/bench.json`
covers the session, the harness records the bench key as the session's alpha
source and a ZERO vector as its alpha (`crucible.slots.strategy.resolve_session`).
The trader accepts that session only while the bench it reads now covers the
day, names the attested M champion, and the recorded alpha is exactly zero —
and it REFUSES a session recorded on the champion's forecast for a day the
bench covers, which would size on a forecast the ruling benched. The bench
read is `crucible.bench.active_bench`, the harness's own reader; its identity
(key and digest) is carried on the :class:`TargetBook` into the served-day
evidence, where a new bench restarts the count.

**A participation-aware cost model handed no ADV RAISES** inside the engine
(`alpha-engine-config-I10503`). That raise propagates: no ADV at trade time is a
refusal to size, never a cheaper charge.

**A held name the M champion stopped pricing is EXITED, not refused**
(`alpha-engine-config-I10754`, crucible-PR298). The book held into the session
is handed to the resolver as ``held_tickers`` (its non-zero, non-sentinel
names); each enters the universe ineligible with alpha 0, so the engine's
ineligibility pin sells it and the recipe's cost model charges the sale — the
same book the settled grade walk constructs for that day. A held name the price
panel has no return for raises `MissingArtifactError` in the resolver (a hold:
an exit with no price is not a fillable trade).

**The minimum hold's clock is passed to the engine** (`alpha-engine-config-I12024`;
crucible-PR499's ``held_sessions``). With `PortfolioParams.min_hold_days` set,
the engine REFUSES a held book that arrives without each held name's age, so
:func:`construct_target_book` hands `construct_book` an age for every name the
book holds: the count the session derived from its own order books, and for a
held name those books never show holding (an inherited position, an exit that
did not fill, a run cut by a missing book) the minimum hold itself -- aged out,
because the hold protects a name the BOOK entered, and nothing in the record
says the book entered that one. :func:`held_sessions_kwargs` passes the clock
only to an engine that accepts it: the box runs the release wheel
`trader/release_pin` names, which may predate it, and an unexpected keyword
would fail every session.

**What this returns** is the target book and the `portfolio_construction.v1`
evidence the engine produced beside it, plus that evidence as a `MetricRecord`
(`crucible.portfolio.portfolio_metric_record`) — the record the grading
manifest carries, so "the grade and the trade used the same engine and cost
model" is a document comparison.

The decision is taken at the decision day's close over that day's panel and is
held through the next session; its realized return does not exist yet and is
left NaN by the resolver, never zero. Only the weights and the engine's charge
are read off it.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import inspect
import json
import math
from collections.abc import Callable, Collection, Mapping
from typing import Any, cast

import numpy as np
from crucible.bench import SlotBenchError, active_bench
from crucible.documents import load_store_document
from crucible.keys import (
    arm_predictions_key,
    champion_key,
    shadow_key,
    slot_bench_key,
    universe_members_key,
)
from crucible.models import TraderEvidenceBench
from crucible.portfolio import PortfolioParamsError, load_portfolio_params_from_store
from crucible.portfolio import portfolio_metric_record as _portfolio_metric_record
from crucible.slots.arms import read_register
from crucible.slots.cycle import MissingArtifactError
from crucible.slots.inputs import SlotUnservableError, resolve_strategy_sessions
from crucible.slots.strategy import (
    CASH_TICKER,
    BookUniverse,
    RegisteredStrategyArm,
    ResolvedSession,
    construct_book,
    load_strategy_slot,
)
from crucible.store import Store

from crucible_trader.contract import ContractRefusal, ContractUnavailable, read_slot_champion
from crucible_trader.hard_risk import HardRiskDecision, HardRiskInputs, decide

__all__ = [
    "STRATEGY_SLOT",
    "SessionSizing",
    "OPTIMIZER_DIAGNOSTIC_KEYS",
    "OPTIMIZER_PARAM_KEYS",
    "TURNOVER_DRIVER_KEYS",
    "TargetBook",
    "construct_target_book",
    "engine_held_sessions",
    "held_sessions_kwargs",
    "session_turnover_budget",
    "held_tickers",
    "initial_weights",
    "resolve_strategy_arm",
]

#: The slot whose champion decides how the book is constructed.
STRATEGY_SLOT = "s"


#: How a session's book notional was chosen (see :class:`SessionSizing`).
SIZING_BASIS_BROKER_NAV = "broker_net_liquidation"


@dataclasses.dataclass(frozen=True)
class SessionSizing:
    """The notional a LIVE session sizes its book on, and where it came from.

    v2 sized every session on the S slot's declared ``book_notional_usd`` (a
    fixed $1M), so after a loss the account was sized past what it held and
    went on margin, and after a gain capital sat idle (the 2026-11-09 v1/v2
    trading-parity audit, row 5). A live session now sizes on
    ``min(book_notional_usd, broker NetLiquidation)`` read at session start:
    the declared notional is the CEILING, never a floor, and a NAV that cannot
    be read refuses the session (`crucible_trader.order_router`). Shadow,
    simulated and grading paths carry no sizing and keep the declared notional.
    """

    ceiling_usd: float
    nav_usd: float
    basis: str = SIZING_BASIS_BROKER_NAV

    def __post_init__(self) -> None:
        for name in ("ceiling_usd", "nav_usd"):
            value = getattr(self, name)
            if not (math.isfinite(value) and value > 0):
                raise ContractRefusal(f"session sizing {name}={value!r} is not a positive amount")

    @property
    def notional_usd(self) -> float:
        """What the book is sized on: the NAV, capped at the declared notional."""
        return min(self.ceiling_usd, self.nav_usd)

    def record(self) -> dict[str, float | str]:
        """The sizing as it is filed on the order book and the run manifest."""
        return {
            "basis": self.basis,
            "nav_usd": self.nav_usd,
            "ceiling_usd": self.ceiling_usd,
            "notional_usd": self.notional_usd,
        }


@dataclasses.dataclass(frozen=True)
class TargetBook:
    """The book the trader will hold through the next session, and its evidence."""

    trading_day: str
    s_champion: str
    m_champion: str
    u_champion: str | None
    universe: BookUniverse
    weights: dict[str, float]
    turnover_one_way_ratio: float
    cost_bps: float
    portfolio_notional_usd: float
    evidence: dict[str, Any]
    metric: dict[str, Any]
    session_inputs_key: str
    #: The ruled M bench the session's alpha was served under (key and digest),
    #: or ``None`` when the alpha is the M champion's own forecast.
    alpha_bench: TraderEvidenceBench | None = None
    #: The session's per-name inputs behind the weights, for the order book
    #: (`crucible_trader.order_book`): the alpha the engine was handed and
    #: whether the name was eligible. ``None`` from a constructor that does
    #: not carry them (test doubles).
    alpha: dict[str, float] | None = None
    eligible: dict[str, bool] | None = None
    #: The live session's NAV-based sizing, or ``None`` when the book is sized
    #: on the declared notional (shadow, simulated, grading).
    sizing: SessionSizing | None = None
    #: The one-way turnover the session may trade before it counts as churn
    #: (:func:`session_turnover_budget`). ``None`` when the parameter set
    #: disables the budget, or from a test double (`alpha-engine-config-I13305`).
    turnover_budget: float | None = None
    #: The construction's own account of WHY the book moved as far as it did
    #: (:data:`TURNOVER_DRIVER_KEYS` of the engine's diagnostics), read by the
    #: churn alarm (`crucible_trader.turnover_tripwire`). ``None`` from a test
    #: double (v1 parity audit 2026-11-09, row 16).
    turnover_drivers: dict[str, object] | None = None
    #: This session's hard-risk outcome (`crucible_trader.hard_risk`): the names
    #: forced out and locked out, and the drawdown rung. ``None`` when the
    #: session had no broker to evaluate it on.
    hard_risk: HardRiskDecision | None = None
    #: What the optimizer solved and under which settings, for the order book
    #: and the console's optimizer page (:func:`optimizer_record`). ``None``
    #: from a test double.
    optimizer: dict[str, object] | None = None
    #: The aim book the engine stepped toward, by ticker (the engine's
    #: ``aim_weights`` diagnostic), or ``None`` when the aim adjustment is off
    #: or the constructor does not carry it. Read by the sign-of-life rule
    #: (`crucible_trader.sign_of_life`) to size a deferred entry's step.
    aim_weights: dict[str, float] | None = None
    #: Names the router must NOT hold inside the no-trade band: the one
    #: sign-of-life order (`crucible_trader.sign_of_life`, alpha-engine-config-
    #: I14646), whose step is by construction smaller than the band. Empty for
    #: every book the engine alone built.
    unbanded: frozenset[str] = frozenset()


#: The diagnostics a session's turnover is attributed from. Copied verbatim;
#: an absent key stays absent, never zero.
TURNOVER_DRIVER_KEYS: tuple[str, ...] = (
    "turnover_mandatory_floor",
    "turnover_mandatory_floor_by_cause",
    "turnover_budget_configured",
    "turnover_budget_discretionary",
    "turnover_constraint_binding",
    "conviction_ir_xs",
    "conviction_budget_multiplier",
    "conviction_gate_applied",
    "conviction_gate_reason",
)


#: The engine diagnostics the order book carries for a reader, one day at a
#: time (Brian 2026-11-12: the old dashboard's optimizer charts). Copied when
#: present and JSON-safe; an absent key stays absent, never zero. The aim
#: weights are left out: one number per name in the universe, not a fact
#: about the day.
OPTIMIZER_DIAGNOSTIC_KEYS: tuple[str, ...] = (
    "status",
    "portfolio_vol_ann",
    "active_share_vs_benchmark",
    "n_active_positions",
    "expected_alpha",
    "turnover_one_way",
    "alpha_uncertainty_penalty_used",
    "mean_alpha_std_active",
    "alpha_uncertainty_penalty_contribution",
    "rebalance_band",
    "churn_controls",
    "aim_adjustment",
    "cost_model",
)
#: The settings the solve ran under, from the published parameter set.
OPTIMIZER_PARAM_KEYS: tuple[str, ...] = (
    "risk_aversion",
    "vol_target_annual",
    "covariance_shrinkage",
    "sigma_horizon_days",
    "ewma_lambda_decay",
    "alpha_uncertainty_penalty",
    "cash_sleeve_pct",
    "max_position_pct",
    "max_pct_adv",
    "max_daily_turnover",
    "rebalance_band_pct",
    "min_hold_days",
    "exit_rank_buffer",
    "aim_adjustment_rate",
)


def _json_safe(value: object) -> object:
    """``value`` as plain JSON, numpy scalars and arrays included; raises when it cannot be."""
    return json.loads(json.dumps(value, default=_json_default, allow_nan=False))


def _json_default(value: object) -> object:
    if isinstance(value, np.generic):
        return cast(object, value.item())
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"{type(value).__name__} is not JSON")


def optimizer_record(diagnostics: Mapping[str, object], params: object) -> dict[str, object]:
    """The day's ``optimizer`` block: what the solve recorded, and its settings.

    The keys are :data:`OPTIMIZER_DIAGNOSTIC_KEYS` and :data:`OPTIMIZER_PARAM_KEYS`.

    Display only: nothing reads it back to trade. A value that will not
    serialise is dropped with its key rather than failing the session.
    """
    solved: dict[str, object] = {}
    for key in OPTIMIZER_DIAGNOSTIC_KEYS:
        if key in diagnostics:
            try:
                solved[key] = _json_safe(diagnostics[key])
            except (TypeError, ValueError):
                continue
    settings: dict[str, object] = {}
    for key in OPTIMIZER_PARAM_KEYS:
        if hasattr(params, key):
            try:
                settings[key] = _json_safe(getattr(params, key))
            except (TypeError, ValueError):
                continue
    return {"solved": solved, "settings": settings}


def initial_weights(universe: BookUniverse) -> np.ndarray:
    """All cash: the inception book, where every position is a trade and charged as one."""
    weights = np.zeros(len(universe.tickers), dtype=np.float64)
    weights[universe.cash_idx] = 1.0
    return weights


def resolve_strategy_arm(store: Store, *, arm_id: str, trading_day: str) -> RegisteredStrategyArm:
    """The registered S recipe for ``arm_id``, loaded the way the S cycle job loads it.

    `load_strategy_slot` over the recipes synced into the store, with the slot's
    register and the day, so `registered_at` resolves exactly as it did for the
    grade. An arm the slot refuses or does not file is a :class:`ContractRefusal`:
    a pointer to a recipe the harness cannot construct is not a book to trade.
    """
    try:
        loaded = load_strategy_slot(
            store=store, register=read_register(store, STRATEGY_SLOT), today=trading_day
        )
    except SlotUnservableError as exc:
        raise ContractRefusal(
            f"the S slot is unservable on {trading_day}: every filed recipe is refused "
            f"({exc}). The champion {arm_id!r} has no recipe to construct with."
        ) from exc
    for arm in loaded.registered:
        if arm.arm_id == arm_id:
            return arm
    refused = sorted(r.arm for r in loaded.refused)
    raise ContractRefusal(
        f"arm {arm_id!r} is not among the S recipes the store registers on {trading_day} "
        f"(registered: {sorted(a.arm_id for a in loaded.registered)}; refused: {refused}). "
        "Its cost model and benchmark are declared by that recipe, and constructing without "
        "it would size under parameters no recipe names."
    )


def _assert_session_alpha_source(
    store: Store, session: ResolvedSession, *, trading_day: str, m_champion: str
) -> TraderEvidenceBench | None:
    """The session's alpha is the attested M champion's forecast, or the ruled bench.

    Returns the bench's identity when the session was served under one, else
    ``None``. Every disagreement between the recorded session and what the
    store says NOW is a :class:`ContractRefusal`: each is a session whose alpha
    nothing in force authorises.
    """
    try:
        bench = active_bench(store, "m", trading_day)
    except SlotBenchError as exc:
        raise ContractRefusal(
            f"the M bench record cannot be honoured on {trading_day}: {exc}. A bench the "
            "trader cannot read is not a bench it may assume either way."
        ) from exc
    if bench is None:
        expected_alpha = arm_predictions_key(m_champion, trading_day)
        if session.alpha_source == expected_alpha:
            return None
        if session.alpha_source == slot_bench_key("m"):
            raise ContractRefusal(
                f"the session recorded for {trading_day} took its alpha from the M bench "
                f"{session.alpha_source!r}, but no bench filed now covers {trading_day}. "
                "Trading the zero vector would honour a ruling that is no longer filed."
            )
        raise ContractRefusal(
            f"the session recorded for {trading_day} took its alpha from "
            f"{session.alpha_source!r}, but the attested M champion's predictions are "
            f"{expected_alpha!r}. The recorded inputs were resolved under a different M "
            "champion, and trading them would size on a forecast no pointer authorises."
        )
    if session.alpha_source != bench.key:
        raise ContractRefusal(
            f"{bench.headline()} covers {trading_day}, but the session recorded for it took "
            f"its alpha from {session.alpha_source!r}. Trading it would size on a forecast "
            "the ruling benched."
        )
    if bench.champion_at_bench != m_champion:
        raise ContractRefusal(
            f"{bench.key} benches {bench.champion_at_bench!r}, but the attested M champion is "
            f"{m_champion!r}. A bench is a ruling about one arm, and serving another under "
            "it would honour a ruling nobody made."
        )
    nonzero = sum(1 for alpha in session.alpha_hat if alpha != 0.0)
    if nonzero:
        raise ContractRefusal(
            f"the session recorded for {trading_day} names the M bench as its alpha source "
            f"but carries {nonzero} non-zero alpha(s). A benched slot's weight is zero by "
            "ruling; a session that says otherwise is not the session the ruling describes."
        )
    return TraderEvidenceBench(key=bench.key, digest=bench.digest)


def _assert_session_names_the_attested_champions(
    store: Store,
    session: ResolvedSession,
    *,
    trading_day: str,
    m_champion: str,
    u_champion: str | None,
) -> TraderEvidenceBench | None:
    """The recorded session's alpha and cut are what the pointers authorise now.

    Returns the ruled M bench the alpha was served under, or ``None``.
    """
    bench = _assert_session_alpha_source(
        store, session, trading_day=trading_day, m_champion=m_champion
    )
    _assert_session_cut(store, session, trading_day=trading_day, u_champion=u_champion)
    return bench


def _assert_session_cut(
    store: Store, session: ResolvedSession, *, trading_day: str, u_champion: str | None
) -> None:
    if u_champion is None:
        if not session.eligibility_source.startswith("absent"):
            raise ContractRefusal(
                f"the session recorded for {trading_day} applied the cut "
                f"{session.eligibility_source!r}, but no U champion is promoted now. A cut "
                "from a pointer that no longer exists is not this session's eligibility."
            )
        return
    expected_cut = shadow_key(u_champion, trading_day)
    if session.eligibility_source == expected_cut:
        return
    # On a session the weekly arc did not shadow, the harness records the U
    # champion feed `serve.daily --slot u` publishes instead
    # (`crucible.slots.strategy`, alpha-engine-config-I12021): the same
    # selection, republished. It is this session's cut only while the feed
    # still names the current U champion and this session, the check the
    # harness made when it recorded it.
    feed_key = universe_members_key(trading_day)
    if session.eligibility_source == feed_key:
        feed = load_store_document(store, feed_key) if store.exists(feed_key) else {}
        if (
            feed.get("slot") == "u"
            and feed.get("trading_day") == trading_day
            and feed.get("champion") == u_champion
        ):
            return
        raise ContractRefusal(
            f"the session recorded for {trading_day} took its eligibility from the U feed "
            f"{feed_key!r}, which now serves slot {feed.get('slot')!r}, session "
            f"{feed.get('trading_day')!r} and champion {feed.get('champion')!r}, not U "
            f"champion {u_champion!r} for this session."
        )
    raise ContractRefusal(
        f"the session recorded for {trading_day} took its eligibility from "
        f"{session.eligibility_source!r}, but the U champion's cut is {expected_cut!r} "
        f"(or its feed {feed_key!r})."
    )


def held_tickers(previous: Mapping[str, float] | None, *, benchmark: str) -> list[str]:
    """The book's non-zero support, sentinels (benchmark, cash) excluded — exactly
    what `resolve_strategy_sessions(held_tickers=...)` is specified to take: a
    zero-weight name would add a column the grade's universe does not have."""
    if previous is None:
        return []
    return sorted(t for t, w in previous.items() if w != 0.0 and t not in {benchmark, CASH_TICKER})


def _previous_weights(
    universe: BookUniverse, previous: Mapping[str, float] | None, *, trading_day: str
) -> np.ndarray:
    if previous is None:
        return initial_weights(universe)
    unseen = sorted(t for t, w in previous.items() if t not in universe.tickers and w != 0.0)
    if unseen:
        raise ContractRefusal(
            f"the book held into {trading_day} carries {unseen}, which the session's universe "
            "does not contain although they were passed to the resolver as held names. The "
            "engine cannot see a name it is not given, so it could neither size nor price "
            "the trade that exits it; constructing anyway would report a book that is not "
            "the one held."
        )
    return np.array([float(previous.get(t, 0.0)) for t in universe.tickers], dtype=np.float64)


def held_sessions_kwargs(
    engine: Callable[..., object], held_sessions: Mapping[str, int] | None
) -> dict[str, Mapping[str, int]]:
    """``{"held_sessions": ...}`` when ``engine`` takes the minimum hold's clock, else ``{}``.

    The box runs the release wheel `trader/release_pin` names, which moves only
    through the trader's own smoke and may predate crucible-PR499. Handing
    that engine an unknown keyword would raise on every session; a wheel that
    predates the clock also predates the hold it feeds, so omitting it changes
    nothing that wheel can do.
    """
    if held_sessions is None or "held_sessions" not in inspect.signature(engine).parameters:
        return {}
    return {"held_sessions": held_sessions}


def engine_held_sessions(
    universe: BookUniverse,
    w_prev: np.ndarray,
    held_sessions: Mapping[str, int],
    *,
    min_hold_days: int | None,
) -> dict[str, int]:
    """The clock `construct_book` is handed: an age for every name ``w_prev`` holds.

    The derived count where the order books show one. A held name they do not
    show (count 0) is given ``min_hold_days`` -- aged out -- or 1 when no hold
    is set: the engine requires a whole session count >= 1 for every held name,
    and the hold protects a name the book ENTERED, which the record does not
    say of this one. Sentinels and names the book does not hold carry no age.
    """
    sentinels = {universe.cash_idx, universe.benchmark_idx}
    floor = max(1, min_hold_days or 1)
    return {
        ticker: int(held_sessions.get(ticker, 0)) or floor
        for i, ticker in enumerate(universe.tickers)
        if i not in sentinels and w_prev[i] > 0.0
    }


def session_turnover_budget(diagnostics: Mapping[str, object]) -> float | None:
    """The turnover a session may trade before it counts as churn (I13305).

    The discretionary budget (`max_daily_turnover` scaled by the conviction
    gate) plus the trading an EXIT forces: a held name that went ineligible,
    or sits above its cap, is sold, and the cash it frees is redeployed, so
    each unit of forced selling is a unit of one-way turnover. Twice the
    decomposition's one-sided sell figures, since the decomposition halves L1.

    Deploying idle cash is deliberately NOT forgiven here, although the
    construction's own effective cap forgives it (the cash sleeve is an
    equality pin, `crucible.portfolio._mandatory_turnover_floor`): that is
    exactly how a book rebuilt from cash every day (11-03 to 11-05, 97%
    one-way) passed under a cap the engine raised to 0.97 to meet it. A
    breach here means the book moved further than its budget and its forced
    exits explain: a rebuild from cash, or a book the order caps kept from
    reaching yesterday's target.

    ``None`` when the parameter set disables the budget.
    """
    discretionary = diagnostics.get("turnover_budget_discretionary")
    if not isinstance(discretionary, (int, float)):
        return None
    raw = diagnostics.get("turnover_mandatory_floor_by_cause")
    by_cause: Mapping[str, float] = (
        cast(Mapping[str, float], raw) if isinstance(raw, Mapping) else {}
    )
    forced = float(by_cause.get("ineligibility_pin", 0.0)) + float(
        by_cause.get("position_cap", 0.0)
    )
    return float(discretionary) + 2.0 * forced


def construct_target_book(
    store: Store,
    *,
    trading_day: str,
    previous_weights: Mapping[str, float] | None,
    now: dt.datetime,
    feature_version: str | None = None,
    sizing: SessionSizing | None = None,
    held_sessions: Mapping[str, int] | None = None,
    hard_risk: HardRiskInputs | None = None,
    extra_exits: Collection[str] = (),
) -> TargetBook:
    """Construct the book for ``trading_day`` through `construct_book`, or refuse.

    ``extra_exits`` pins more names to zero as forced exits
    (`SessionInputs.hard_exit`), beside the hard-risk layer's own: the names an
    intraday re-solve must not rebuy (`crucible_trader.intraday_resolve`).

    ``hard_risk`` (the broker's facts and the carried state) applies the
    hard-risk layer: :func:`crucible_trader.hard_risk.decide` over the
    session's own alpha, its forced names handed to the engine as
    `SessionInputs.hard_exit` and its drawdown rung as `buy_multiplier`.

    ``previous_weights`` is the book held into the session by ticker (None at
    inception: all cash). ``held_sessions`` is the minimum hold's clock the
    session derived from its order books
    (`order_book.held_sessions_from_order_books`); see
    :func:`engine_held_sessions` for the age of a held name it does not cover.

    Raises :class:`ContractUnavailable` when a half the
    construction needs has not been published yet (no champion, no recorded
    session, no panel), :class:`ContractRefusal` when something exists and must
    not be traded, and lets the engine's own refusals (e.g.
    `CostModelInputError`) propagate unchanged.

    ``sizing`` (a live session only) sizes the book on
    :attr:`SessionSizing.notional_usd`; its ceiling must be the S slot's
    declared ``book_notional_usd``, or the session is refused. ``None`` sizes
    on the declared notional.
    """
    s_pointer = read_slot_champion(store, STRATEGY_SLOT)
    m_pointer = read_slot_champion(store, "m")
    u_champion = read_slot_champion(store, "u").arm_id if store.exists(champion_key("u")) else None
    arm = resolve_strategy_arm(store, arm_id=s_pointer.arm_id, trading_day=trading_day)
    try:
        params = load_portfolio_params_from_store(STRATEGY_SLOT, store=store)
    except PortfolioParamsError as exc:
        raise ContractRefusal(f"the S slot's portfolio parameter set is unusable: {exc}") from exc
    notional = float(params.book_notional_usd)
    if sizing is not None:
        if sizing.ceiling_usd != notional:
            raise ContractRefusal(
                f"the session was sized under a ${sizing.ceiling_usd:,.2f} ceiling; the S "
                f"slot's book_notional_usd is ${notional:,.2f}"
            )
        notional = sizing.notional_usd

    try:
        inputs = resolve_strategy_sessions(
            store,
            arm_id=arm.arm_id,
            benchmark=arm.recipe.benchmark,
            decision_days=[trading_day],
            as_of=trading_day,
            feature_version=feature_version,
            unsettled_last=True,
            held_tickers=held_tickers(previous_weights, benchmark=arm.recipe.benchmark),
        )
    except MissingArtifactError as exc:
        raise ContractUnavailable(
            f"the construction inputs for {trading_day} are not published: {exc}"
        ) from exc
    (session,) = inputs.resolved
    alpha_bench = _assert_session_names_the_attested_champions(
        store, session, trading_day=trading_day, m_champion=m_pointer.arm_id, u_champion=u_champion
    )

    w_initial = _previous_weights(inputs.universe, previous_weights, trading_day=trading_day)
    ages = engine_held_sessions(
        inputs.universe,
        w_initial,
        held_sessions or {},
        # Read leniently: a release wheel predating crucible-PR499 has no field.
        min_hold_days=getattr(params, "min_hold_days", None),
    )
    sessions = inputs.sessions
    decision: HardRiskDecision | None = None
    if hard_risk is not None:
        (raw,) = sessions
        tickers = inputs.universe.tickers
        decision = decide(
            params,
            hard_risk,
            trading_day=trading_day,
            alpha={t: float(a) for t, a in zip(tickers, raw.alpha_hat, strict=True)},
        )
        sentinels = {inputs.universe.benchmark_idx, inputs.universe.cash_idx}
        hard_exit = np.array(
            [i not in sentinels and t in decision.forced for i, t in enumerate(tickers)],
            dtype=bool,
        )
        sessions = [
            dataclasses.replace(raw, hard_exit=hard_exit, buy_multiplier=decision.buy_multiplier)
        ]
    if extra_exits:
        (raw,) = sessions
        tickers = inputs.universe.tickers
        sentinels = {inputs.universe.benchmark_idx, inputs.universe.cash_idx}
        pinned = set(extra_exits)
        before = (
            np.zeros(len(tickers), dtype=bool)
            if raw.hard_exit is None
            else np.asarray(raw.hard_exit, dtype=bool)
        )
        hard_exit = np.array(
            [
                bool(before[i]) or (i not in sentinels and t in pinned)
                for i, t in enumerate(tickers)
            ],
            dtype=bool,
        )
        sessions = [dataclasses.replace(raw, hard_exit=hard_exit)]
    constructed = construct_book(
        recipe=arm.recipe,
        params=params,
        universe=inputs.universe,
        sessions=sessions,
        portfolio_notional=notional,
        w_initial=w_initial,
        **held_sessions_kwargs(construct_book, ages),
    )
    (weights,) = constructed.weights
    (diagnostics,) = constructed.diagnostics
    book = constructed.book
    assert book.cost_bps is not None  # construct_book always prices; a None is a harness defect
    return TargetBook(
        trading_day=trading_day,
        s_champion=s_pointer.arm_id,
        m_champion=m_pointer.arm_id,
        u_champion=u_champion,
        universe=inputs.universe,
        weights={t: float(w) for t, w in zip(inputs.universe.tickers, weights, strict=True)},
        turnover_one_way_ratio=float(book.turnover[0]),
        turnover_budget=session_turnover_budget(diagnostics),
        turnover_drivers={k: diagnostics[k] for k in TURNOVER_DRIVER_KEYS if k in diagnostics},
        cost_bps=float(book.cost_bps[0]),
        portfolio_notional_usd=notional,
        evidence=constructed.evidence,
        metric=_portfolio_metric_record(
            constructed.evidence,
            now_utc=now.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        session_inputs_key=inputs.session_inputs_keys[0],
        alpha_bench=alpha_bench,
        alpha={
            t: float(a)
            for t, a in zip(inputs.universe.tickers, inputs.sessions[0].alpha_hat, strict=True)
        },
        eligible={
            t: bool(e)
            for t, e in zip(inputs.universe.tickers, inputs.sessions[0].eligibility, strict=True)
        },
        sizing=sizing,
        hard_risk=decision,
        optimizer=optimizer_record(diagnostics, params),
        aim_weights=_aim_weights(diagnostics),
    )


def _aim_weights(diagnostics: Mapping[str, object]) -> dict[str, float] | None:
    """The engine's ``aim_weights`` diagnostic as plain floats, or None when it recorded none."""
    raw = diagnostics.get("aim_weights")
    if not isinstance(raw, Mapping):
        return None
    return {str(t): float(w) for t, w in cast(Mapping[object, float], raw).items()}
