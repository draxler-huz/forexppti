import unittest

from risk_manager import SymbolConstraints, evaluate_signal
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
            account_balance=600,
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
