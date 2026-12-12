import unittest

from risk_manager import SymbolConstraints, evaluate_signal
from signal_parser import Signal


CONSTRAINTS = SymbolConstraints(
    contract_size=100.0,
    volume_min=0.01,
    volume_max=100.0,
    volume_step=0.01,
)


class RiskManagerTests(unittest.TestCase):
    def test_targets_below_min_rr_are_dropped(self):
        signal = Signal(
            instrument="XAUUSDm",
            direction="sell",
            entry_low=3575,
            entry_high=3575,
            targets=[3572, 3569, 3566],
            stop_loss=3581,
        )

        plan = evaluate_signal(
            signal,
            account_balance=10000,
            min_risk_reward=1.0,
            risk_percent=1.0,
            num_targets_to_use=3,
            constraints=CONSTRAINTS,
        )

        self.assertIsNotNone(plan)
        self.assertEqual([parcel.take_profit for parcel in plan.parcels], [3569, 3566])
        self.assertAlmostEqual(plan.risk_reward, 1.25)
        self.assertEqual(plan.breakeven_trigger, 3572)
        self.assertEqual(plan.breakeven_price, 3575)

    def test_no_passing_target_rejects_signal(self):
        signal = Signal(
            instrument="XAUUSDm",
            direction="sell",
            entry_low=3575,
            entry_high=3575,
            targets=[3572, 3573],
            stop_loss=3581,
        )

        plan = evaluate_signal(
            signal,
            account_balance=1000,
            min_risk_reward=1.0,
            risk_percent=1.0,
            num_targets_to_use=2,
            constraints=CONSTRAINTS,
        )

        self.assertIsNone(plan)


if __name__ == "__main__":
    unittest.main()
