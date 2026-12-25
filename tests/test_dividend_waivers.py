"""Owed dividends an operator waived (`alpha-engine-config-I12024`).

A broker that never credits a dividend leaves it failing the reconcile as owed
past `OWED_DIVIDEND_MAX_DAYS`. The tickers and amounts here are synthetic. The
negative cases are the point: a dividend nobody waived still fails, and a
waiver whose amount is not exactly what is owed is refused, never stretched
to fit.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib

import pytest
from crucible.keys import trader_broker_statement_key, trader_reconciliation_key
from crucible.runner import RunContext
from crucible.store import LocalStore

from crucible_trader.broker_statement import BrokerStatement
from crucible_trader.dividend_entitlements import (
    declared_owed,
    load_declared_entitlements,
    load_declared_waivers,
)
from crucible_trader.reconciliation import (
    OWED_DIVIDEND_MAX_DAYS,
    CorporateActionSet,
    DividendWaiver,
    DividendWaiverError,
    OwedDividend,
    ReconciliationInputs,
    reconcile,
)
from crucible_trader.reconciliation_control import run_control_arm
from crucible_trader.reconciliation_job import (
    RECONCILE_JOB,
    ReconciliationDiscrepancyError,
    reconcile_cycle,
)
from tests.ledger_declarations_support import seed_declarations

DAY = "2026-11-10"
PREV = "2026-11-09"
AAA = OwedDividend("AAA", "2026-10-29", 12.34)
BBB = OwedDividend("BBB", "2026-10-30", 56.78, "declared: v1 IB positions", True)


def waiver(owed: OwedDividend, amount: float | None = None) -> DividendWaiver:
    return DividendWaiver(
        ticker=owed.ticker,
        pay_date=owed.pay_date,
        amount_usd=owed.amount_usd if amount is None else amount,
        ruling="test ruling",
        ruled_on="2026-11-09",
        evidence=("broker did not credit",),
    )


def inputs(owed=(AAA, BBB), waivers=(), cash=1_000.0, anchor=True):
    return ReconciliationInputs(
        trading_day=DAY,
        broker=BrokerStatement("DU1", DAY, {"AAA": 10}, cash),
        anchor=BrokerStatement("DU1", PREV, {"AAA": 10}, 1_000.0) if anchor else None,
        corporate_actions=CorporateActionSet(frozenset({"AAA"}), ()),
        previous_trading_day=PREV,
        genesis=not anchor,
        owed_dividends=tuple(owed),
        dividend_waivers=tuple(waivers),
    )


def corporate_action_findings(result):
    return [d for d in result.discrepancies if d.klass == "corporate_action"]


class TestTheReconciler:
    def test_an_unwaived_owed_dividend_past_the_limit_still_fails(self):
        # Both are past OWED_DIVIDEND_MAX_DAYS on DAY; neither is waived.
        assert (dt.date.fromisoformat(DAY) - dt.date(2026, 10, 30)).days > OWED_DIVIDEND_MAX_DAYS
        result = reconcile(inputs())
        assert {d.instrument for d in corporate_action_findings(result)} == {"AAA", "BBB"}
        assert result.dividends_waived == ()

    def test_waiving_one_dividend_leaves_the_other_failing(self):
        result = reconcile(inputs(waivers=(waiver(AAA),)))
        assert [d.instrument for d in corporate_action_findings(result)] == ["BBB"]
        assert result.dividends_owed == (BBB,)
        assert result.dividends_waived == (waiver(AAA),)

    def test_a_waived_dividend_is_not_owed_raises_nothing_and_is_recorded(self):
        result = reconcile(inputs(waivers=(waiver(AAA), waiver(BBB))))
        assert result.clean
        assert result.dividends_owed == ()
        document = result.to_document()
        assert [
            (r["ticker"], r["pay_date"], r["amount_usd"]) for r in document["dividends_waived"]
        ] == [
            ("AAA", "2026-10-29", 12.34),
            ("BBB", "2026-10-30", 56.78),
        ]
        assert document["dividends_waived"][0]["evidence"] == ["broker did not credit"]
        json.dumps(document)  # the stored document must serialise

    @pytest.mark.parametrize("amount", [12.33, 11.86, 118.5, 11.0])
    def test_a_waiver_whose_amount_differs_is_refused(self, amount):
        with pytest.raises(DividendWaiverError, match="declares .* but 12.34 is owed"):
            inputs(waivers=(waiver(AAA, amount),))

    def test_a_second_waiver_for_one_key_is_refused(self):
        with pytest.raises(DividendWaiverError, match="a second waiver"):
            inputs(waivers=(waiver(AAA), waiver(AAA)))

    def test_a_waiver_for_a_dividend_not_owed_is_inert_and_not_recorded(self):
        result = reconcile(inputs(owed=(AAA,), waivers=(waiver(BBB),)))
        assert result.dividends_waived == ()
        assert [d.instrument for d in corporate_action_findings(result)] == ["AAA"]

    def test_a_waived_dividend_absorbs_no_later_credit(self):
        # If IB pays after all, the cash is unexplained: the waiver is wrong
        # and must be withdrawn, never matched silently.
        result = reconcile(inputs(waivers=(waiver(AAA), waiver(BBB)), cash=1_000.0 + 12.34))
        assert [d.klass for d in result.discrepancies] == ["cash_delta"]
        assert result.dividend_credits == ()

    def test_a_genesis_day_records_its_waivers(self):
        result = reconcile(inputs(waivers=(waiver(AAA),), anchor=False))
        assert result.dividends_owed == (BBB,)
        assert result.dividends_waived == (waiver(AAA),)

    def test_the_control_arm_still_sees_every_plant_with_waivers(self):
        base = inputs(waivers=(waiver(AAA), waiver(BBB)))
        verdict = run_control_arm(base, reconciler=reconcile)
        assert verdict.passed, verdict.reason()


#: The declarations as the store holds them (the strategy tree publishes them).
DECLARED_WAIVERS = [
    {
        "ticker": "AAA",
        "pay_date": "2026-10-29",
        "amount_usd": 12.34,
        "ruling": "r",
        "ruled_on": "2026-11-09",
        "evidence": ["broker did not credit"],
    },
    {
        "ticker": "BBB",
        "pay_date": "2026-10-30",
        "amount_usd": 56.78,
        "ruling": "r",
        "ruled_on": "2026-11-09",
        "evidence": ["broker did not credit"],
    },
]
DECLARED_ENTITLEMENTS = [
    {
        "ticker": "BBB",
        "pay_date": "2026-10-30",
        "record_session": "2026-09-17",
        "entitled_shares": 10,
        "amount_per_share": 5.678,
        "estimated": True,
        "source": "v1 close positions",
        "ruling": "r",
    }
]


class TestTheStoreDeclaration:
    def test_the_waivers_are_read_from_the_strategy_tree(self, tmp_path):
        store = LocalStore(tmp_path)
        seed_declarations(store, waivers=DECLARED_WAIVERS)
        assert load_declared_waivers(store) == (
            DividendWaiver(
                "AAA", "2026-10-29", 12.34, "r", "2026-11-09", ("broker did not credit",)
            ),
            DividendWaiver(
                "BBB", "2026-10-30", 56.78, "r", "2026-11-09", ("broker did not credit",)
            ),
        )

    def test_a_declared_entitlement_implies_its_owed_amount(self, tmp_path):
        store = LocalStore(tmp_path)
        seed_declarations(store, entitlements=DECLARED_ENTITLEMENTS)
        owed = declared_owed(load_declared_entitlements(store)[("BBB", "2026-10-30")])
        assert (owed.amount_usd, owed.estimated) == (56.78, True)
        assert owed.entitlement_source == "declared: v1 close positions"


class TestTheJob:
    """2026-11-10 replayed: AAA owed from the stored 2026-10-29 result, BBB from
    its declared entitlement, and IB's cash showing neither."""

    def run(self, tmp_path: pathlib.Path, **kwargs):
        store = LocalStore(tmp_path)
        seed_declarations(store, entitlements=DECLARED_ENTITLEMENTS, waivers=DECLARED_WAIVERS)
        anchor = BrokerStatement("DU1", PREV, {"AAA": 10}, 1_000.0)
        store.put_bytes(
            trader_broker_statement_key(PREV), json.dumps(anchor.to_document()).encode()
        )
        legacy = {
            "discrepancies": [
                {
                    "klass": "corporate_action",
                    "instrument": "AAA",
                    "detail": "cash is short exactly the AAA dividend (12.34); "
                    "it is not applied on the broker side",
                }
            ]
        }
        store.put_bytes(trader_reconciliation_key("2026-10-29"), json.dumps(legacy).encode())

        class Source:
            def read_statement(self, trading_day):
                return BrokerStatement("DU1", trading_day, {"AAA": 10}, 1_000.0)

        ctx = RunContext(
            run_id="01JG0000000000000000000000",
            job=RECONCILE_JOB,
            trading_day=dt.date(2026, 11, 10),
            calendar_date=dt.date(2026, 11, 10),
            store=store,
            seed=0,
            started=dt.datetime(2026, 11, 10, 21, 0, tzinfo=dt.UTC),
        )
        result = reconcile_cycle(
            ctx,
            source=Source(),
            fills=(),
            cash_flows=(),
            corporate_actions=CorporateActionSet(frozenset({"AAA"})),
            **kwargs,
        )
        return result, json.loads(store.get_bytes(trader_reconciliation_key(DAY)))

    def test_without_waivers_both_dividends_page(self, tmp_path):
        with pytest.raises(ReconciliationDiscrepancyError, match="corporate_action: AAA"):
            self.run(tmp_path, dividend_waivers=())

    def test_the_declared_waivers_clear_both_and_record_them(self, tmp_path):
        result, document = self.run(tmp_path)
        assert result.clean
        assert document["dividends_owed"] == []
        assert [(r["ticker"], r["amount_usd"]) for r in document["dividends_waived"]] == [
            ("AAA", 12.34),
            ("BBB", 56.78),
        ]

    def test_a_declared_waiver_off_by_a_cent_fails_the_run(self, tmp_path):
        wrong = tuple(
            dataclasses.replace(w, amount_usd=12.33) if w.ticker == "AAA" else w
            for w in load_declared_waivers(_seeded(tmp_path / "w"))
        )
        with pytest.raises(DividendWaiverError):
            self.run(tmp_path, dividend_waivers=wrong)


def _seeded(root: pathlib.Path) -> LocalStore:
    store = LocalStore(root)
    seed_declarations(store, entitlements=DECLARED_ENTITLEMENTS, waivers=DECLARED_WAIVERS)
    return store
