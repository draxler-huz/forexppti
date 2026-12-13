import unittest

from risk_manager import (
    SymbolConstraints,
    calculate_trailing_stop,
    evaluate_signal,
    is_price_valid,
    stop_is_at_or_better_than,
    volume_matches_trade_stage,
)
from signal_parser import Signal


CONSTRAINTS = SymbolConstraints(
    contract_size=100.0,
    volume_min=0.01,
    volume_max=100.0,
    volume_step=0.01,
)


def sell_signal(targets=None):
    return Signal(
        instrument="XAUUSDm",
        direction="sell",
        entry_low=3575,
        entry_high=3575,
        targets=targets or [3572, 3569, 3566, 3563],
        stop_loss=3581,
    )


class RiskManagerTests(unittest.TestCase):
    def test_requested_risk_above_five_percent_is_capped(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=6000,
            min_risk_reward=0.5,
            risk_percent=10.0,
            constraints=CONSTRAINTS,
        )
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.risk_amount, 300.0)

    def test_trailing_stop_tracks_both_directions_at_configured_distance(self):
        self.assertEqual(calculate_trailing_stop("sell", 3725, 2.0), 3727)
        self.assertEqual(calculate_trailing_stop("buy", 3725, 2.0), 3723)

    def test_trailing_stop_only_tightens_existing_stop(self):
        self.assertTrue(stop_is_at_or_better_than("sell", 3722, 3725))
        self.assertFalse(stop_is_at_or_better_than("sell", 3727, 3725))
        self.assertTrue(stop_is_at_or_better_than("buy", 3728, 3725))
        self.assertFalse(stop_is_at_or_better_than("buy", 3723, 3725))

    def test_trailing_stop_rejects_nonpositive_distance(self):
        with self.assertRaises(ValueError):
            calculate_trailing_stop("buy", 100, 0)

    def test_wide_stop_is_rejected(self):
        signal = sell_signal()
        signal.stop_loss = 3591
        plan = evaluate_signal(
            signal,
            account_balance=6000,
            min_risk_reward=0.8,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
            max_stop_distance=15.0,
        )
        self.assertIsNone(plan)

    def test_persisted_stage_volume_matching(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=6000,
            min_risk_reward=0.8,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(volume_matches_trade_stage(plan, 0.10, 0.01))
        self.assertTrue(volume_matches_trade_stage(plan, 0.05, 0.01))
        self.assertTrue(volume_matches_trade_stage(plan, 0.02, 0.01))
        self.assertFalse(volume_matches_trade_stage(plan, 0.04, 0.01))

    def test_sell_accepts_better_entry_and_rejects_worse_entry(self):
        accepted, entry = is_price_valid(
            "sell", 3575, 3572, current_bid=3575.5, current_ask=3575.8
        )
        self.assertTrue(accepted)
        self.assertEqual(entry, 3575.5)

        accepted, entry = is_price_valid(
            "sell", 3575, 3572, current_bid=3574.0, current_ask=3574.3
        )
        self.assertFalse(accepted)
        self.assertIsNone(entry)

    def test_buy_accepts_better_entry_and_rejects_past_tp1(self):
        accepted, entry = is_price_valid(
            "buy", 3516, 3519, current_bid=3515.8, current_ask=3515.5
        )
        self.assertTrue(accepted)
        self.assertEqual(entry, 3515.5)

        accepted, entry = is_price_valid(
            "buy", 3516, 3519, current_bid=3519.0, current_ask=3519.1
        )
        self.assertFalse(accepted)
        self.assertIsNone(entry)

    def test_weighted_rr_gates_three_tranche_plan(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=6000,
            min_risk_reward=0.85,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )

        self.assertIsNotNone(plan)
        self.assertEqual(
            [(parcel.volume, parcel.take_profit) for parcel in plan.parcels],
            [(0.05, 3572), (0.03, 3569), (0.02, 3566)],
        )
        self.assertAlmostEqual(plan.risk_reward, 0.85)
        self.assertAlmostEqual(plan.risk_amount, 60.0)
        self.assertEqual(plan.final_take_profit, 3566)
        self.assertEqual(plan.trail_trigger, 3569)
        self.assertEqual(plan.trail_stop, 3572)

    def test_weighted_rr_rejects_trade_below_minimum(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=6000,
            min_risk_reward=1.0,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )
        self.assertIsNone(plan)

    def test_two_step_fallback_skips_tp1_for_better_rr(self):
        # With exactly 2 minimum lots and 3+ targets available, the bot
        # deliberately skips TP1 and splits between TP2/TP3 instead, to
        # clear the R:R bar more easily - a conscious trade-off (more
        # signals pass the filter, at the cost of needing price to travel
        # further before any profit is realized). See risk_manager.py's
        # allocation comment and the project's design decision on this.
        plan = evaluate_signal(
            sell_signal(),
            account_balance=1200,
            min_risk_reward=1.0,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )

        self.assertIsNotNone(plan)
        self.assertEqual(
            [(parcel.volume, parcel.take_profit) for parcel in plan.parcels],
            [(0.01, 3569), (0.01, 3566)],
        )
        self.assertEqual(plan.final_take_profit, 3566)

    def test_three_minimum_steps_use_three_nonzero_tranches(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=1800,
            min_risk_reward=1.0,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )

        self.assertIsNotNone(plan)
        self.assertEqual(
            [(parcel.volume, parcel.take_profit) for parcel in plan.parcels],
            [(0.01, 3572), (0.01, 3569), (0.01, 3566)],
        )

    def test_single_minimum_lot_skips_tp1_for_better_rr(self):
        # With only 1 minimum lot available, the bot targets TP2 instead of
        # TP1 for the same reason as the two-step case above - a deliberate
        # trade-off to clear the R:R bar, not a bug.
        plan = evaluate_signal(
            sell_signal(),
            account_balance=300,
            min_risk_reward=0.5,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
            min_lot_risk_multiple=5.0,
        )

        self.assertIsNotNone(plan)
        self.assertEqual(
            [(parcel.volume, parcel.take_profit) for parcel in plan.parcels],
            [(0.01, 3569)],
        )
        self.assertEqual(plan.final_take_profit, 3569)

    def test_min_lot_override_disabled_by_default_rejects_tiny_account(self):
        # balance=140, risk=1%, risk_distance=6 -> ideal lots = 0.0023,
        # below the 0.01 minimum. Multiplier defaults to 0 (disabled), so
        # this must still be rejected outright, matching pre-override behavior.
        signal = sell_signal(targets=[3644])
        signal.entry_low = signal.entry_high = 3650
        signal.stop_loss = 3656
        plan = evaluate_signal(
            signal,
            account_balance=140,
            min_risk_reward=0.5,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )
        self.assertIsNone(plan)

    def test_min_lot_override_rejects_when_actual_risk_exceeds_cap(self):
        # Same scenario: forcing to 0.01 lots would risk $6.00 (4.28% of
        # $140), which exceeds a 2.0x cap on 1% risk (2% max) - must reject.
        signal = sell_signal(targets=[3644])
        signal.entry_low = signal.entry_high = 3650
        signal.stop_loss = 3656
        plan = evaluate_signal(
            signal,
            account_balance=140,
            min_risk_reward=0.5,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
            min_lot_risk_multiple=2.0,
        )
        self.assertIsNone(plan)

    def test_min_lot_override_allows_when_actual_risk_within_cap(self):
        # Same scenario, but a 5.0x cap allows up to 5% risk - $6.00/$140 =
        # 4.28% fits, so the trade should be bumped to the minimum lot.
        signal = sell_signal(targets=[3644])
        signal.entry_low = signal.entry_high = 3650
        signal.stop_loss = 3656
        plan = evaluate_signal(
            signal,
            account_balance=140,
            min_risk_reward=0.5,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
            min_lot_risk_multiple=5.0,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.total_volume, 0.01)
        self.assertAlmostEqual(plan.risk_amount, 6.0)

    def test_buy_signal_uses_same_staged_allocation(self):
        signal = Signal(
            instrument="XAUUSDm",
            direction="buy",
            entry_low=3516,
            entry_high=3516,
            targets=[3519, 3522, 3525],
            stop_loss=3510,
        )
        plan = evaluate_signal(
            signal,
            account_balance=6000,
            min_risk_reward=0.85,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )

        self.assertIsNotNone(plan)
        self.assertEqual(
            [(parcel.volume, parcel.take_profit) for parcel in plan.parcels],
            [(0.05, 3519), (0.03, 3522), (0.02, 3525)],
        )


if __name__ == "__main__":
    unittest.main()
