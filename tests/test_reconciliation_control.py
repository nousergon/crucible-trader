"""The control arm. `alpha-engine-config-I10413`.

The closes-when is "a deliberately blinded reconciler (a mutation test) fails
it". So most of this file is blinded reconcilers -- each one a plausible way a
reconciler goes quietly wrong -- and the assertion that the control arm voids
the cycle naming the class the blinding hid.
"""

from __future__ import annotations

import dataclasses

import pytest

from crucible_trader.broker_statement import BrokerStatement
from crucible_trader.reconciliation import (
    CorporateAction,
    CorporateActionSet,
    Discrepancy,
    Fill,
    ReconciliationInputs,
    reconcile,
)
from crucible_trader.reconciliation_control import (
    PLANT_CLASSES,
    PLANT_PREFIX,
    ControlVerdict,
    plant,
    replay_base,
    run_control_arm,
)

DAY, PREV = "2026-09-11", "2026-09-10"


def live_inputs(**kw):
    anchor = kw.pop("anchor", BrokerStatement("DU1", PREV, {"AAA": 10}, 1_000.0))
    broker = kw.pop("broker", BrokerStatement("DU1", DAY, {"AAA": 12}, 800.0))
    kw.setdefault("fills", (Fill("AAA", 2, -200.0),))
    kw.setdefault("corporate_actions", CorporateActionSet(resolved=frozenset({"AAA"})))
    return ReconciliationInputs(
        trading_day=DAY, broker=broker, anchor=anchor, previous_trading_day=PREV, **kw
    )


def blinded(drop):
    """A reconciler that silently never reports findings matching ``drop``."""

    def reconciler(inputs):
        result = reconcile(inputs)
        kept = tuple(d for d in result.discrepancies if not drop(d))
        return dataclasses.replace(result, discrepancies=kept)

    return reconciler


class TestTheRealReconcilerPasses:
    def test_clean_live_book(self):
        verdict = run_control_arm(live_inputs())
        assert verdict.passed, verdict.reason()
        assert verdict.n_detected == 4
        assert [o.plant.klass for o in verdict.outcomes] == list(PLANT_CLASSES)

    def test_dirty_live_book_still_detects_every_plant(self):
        # A real cash break AND a real share break already present.
        broker = BrokerStatement("DU1", DAY, {"AAA": 11}, 700.0)
        verdict = run_control_arm(live_inputs(broker=broker))
        assert verdict.passed, verdict.reason()

    def test_an_unpaid_dividend_displaced_by_the_cash_plant_is_not_a_drop(self):
        # The 2026-10-29 shape: broker cash is short exactly one dividend, so
        # the baseline's cash finding is a corporate_action on the payer. The
        # cash plant moves the cash, that row becomes a cash_delta, and the
        # arm must read it as displaced, not as a real finding dropped.
        actions = CorporateActionSet(
            resolved=frozenset({"AAA"}),
            actions=(CorporateAction("AAA", "cash_dividend", amount_per_share=1.25),),
        )
        inputs = live_inputs(corporate_actions=actions)  # 12.50 owed, not paid
        baseline = reconcile(replay_base(inputs))
        assert [(d.klass, d.instrument) for d in baseline.discrepancies] == [
            ("corporate_action", "AAA")
        ]
        verdict = run_control_arm(inputs)
        assert verdict.passed, verdict.reason()

    def test_a_matched_interest_credit_is_held_out_of_the_cash_plant(self):
        # The 2026-12-03 shape: broker cash is expected + 474.19 interest, which
        # the baseline matches from the fall in IB's accrual. The plant moves
        # the cash, so the credit must be held fixed, not folded into the delta.
        anchor = BrokerStatement("DU1", PREV, {"AAA": 10}, 1_000.0, accrued_cash_usd=480.0)
        broker = BrokerStatement("DU1", DAY, {"AAA": 12}, 1_274.19, accrued_cash_usd=5.81)
        inputs = live_inputs(anchor=anchor, broker=broker)
        baseline = reconcile(inputs)
        assert baseline.clean and baseline.interest_posted_usd == pytest.approx(474.19)
        verdict = run_control_arm(inputs)
        assert verdict.passed, verdict.reason()
        cash = next(o for o in verdict.outcomes if o.plant.klass == "cash_delta")
        assert cash.plant.delta == pytest.approx(1234.56)

    def test_the_cash_plant_is_still_caught_beside_an_interest_credit(self):
        # Control power kept: a reconciler blind to cash_delta still voids.
        anchor = BrokerStatement("DU1", PREV, {"AAA": 10}, 1_000.0, accrued_cash_usd=480.0)
        broker = BrokerStatement("DU1", DAY, {"AAA": 12}, 1_274.19, accrued_cash_usd=5.81)
        verdict = run_control_arm(
            live_inputs(anchor=anchor, broker=broker),
            reconciler=blinded(lambda d: d.klass == "cash_delta"),
        )
        assert not verdict.passed
        assert verdict.missed == ("cash_delta",)

    def test_a_dropped_share_finding_beside_an_unpaid_dividend_still_fails(self):
        actions = CorporateActionSet(
            resolved=frozenset({"AAA"}),
            actions=(CorporateAction("AAA", "cash_dividend", amount_per_share=1.25),),
        )
        real_break = BrokerStatement("DU1", DAY, {"AAA": 11}, 800.0)

        def drops_shares_when_cash_planted(inputs):
            result = reconcile(inputs)
            if inputs.broker.cash_usd != 800.0:
                kept = tuple(d for d in result.discrepancies if d.klass != "share_delta")
                return dataclasses.replace(result, discrepancies=kept)
            return result

        verdict = run_control_arm(
            live_inputs(broker=real_break, corporate_actions=actions),
            reconciler=drops_shares_when_cash_planted,
        )
        assert verdict.missed == ("cash_delta",)

    def test_genesis_day_is_exercised_too(self):
        inputs = ReconciliationInputs(
            trading_day=DAY,
            broker=BrokerStatement("DU1", DAY, {"AAA": 5}, 50.0),
            anchor=None,
            genesis=True,
        )
        base = replay_base(inputs)
        assert base.anchor is not None and not base.genesis
        assert run_control_arm(inputs).passed

    def test_plants_never_touch_the_live_inputs(self):
        inputs = live_inputs()
        snapshot = dataclasses.asdict(inputs)
        run_control_arm(inputs)
        assert dataclasses.asdict(inputs) == snapshot
        assert not any(t.startswith(PLANT_PREFIX) for t in inputs.broker.positions)


