import os
import tempfile
import unittest

import trade_db
from risk_manager import Parcel, TradePlan


class TradeDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp_dir.name, "state.db")
        trade_db.configure_database(self.path)
        trade_db.init_db()
        self.plan = TradePlan(
            instrument="XAUUSDm",
            direction="sell",
            entry=3575,
            stop_loss=3581,
            risk_reward=0.85,
            total_volume=0.10,
            risk_amount=60,
            final_take_profit=3566,
            parcels=[
                Parcel(volume=0.05, take_profit=3572),
                Parcel(volume=0.03, take_profit=3569),
                Parcel(volume=0.02, take_profit=3566),
            ],
            trail_trigger=3569,
            trail_stop=3572,
        )

    def tearDown(self):
        trade_db.configure_database("bot_state.db")
        self.temp_dir.cleanup()

    def test_persists_trade_plan_stage_and_position_binding(self):
        trade_db.save_pending_trade("trade-123", self.plan, "123@demo", 1001)
        pending = trade_db.load_active_trades()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["status"], "PENDING")
        self.assertEqual(pending[0]["account_id"], "123@demo")
        self.assertEqual(pending[0]["signal_message_id"], 1001)
        self.assertEqual(pending[0]["plan"], self.plan)

        trade_db.bind_position("trade-123", 456, self.plan)
        trade_db.update_trade_stage("trade-123", "TP1_DONE")
        active = trade_db.load_active_trades()
        self.assertEqual(active[0]["position_ticket"], 456)
        self.assertEqual(active[0]["stage"], "TP1_DONE")
        self.assertEqual(active[0]["plan"], self.plan)
        self.assertTrue(trade_db.has_active_trade_for_symbol("XAUUSDm"))

    def test_completing_trade_removes_active_state(self):
        trade_db.save_pending_trade("trade-123", self.plan, "123@demo", 1001)
        trade_db.complete_trade("trade-123")
        self.assertEqual(trade_db.load_active_trades(), [])
        self.assertFalse(trade_db.has_active_trade_for_symbol("XAUUSDm"))

    def test_review_state_is_not_auto_managed(self):
        trade_db.save_pending_trade("trade-123", self.plan, "123@demo", 1001)
        trade_db.bind_position("trade-123", 456)
        trade_db.mark_trade_review("trade-123", 456)
        self.assertEqual(trade_db.load_active_trades(), [])
        self.assertFalse(trade_db.has_active_trade_for_symbol("XAUUSDm"))

    def test_channel_tp_updates_queue_idempotent_stage_changes(self):
        trade_db.save_pending_trade("trade-123", self.plan, "123@demo", 1001)

        first = trade_db.request_tp_update(1001, 1)
        trade_db.bind_position("trade-123", 456)
        duplicate = trade_db.request_tp_update(1001, 1)
        self.assertEqual(first["stage"], "FORCE_TP1")
        self.assertTrue(first["accepted"])
        self.assertFalse(duplicate["accepted"])

        trade_db.update_trade_stage("trade-123", "TP1_DONE")
        second = trade_db.request_tp_update(1001, 2)
        self.assertEqual(second["stage"], "FORCE_TP2")
        self.assertTrue(second["accepted"])

        all_hit = trade_db.request_tp_update(1001, 99)
        self.assertEqual(all_hit["stage"], "FORCE_CLOSE")
        self.assertTrue(all_hit["accepted"])

    def test_cancellation_update_is_persisted_and_idempotent(self):
        trade_db.save_pending_trade("trade-123", self.plan, "123@demo", 1001)

        cancellation = trade_db.request_trade_cancellation(1001)
        duplicate = trade_db.request_trade_cancellation(1001)

        self.assertTrue(cancellation["accepted"])
        self.assertFalse(duplicate["accepted"])
        self.assertEqual(trade_db.load_active_trades()[0]["stage"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()
