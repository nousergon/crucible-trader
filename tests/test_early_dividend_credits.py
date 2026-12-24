"""A dividend the broker credited before its pay date (`alpha-engine-config-I12024`).

IB's paper account has credited a dividend weeks before its pay date. On the
pay date the scan lists it again. Without the declaration the reconciler
expects the cash a second time and the ledger books it as income a second
time. The ticker and amounts here are synthetic; the real declaration lives in
the private strategy tree. The negative cases are
the point: an amount off by more than a cent is refused, never stretched, and a
declaration does nothing on any day but its pay date.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib

import pytest
from crucible.keys import (
    strategy_ledger_key,
    trader_broker_statement_key,
    trader_reconciliation_key,
)
from crucible.ledger_declarations import EARLY_DIVIDEND_CREDITS, LedgerDeclarationError
from crucible.runner import RunContext
from crucible.store import LocalStore

from crucible_trader.broker_statement import BrokerStatement
from crucible_trader.dividend_entitlements import (
    EarlyCredit,
    load_declared_early_credits,
    load_declared_entitlements,
    load_declared_waivers,
    without_early_credits,
)
from crucible_trader.exception_record import PAPER_FUND_TENANT
from crucible_trader.ledger import DIVIDEND_INCOME, journal_key
from crucible_trader.reconciliation import CorporateAction, CorporateActionSet
from crucible_trader.reconciliation_job import (
    RECONCILE_JOB,
    ReconciliationDiscrepancyError,
    reconcile_cycle,
)
from tests.ledger_declarations_support import seed_declarations

PAY = "2027-01-06"
PREV = "2027-01-05"
ZZZ = CorporateAction(
    ticker="ZZZ", kind="cash_dividend", amount_per_share=0.25, entitled_shares=200
)
CREDIT = EarlyCredit(
    ticker="ZZZ",
    pay_date=PAY,
    amount_usd=50.0,
    credited_on="2026-12-01",
    ruling="test ruling",
    evidence=("IB credited it on 2026-12-01",),
)
DECLARED = {
    "ticker": "ZZZ",
    "pay_date": PAY,
    "amount_usd": 50.0,
    "credited_on": "2026-12-01",
    "ruling": "test ruling",
    "evidence": ["IB credited it on 2026-12-01"],
}


def actions() -> CorporateActionSet:
    return CorporateActionSet(frozenset({"AAA", "ZZZ"}), (ZZZ,))


class TestWithoutEarlyCredits:
    def test_the_pay_date_dividend_is_removed_and_reported(self):
        kept, removed = without_early_credits(actions(), day=PAY, early=(CREDIT,))
        assert kept.actions == ()
        assert kept.resolved == frozenset({"AAA", "ZZZ"})
        assert removed == (CREDIT,)

    def test_any_other_day_is_untouched(self):
        kept, removed = without_early_credits(actions(), day=PREV, early=(CREDIT,))
        assert kept == actions()
        assert removed == ()

    @pytest.mark.parametrize("amount", [49.98, 50.02, 100.0])
    def test_an_amount_off_by_more_than_a_cent_is_refused(self, amount):
        wrong = dataclasses.replace(CREDIT, amount_usd=amount)
        with pytest.raises(LedgerDeclarationError, match="implies 50.00"):
            without_early_credits(actions(), day=PAY, early=(wrong,))

    def test_another_tickers_dividend_is_kept(self):
        other = CorporateAction("AAA", "cash_dividend", amount_per_share=1.0, entitled_shares=10)
        sets = CorporateActionSet(frozenset({"AAA", "ZZZ"}), (ZZZ, other))
        kept, _ = without_early_credits(sets, day=PAY, early=(CREDIT,))
        assert kept.actions == (other,)


class TestTheStoreDeclaration:
    def test_it_is_read_from_the_strategy_tree(self, tmp_path):
        store = LocalStore(tmp_path)
        seed_declarations(store, early_credits=[DECLARED])
        assert load_declared_early_credits(store) == (CREDIT,)

    @pytest.mark.ledger_strict
    @pytest.mark.parametrize(
        "load", [load_declared_early_credits, load_declared_waivers, load_declared_entitlements]
    )
    def test_a_missing_declaration_is_refused_never_read_as_none(self, tmp_path, load):
        with pytest.raises(LedgerDeclarationError, match="absent"):
            load(LocalStore(tmp_path))

    def test_a_malformed_declaration_is_raised(self, tmp_path):
        store = LocalStore(tmp_path)
        store.put_bytes(strategy_ledger_key(EARLY_DIVIDEND_CREDITS), b"[]")
        with pytest.raises(LedgerDeclarationError, match="not a JSON object"):
            load_declared_early_credits(store)


class TestThePayDate:
    """The pay date replayed: the scan pays ZZZ again, IB's cash does not move."""

    def run(self, tmp_path: pathlib.Path, **kwargs):
        store = LocalStore(tmp_path)
        seed_declarations(store, early_credits=[DECLARED])
        anchor = BrokerStatement("DU1", PREV, {"AAA": 10}, 1_000.0)
        store.put_bytes(
            trader_broker_statement_key(PREV), json.dumps(anchor.to_document()).encode()
        )

        class Source:
            def read_statement(self, trading_day):
                return BrokerStatement("DU1", trading_day, {"AAA": 10}, 1_000.0)

        ctx = RunContext(
            run_id="01JG0000000000000000000000",
            job=RECONCILE_JOB,
            trading_day=dt.date(2027, 1, 6),
            calendar_date=dt.date(2027, 1, 6),
            store=store,
            seed=0,
            started=dt.datetime(2027, 1, 6, 22, 0, tzinfo=dt.UTC),
        )
        result = reconcile_cycle(
            ctx, source=Source(), fills=(), cash_flows=(), corporate_actions=actions(), **kwargs
        )
        return result, json.loads(store.get_bytes(trader_reconciliation_key(PAY)))

    def test_without_the_declaration_the_dividend_is_expected_again(self, tmp_path):
        with pytest.raises(
            ReconciliationDiscrepancyError, match="cash is short exactly the ZZZ dividend"
        ):
            self.run(tmp_path, early_credits=())

    def test_the_declaration_expects_nothing_and_records_it(self, tmp_path):
        result, document = self.run(tmp_path)
        assert result.clean
        assert document["dividends_owed"] == []
        assert [(c["ticker"], c["amount_usd"]) for c in document["dividends_credited_early"]] == [
            ("ZZZ", 50.0)
        ]

    def journal(self, tmp_path: pathlib.Path) -> str:
        store = LocalStore(tmp_path)
        return store.get_bytes(journal_key(PAPER_FUND_TENANT, PAY)).decode("utf-8")

    def test_without_the_declaration_the_ledger_books_the_dividend_again(self, tmp_path):
        with pytest.raises(ReconciliationDiscrepancyError):
            self.run(tmp_path, early_credits=())
        assert DIVIDEND_INCOME + "ZZZ" in self.journal(tmp_path)

    def test_with_it_the_ledger_books_no_second_dividend(self, tmp_path):
        self.run(tmp_path)
        journal = self.journal(tmp_path)
        assert "dividend/ZZZ" not in journal
        assert DIVIDEND_INCOME not in journal
