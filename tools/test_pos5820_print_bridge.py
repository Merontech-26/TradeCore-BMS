import unittest
from types import SimpleNamespace
from unittest.mock import patch

from .pos5820_print_bridge import (
    build_tspl,
    build_escpos_test_receipt,
    origin_is_allowed,
    submit_raw_tspl,
    token_is_valid,
)


class Pos5820BridgeTests(unittest.TestCase):
    def test_tspl_payload_contains_one_label_and_ignores_copy_quantity(self):
        commands = build_tspl({
            "width_mm": 40,
            "height_mm": 30,
            "product_name": "Water Bottle",
            "barcode": "4006381333931",
            "copies": 9,
        }).decode("ascii").splitlines()

        self.assertEqual(commands[0], "SIZE 40 mm,30 mm")
        self.assertIn('"EAN13"', commands[-2])
        self.assertIn('"400638133393"', commands[-2])
        self.assertEqual(commands.count("PRINT 1,1"), 1)
        self.assertNotIn("PRINT 9", commands)

    def test_tspl_payload_rejects_unsupported_media_and_command_injection(self):
        for payload in (
            {"width_mm": 80, "height_mm": 30, "barcode": "12345"},
            {"width_mm": 40, "height_mm": 30, "barcode": '123"\r\nPRINT 99,1'},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                build_tspl(payload)

    def test_escpos_bridge_payload_is_fixed_and_cannot_accept_client_commands(self):
        payload = build_escpos_test_receipt()
        self.assertTrue(payload.startswith(b"\x1b@"))
        self.assertIn(b"TradeCore test print", payload)
        self.assertTrue(payload.endswith(b"\x1dV\x00"))
        self.assertEqual(payload.count(b"TradeCore test print"), 1)

    def test_origin_and_bearer_token_are_checked_before_submission(self):
        allowed = {"https://tradecore.merontech.co.tz"}

        self.assertTrue(origin_is_allowed("https://tradecore.merontech.co.tz", allowed))
        self.assertFalse(origin_is_allowed("https://untrusted.example", allowed))
        self.assertTrue(token_is_valid("Bearer valid-token", "valid-token"))
        self.assertFalse(token_is_valid("Bearer invalid-token", "valid-token"))

    def test_cups_submission_uses_raw_queue_and_one_label_bytes(self):
        data = build_tspl({"width_mm": 40, "height_mm": 30, "barcode": "4006381333931"})
        completed = SimpleNamespace(stdout=b"request id is POS5820-1")
        with patch("tools.pos5820_print_bridge.subprocess.run", return_value=completed) as run:
            result = submit_raw_tspl("/usr/bin/lp", "POS5820", data)

        self.assertEqual(result.stdout, b"request id is POS5820-1")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/lp", "-d", "POS5820", "-o", "raw"])
        self.assertEqual(run.call_args.kwargs["input"].decode("ascii").count("PRINT 1,1"), 1)


if __name__ == "__main__":
    unittest.main()