class TestABlindedReconcilerVoidsTheCycle:
    @pytest.mark.parametrize(
        ("blinding", "missed"),
        [
            (lambda d: d.klass == "cash_delta", ("cash_delta",)),
            (lambda d: d.klass == "share_delta", ("share_delta",)),
            (lambda d: d.klass == "corporate_action", ("corporate_action",)),
            (lambda d: True, PLANT_CLASSES),  # v1's shape: never negative
            (
                lambda d: d.klass == "corporate_action_source_mismatch",
                ("corporate_action_source_mismatch",),
            ),
            (
                lambda d: d.instrument.startswith(PLANT_PREFIX),
                ("share_delta", "corporate_action", "corporate_action_source_mismatch"),
            ),
        ],
    )
    def test_missed_class_is_named(self, blinding, missed):
        verdict = run_control_arm(live_inputs(), reconciler=blinded(blinding))
        assert not verdict.passed
        assert verdict.missed == missed
        assert all(m in verdict.reason() for m in missed)
        assert "VOID" in verdict.reason()
        assert verdict.to_document()["missed"] == list(missed)

    def test_a_misclassifying_reconciler_fails(self):
        def reclassify(inputs):
            result = reconcile(inputs)
            return dataclasses.replace(
                result,
                discrepancies=tuple(
                    dataclasses.replace(d, klass="share_delta")
                    if d.klass == "corporate_action"
                    else d
                    for d in result.discrepancies
                ),
            )

        assert run_control_arm(live_inputs(), reconciler=reclassify).missed == ("corporate_action",)

    def test_a_reconciler_that_drops_a_real_finding_under_a_plant_fails(self):
        real_break = BrokerStatement("DU1", DAY, {"AAA": 11}, 800.0)

        def drops_real_when_planted(inputs):
            result = reconcile(inputs)
            if any(t.startswith(PLANT_PREFIX) for t in inputs.broker.positions):
                kept = tuple(d for d in result.discrepancies if d.instrument != "AAA")
                return dataclasses.replace(result, discrepancies=kept)
            return result

        verdict = run_control_arm(
            live_inputs(broker=real_break), reconciler=drops_real_when_planted
        )
        assert verdict.missed == (
            "share_delta",
            "corporate_action",
            "corporate_action_source_mismatch",
        )

    def test_a_source_mismatch_reported_as_a_plain_share_delta_is_missed(self):
        def as_share_delta(inputs):
            result = reconcile(inputs)
            return dataclasses.replace(
                result,
                discrepancies=tuple(
                    dataclasses.replace(d, klass="share_delta")
                    if d.klass == "corporate_action_source_mismatch"
                    else d
                    for d in result.discrepancies
                ),
            )

        assert run_control_arm(live_inputs(), reconciler=as_share_delta).missed == (
            "corporate_action_source_mismatch",
        )

    def test_wrong_delta_is_not_detection(self):
        def off_by_one(inputs):
            result = reconcile(inputs)
            return dataclasses.replace(
                result,
                discrepancies=tuple(
                    dataclasses.replace(d, delta=(d.delta or 0) + 1)
                    if d.klass == "share_delta"
                    else d
                    for d in result.discrepancies
                ),
            )

        assert "share_delta" in run_control_arm(live_inputs(), reconciler=off_by_one).missed


class TestShape:
    def test_unknown_plant_class_refused(self):
        base = live_inputs()
        with pytest.raises(ValueError, match="no plant"):
            plant(base, "nav_delta", reconcile(base))

    def test_an_incomplete_outcome_set_does_not_pass(self):
        verdict = run_control_arm(live_inputs())
        assert not ControlVerdict(verdict.outcomes[:2]).passed

    def test_discrepancy_type_is_what_the_arm_diffs(self):
        assert {f.name for f in dataclasses.fields(Discrepancy)} >= {"klass", "instrument", "delta"}
