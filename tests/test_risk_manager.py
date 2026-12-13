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

    def test_two_step_fallback_allocates_tp1_and_runner(self):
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
            [(0.01, 3572), (0.01, 3566)],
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

    def test_single_minimum_lot_falls_back_to_tp1(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=300,
            min_risk_reward=0.5,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )

        self.assertIsNotNone(plan)
        self.assertEqual(
            [(parcel.volume, parcel.take_profit) for parcel in plan.parcels],
            [(0.01, 3572)],
        )
        self.assertEqual(plan.final_take_profit, 3572)
        self.assertTrue(plan.minimum_lot_fallback)
        self.assertAlmostEqual(plan.risk_amount / 300, 0.02)

    def test_minimum_lot_is_rejected_if_over_five_percent_risk_cap(self):
        plan = evaluate_signal(
            sell_signal(),
            account_balance=100,
            min_risk_reward=0.5,
            risk_percent=1.0,
            constraints=CONSTRAINTS,
        )
        self.assertIsNone(plan)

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
        self.assertAlmostEqual(plan.risk_amount / 6000, 0.05)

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
