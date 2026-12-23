"""S3 5m ST-flip ATR kapisi testleri (s3_st_flip_min_atr).

2026-12-23 onayiyla varsayilan 1.0 (replay: Δ baz +375,63 / stres +309,91 USD).
"""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pydantic import ValidationError  # noqa: E402

from app.routers import forex  # noqa: E402


class TestS3StFlipMinAtr(unittest.TestCase):
    def test_allowed_gate_helper(self):
        self.assertIs(forex.s3_st_flip_exit_allowed(5.0, 10.0, 0.0), True)
        self.assertIs(forex.s3_st_flip_exit_allowed(-20.0, 10.0, 0.0), True)
        self.assertIs(forex.s3_st_flip_exit_allowed(9.9, 10.0, 1.0), False)
        self.assertIs(forex.s3_st_flip_exit_allowed(10.0, 10.0, 1.0), True)
        self.assertIs(forex.s3_st_flip_exit_allowed(5.0, 0.0, 1.0), True)
        self.assertIs(forex.s3_st_flip_exit_allowed(-5.0, 10.0, 1.0), False)

    def test_settings_default_one_and_bounds(self):
        # 2026-12-23 kullanıcı onayıyla default 1.0 (stflip_atr replay kanıtı).
        self.assertEqual(forex.ForexAutoPaperSettings().s3_st_flip_min_atr, 1.0)
        with self.assertRaises(ValidationError):
            forex.ForexAutoPaperSettings(s3_st_flip_min_atr=-0.1)
        with self.assertRaises(ValidationError):
            forex.ForexAutoPaperSettings(s3_st_flip_min_atr=3.1)

    def test_settings_payload_accepts_field(self):
        merged = forex.merge_settings_payload({"s3_st_flip_min_atr": 1.0})
        self.assertEqual(merged.s3_st_flip_min_atr, 1.0)
        self.assertIn("s3_st_flip_min_atr", merged.model_dump())

    def test_demo_defaults_symbol_adaptive_and_btc_budget_100(self):
        # 2026-12-23 kullanıcı onayı: regime_policy=symbol_adaptive, S3 BTC bütçesi %100.
        s = forex.ForexAutoPaperSettings()
        self.assertEqual(s.regime_policy, "symbol_adaptive")
        self.assertEqual(s.s3_btc_budget_pct, 100.0)

    def test_regime_policy_migration_flag_field(self):
        # 2026-12-23 tek seferlik migrasyon bayrağı: default False ve model_dump'ta
        # (persisted load / merge yolunda kaybolmasın). Migrasyonun kendisi startup'ta çalışır.
        s = forex.ForexAutoPaperSettings()
        self.assertIs(s.regime_policy_migrated_symbol_adaptive, False)
        merged = forex.merge_settings_payload({})
        self.assertIn("regime_policy_migrated_symbol_adaptive", merged.model_dump())


if __name__ == "__main__":
    unittest.main()
