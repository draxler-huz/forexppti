import unittest

from signal_parser import parse_cancellation, parse_signal, parse_tp_update


XAU = "XAUUSD"
BROKER = "XAUUSDm"


class SignalParserTests(unittest.TestCase):
    def test_sell_signal_with_unicode_superscripts(self):
        text = """📉XAUUSD 🟥 NOW

➡️SELL | ENTRY 3575

➡️TP¹ 3572
➡️TP² 3569
➡️TP³ 3566
➡️TP⁴ 3563
➡️TP⁵ 3560
➡️TP⁶ 3557

❌SL  3581"""

        signal = parse_signal(text, XAU, BROKER)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.direction, "sell")
        self.assertEqual(signal.entry, 3575)
        self.assertEqual(signal.stop_loss, 3581)
        self.assertEqual(signal.targets, [3572, 3569, 3566, 3563, 3560, 3557])

    def test_buy_signal_with_seven_targets(self):
        text = """↗️XAUUSD ✅ NOW

➡️BUY | ENTRY 3516

➡️TP1 3519
➡️TP2 3522
➡️TP3 3525
➡️TP4 3528
➡️TP5 3531
➡️TP6 3534
➡️TP7 3537

❌SL 3510"""

        signal = parse_signal(text, XAU, BROKER)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.direction, "buy")
        self.assertEqual(signal.entry, 3516)
        self.assertEqual(signal.stop_loss, 3510)
        self.assertEqual(signal.targets, [3519, 3522, 3525, 3528, 3531, 3534, 3537])

    def test_target_hit_update_is_rejected(self):
        text = (
            "XAUUSD SELL | ENTRY 3575\nTP 1 HIT\nTP¹ 3572\n"
            "TP² 3569\nSL 3581"
        )
        self.assertIsNone(parse_signal(text, XAU, BROKER))

    def test_all_targets_update_is_rejected(self):
        text = "✔️#XAUUSD_SELL\n\n✔️ALL 𝐓𝐏 𝐇𝐈𝐓  240+𝐏𝐈𝐏𝐒 𝐏𝐑𝐎𝐅𝐈𝐓 𝐃𝐎𝐍𝐄"
        self.assertIsNone(parse_signal(text, XAU, BROKER))

    def test_tp_update_parser_handles_bold_and_superscript_text(self):
        self.assertEqual(parse_tp_update("✔️𝐓𝐏 1 𝐇𝐈𝐓"), 1)
        self.assertEqual(parse_tp_update("TP² HIT"), 2)
        self.assertEqual(parse_tp_update("✔️ALL 𝐓𝐏 𝐇𝐈𝐓"), 99)
        self.assertIsNone(parse_tp_update("TP 2 pending"))

    def test_cancellation_parser_matches_explicit_void_phrases(self):
        for text in (
            "Trade cancelled",
            "CANCELED",
            "Invalid setup, skip this one",
            "Please IGNORE THIS signal",
            "CLOSE NOW",
            "ABORT",
        ):
            with self.subTest(text=text):
                self.assertTrue(parse_cancellation(text))
        self.assertFalse(parse_cancellation("Signal is valid, TP1 hit"))

    def test_cancelled_signal_text_is_not_tradeable(self):
        text = "XAUUSD SELL | ENTRY 3575\nTP1 3572\nSL 3581\nINVALID SETUP"
        self.assertIsNone(parse_signal(text, XAU, BROKER))

    def test_extreme_sell_stop_loss_is_corrected_to_assumed_distance(self):
        text = "XAUUSD SELL | ENTRY 3658\nTP1 3655\nTP2 3652\nSL 3863"
        with self.assertLogs("signal_parser", level="WARNING") as logs:
            signal = parse_signal(text, XAU, BROKER)

        self.assertIsNotNone(signal)
        self.assertEqual(signal.stop_loss, 3664)
        self.assertIn("correcting to assumed 6.0-point stop", logs.output[0])

    def test_extreme_buy_stop_loss_is_corrected_but_wrong_side_is_rejected(self):
        extreme = "XAUUSD BUY | ENTRY 3712\nTP1 3715\nTP2 3718\nSL 3400"
        signal = parse_signal(extreme, XAU, BROKER)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.stop_loss, 3706)

        wrong_side = "XAUUSD BUY | ENTRY 3712\nTP1 3715\nTP2 3718\nSL 3718"
        self.assertIsNone(parse_signal(wrong_side, XAU, BROKER))

    def test_stop_loss_at_25_points_is_not_corrected(self):
        text = "XAUUSD SELL | ENTRY 3658\nTP1 3655\nTP2 3652\nSL 3683"
        signal = parse_signal(text, XAU, BROKER)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.stop_loss, 3683)

    def test_chatter_is_rejected(self):
        texts = [
            "Good #MorninG Traders 🔥",
            "READY FOR SIGNALS 📣🔥",
            "📈 Market Opens Tonight! Are You Ready for the New Week? 🚀🔥",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertIsNone(parse_signal(text, XAU, BROKER))


if __name__ == "__main__":
    unittest.main()
