"""Piyasa rejimi adaptif yönetimi testleri (2026-12-22).

Kapsam:
1. Saf rejim sınıflandırıcı (trend / yatay / yüksek oynaklık).
2. Eksik/bozuk veride fail-open (UNKNOWN) davranışı.
3. Gelecekteki mumların kararı etkilememesi (replay `_regime_info` dilimi).
4. Politika matrisi + canlı filtre yardımcı fonksiyonu.
5. Varsayılan kapalı mod: canlı/demo ayarları ve replay bayrağı değişmeden kalır.
"""
from __future__ import annotations

import math
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import market_regime as mr  # noqa: E402


def _bars_trend(n=240, step=0.10):
    out = []
    price = 100.0
    for i in range(n):
        o = price
        price += step + 0.01 * math.sin(i * 0.7)
        h = price + 0.04
        l = o - 0.04
        out.append({"time": 1_700_000_000 + i * 300, "open": o, "high": h, "low": l, "close": price})
    return out


def _bars_range(n=240):
    out = []
    for i in range(n):
        c = 100.0 + 1.2 * math.sin(i * 2 * math.pi / 24.0)
        c_prev = 100.0 + 1.2 * math.sin((i - 1) * 2 * math.pi / 24.0)
        h = max(c, c_prev) + 0.05
        l = min(c, c_prev) - 0.05
        out.append({"time": 1_700_000_000 + i * 300, "open": c_prev, "high": h, "low": l, "close": c})
    return out


def _bars_high_vol(n=240):
    out = []
    price = 100.0
    for i in range(n):
        if i < 200:
            c = 100.0 + 0.05 * math.sin(i)
            h, l = 100.10, 99.90
        else:
            # Son 40 bar: aniden genişleyen aralık (ATR14 >> ATR100)
            c = 100.0 + (5.0 if i % 2 == 0 else -5.0)
            h, l = c + 3.0, c - 3.0
        out.append({"time": 1_700_000_000 + i * 300, "open": price, "high": h, "low": l, "close": c})
        price = c
    return out


class TestRegimeClassifier(unittest.TestCase):
    def test_trend_expansion(self):
        info = mr.compute_features(_bars_trend())
        self.assertTrue(info["available"])
        self.assertEqual(info["regime"], mr.REGIME_TREND)
        self.assertGreaterEqual(info["adx"], mr.ADX_TREND_MIN)
        self.assertTrue(info["ema_aligned"])
        self.assertEqual(info["method"], "deterministic_thresholds_v1")

    def test_choppy_range(self):
        info = mr.compute_features(_bars_range())
        self.assertTrue(info["available"])
        self.assertEqual(info["regime"], mr.REGIME_RANGE)
        self.assertLess(info["vol_ratio"], mr.HIGH_VOL_RATIO)

    def test_high_volatility_expansion(self):
        info = mr.compute_features(_bars_high_vol())
        self.assertTrue(info["available"])
        self.assertEqual(info["regime"], mr.REGIME_HIGH_VOL)
        self.assertGreaterEqual(info["vol_ratio"], mr.HIGH_VOL_RATIO)
        # Yüksek oynaklık önceliklidir; trend özellikleri olsa bile bu sınıf seçilir.
        self.assertEqual(info["reason"], "atr_expansion")

    def test_deterministic_same_input(self):
        bars = _bars_trend()
        a = mr.compute_features(bars)
        b = mr.compute_features(list(bars))
        self.assertEqual(a, b)

    def test_missing_or_bad_data_fails_open(self):
        cases = [
            None, [], [_bars_trend()[0]] * 10,
            [{"time": 0, "open": 1, "high": None, "low": 0.5, "close": 1.0}] * 240,
            [{"time": 0, "open": 1, "high": 0.5, "low": 1.0, "close": 1.0}] * 240,
            [{"time": 0, "open": 1, "high": float("nan"), "low": 0.5, "close": 1.0}] * 240,
        ]
        for bars in cases:
            info = mr.compute_features(bars)
            self.assertFalse(info["available"], bars)
            self.assertEqual(info["regime"], mr.REGIME_UNKNOWN)
            # UNKNOWN rejiminde politika mevcut davranışı korur.
            for src in (None, "classic", "s3_5m", "s3_15m", "fvg_pullback"):
                d = mr.adaptive_decision(src, info["regime"])
                self.assertTrue(d["allow"])
                self.assertEqual(d["risk_mult"], 1.0)

    def test_future_bars_do_not_change_prefix_classification(self):
        bars = _bars_range()[:180]
        base = mr.compute_features(bars[:150])
        # 150. bardan sonrası tamamen değiştirilse bile karar öneki sabit kalır
        altered = list(bars[:150]) + _bars_high_vol()[:30]
        self.assertEqual(base, mr.compute_features(altered[:150]))

    def test_future_bars_do_not_change_replay_regime_info(self):
        import scripts.forex_replay_backtest as rp
        bars = [(i * 300, b["open"], b["high"], b["low"], b["close"]) for i, b in enumerate(_bars_trend())]
        rp._REGIME_CACHE.clear()
        first = rp._regime_info("TEST", bars, 200)
        # 200. bardan (ci) sonrasını boz: geçmiş dilim değişmediği için sonuç aynı
        altered = list(bars[:200]) + [(i * 300, 1.0, 9999.0, 0.01, 1.0) for i in range(200, 240)]
        rp._REGIME_CACHE.clear()
        second = rp._regime_info("TEST", altered, 200)
        self.assertEqual(first, second)
        self.assertEqual(first["regime"], mr.REGIME_TREND)


class TestPolicy(unittest.TestCase):
    def test_arm_mapping(self):
        self.assertEqual(mr.arm_key(None), "radar")
        self.assertEqual(mr.arm_key("classic"), "radar")
        self.assertEqual(mr.arm_key("radar"), "radar")
        self.assertEqual(mr.arm_key("s3_5m"), "s3_5m")
        self.assertEqual(mr.arm_key("s3_15m"), "s3_15m")
        self.assertIsNone(mr.arm_key("fvg_pullback"))
        self.assertIsNone(mr.arm_key("squeeze_kc"))
        self.assertIsNone(mr.arm_key("donchian"))

    def test_policy_v1_matrix(self):
        # TREND: iki kol da açık
        for src in (None, "classic", "s3_5m", "s3_15m"):
            d = mr.adaptive_decision(src, mr.REGIME_TREND)
            self.assertTrue(d["allow"], src)
            self.assertEqual(d["risk_mult"], 1.0)
        # RANGE: RADAR kapalı, S3 açık
        self.assertFalse(mr.adaptive_decision("classic", mr.REGIME_RANGE)["allow"])
        self.assertTrue(mr.adaptive_decision("s3_5m", mr.REGIME_RANGE)["allow"])
        self.assertTrue(mr.adaptive_decision("s3_15m", mr.REGIME_RANGE)["allow"])
        # HIGH_VOL: ikisi de kapalı
        for src in (None, "classic", "s3_5m", "s3_15m"):
            d = mr.adaptive_decision(src, mr.REGIME_HIGH_VOL)
            self.assertFalse(d["allow"], src)
            self.assertEqual(d["reason"], "regime_blocked")
        # Kapsam dışı kol her rejimde dokunulmaz
        for reg in (mr.REGIME_TREND, mr.REGIME_RANGE, mr.REGIME_HIGH_VOL, mr.REGIME_UNKNOWN):
            d = mr.adaptive_decision("fvg_pullback", reg)
            self.assertTrue(d["allow"])
            self.assertEqual(d["reason"], "not_applicable")

    def test_policy_highvol_only_keeps_radar_in_range(self):
        d = mr.adaptive_decision("classic", mr.REGIME_RANGE, policy_name="highvol_only")
        self.assertTrue(d["allow"])
        self.assertFalse(mr.adaptive_decision("classic", mr.REGIME_HIGH_VOL, policy_name="highvol_only")["allow"])
        self.assertFalse(mr.adaptive_decision("s3_5m", mr.REGIME_HIGH_VOL, policy_name="highvol_only")["allow"])

    def test_s3_highvol_policy_does_not_touch_radar(self):
        for src in (None, "classic"):
            d = mr.adaptive_decision(src, mr.REGIME_HIGH_VOL, policy_name="s3_highvol")
            self.assertTrue(d["allow"])
            self.assertEqual(d["reason"], "allowed")
        for src in ("s3_5m", "s3_15m"):
            d = mr.adaptive_decision(src, mr.REGIME_HIGH_VOL, policy_name="s3_highvol")
            self.assertFalse(d["allow"])
            self.assertEqual(d["reason"], "regime_blocked")

    def test_stricter_vol_ratio_can_downgrade_high_vol(self):
        bars = _bars_high_vol()
        self.assertEqual(mr.compute_features(bars)["regime"], mr.REGIME_HIGH_VOL)
        # Daha dar (yüksek) eşik: sentetik serinin vol_ratio'su ~2.8; 3.0 üstünde HIGH_VOL olmaz
        info = mr.compute_features(bars, vol_ratio_high=3.0)
        self.assertNotEqual(info["regime"], mr.REGIME_HIGH_VOL)
        self.assertEqual(info["available"], True)

    def test_live_filter_threshold_and_s3_policy(self):
        from app.routers import forex

        # Sentetik yüksek oynaklık serisi ~2.8 ATR oranı: eşik 2.0'da HIGH_VOL, 3.0'da değil.
        # s3_highvol politikası yalnız S3'ü engeller, RADAR'a dokunmaz.
        cands = [
            {"symbol": "XAUUSD", "action": "BUY", "entry_source": None},
            {"symbol": "BTCUSD", "action": "SELL", "entry_source": "s3_5m"},
        ]
        loader = lambda *a, **k: _bars_high_vol()  # noqa: E731
        kept20, blocked20 = forex.apply_regime_adaptive_filter(
            cands, bars_loader=loader, policy_name="s3_highvol", vol_ratio=2.0)
        self.assertEqual([c["entry_source"] for c in kept20], [None])  # RADAR açık, S3 engelli
        self.assertEqual([b[0]["entry_source"] for b in blocked20], ["s3_5m"])
        kept30, blocked30 = forex.apply_regime_adaptive_filter(
            cands, bars_loader=loader, policy_name="s3_highvol", vol_ratio=3.0)
        self.assertEqual(len(kept30), 2)  # eşik çok yüksek: HIGH_VOL yok, ikisi de açık
        self.assertEqual(blocked30, [])

    def test_unknown_regime_and_custom_risk_mult(self):
        d = mr.adaptive_decision("s3_5m", "GARIP")
        self.assertTrue(d["allow"])
        self.assertEqual(d["reason"], "unknown_regime_fail_open")
        custom = {mr.REGIME_RANGE: {"s3_5m": (True, 0.5)}}
        d2 = mr.adaptive_decision("s3_5m", mr.REGIME_RANGE, policy=custom)
        self.assertTrue(d2["allow"])
        self.assertEqual(d2["risk_mult"], 0.5)

    def test_format_is_turkish_and_no_hmm_claim(self):
        self.assertEqual(mr.format_regime_turkish(mr.REGIME_HIGH_VOL), "Yüksek Oynaklık")
        self.assertNotIn("HMM", mr.compute_features(_bars_trend())["method"])

    def test_s3_highvol_risk_variants_scale_instead_of_blocking(self):
        # Mevcut s3_highvol politikası HIGH_VOL'da S3'ü hâlâ keser.
        base = mr.adaptive_decision("s3_5m", mr.REGIME_HIGH_VOL, policy_name="s3_highvol")
        self.assertFalse(base["allow"])
        self.assertEqual(base["risk_mult"], 0.0)
        # Yeni varyantlar: HIGH_VOL'da izin ver, risk çarpanını düşür.
        for name, expected in (
            ("s3_highvol_risk_half", 0.5),
            ("s3_highvol_risk_quarter", 0.25),
        ):
            for src in ("s3_5m", "s3_15m"):
                d = mr.adaptive_decision(src, mr.REGIME_HIGH_VOL, policy_name=name)
                self.assertTrue(d["allow"], (name, src))
                self.assertEqual(d["risk_mult"], expected, (name, src))
            # RADAR HIGH_VOL'da her iki varyantta da değişmeden açık.
            for src in (None, "classic"):
                d = mr.adaptive_decision(src, mr.REGIME_HIGH_VOL, policy_name=name)
                self.assertTrue(d["allow"], (name, src))
                self.assertEqual(d["risk_mult"], 1.0, (name, src))
            # TREND / RANGE / UNKNOWN: s3_highvol ile aynı (açık, 1.0).
            for reg in (mr.REGIME_TREND, mr.REGIME_RANGE, mr.REGIME_UNKNOWN):
                for src in ("radar", "s3_5m", "s3_15m"):
                    d = mr.adaptive_decision(src, reg, policy_name=name)
                    self.assertTrue(d["allow"], (name, reg, src))
                    self.assertEqual(d["risk_mult"], 1.0, (name, reg, src))

    def test_s3_highvol_policy_content_unchanged(self):
        self.assertEqual(
            mr.POLICIES["s3_highvol"][mr.REGIME_HIGH_VOL]["s3_5m"],
            (False, 0.0),
        )
        self.assertEqual(
            mr.POLICIES["s3_highvol"][mr.REGIME_HIGH_VOL]["s3_15m"],
            (False, 0.0),
        )
        self.assertEqual(
            mr.POLICIES["s3_highvol"][mr.REGIME_HIGH_VOL]["radar"],
            (True, 1.0),
        )


class TestLiveAndDefaults(unittest.TestCase):
    def test_live_filter_filters_only_target_arms_and_is_fail_open(self):
        from app.routers import forex

        bars_by_symbol = {
            "XAUUSD": _bars_high_vol(),
            "BTCUSD": _bars_high_vol(),
            "EURUSD": _bars_range(),
        }
        calls = []

        def loader(sym, interval, limit=240):
            calls.append((sym, interval, limit))
            return bars_by_symbol[sym]

        candidates = [
            {"symbol": "XAUUSD", "action": "BUY", "entry_source": None, "score": 80},
            {"symbol": "BTCUSD", "action": "SELL", "entry_source": "s3_5m", "score": 80},
            {"symbol": "EURUSD", "action": "BUY", "entry_source": "fvg_pullback", "score": 80},
        ]
        kept, blocked = forex.apply_regime_adaptive_filter(candidates, bars_loader=loader)
        self.assertEqual([c["symbol"] for c in kept], ["EURUSD"])  # kapsam dışı kol korunur
        self.assertEqual({b[0]["symbol"] for b in blocked}, {"XAUUSD", "BTCUSD"})
        self.assertEqual(calls, [("XAUUSD", "5m", mr.LOOKBACK), ("BTCUSD", "5m", mr.LOOKBACK)])
        # Girdi sözlükleri değiştirilmez; kopyada rejim etiketi taşınır.
        self.assertNotIn("regime", candidates[0])

        # RANGE: RADAR kapalı, S3 açık (v1)
        range_cands = [
            {"symbol": "EURUSD", "action": "BUY", "entry_source": None},
            {"symbol": "EURUSD", "action": "BUY", "entry_source": "s3_5m"},
        ]
        kept_r, blocked_r = forex.apply_regime_adaptive_filter(
            range_cands, bars_loader=lambda *a, **k: _bars_range(),
        )
        self.assertEqual([c["entry_source"] for c in kept_r], ["s3_5m"])
        self.assertEqual(len(blocked_r), 1)

        # Loader hata verirse UNKNOWN -> fail-open (aday korunur)
        def broken_loader(*a, **k):
            raise RuntimeError("veri yok")

        kept_f, blocked_f = forex.apply_regime_adaptive_filter(
            [{"symbol": "XAUUSD", "action": "BUY", "entry_source": "s3_5m"}],
            bars_loader=broken_loader,
        )
        self.assertEqual(len(kept_f), 1)
        self.assertEqual(blocked_f, [])
        self.assertEqual(kept_f[0]["regime"], mr.REGIME_UNKNOWN)

    def test_risk_mult_applied_only_when_policy_scales(self):
        from app.routers import forex

        custom_policy = {mr.REGIME_TREND: {"s3_5m": (True, 0.5)}}
        # apply helper policy adıyla çalışır; özel tablo için adaptive_decision testi yukarıda.
        d = mr.adaptive_decision("s3_5m", mr.REGIME_TREND, policy=custom_policy)
        self.assertEqual(d["risk_mult"], 0.5)

    def test_defaults_demo_activation_and_replay_flags(self):
        from app.routers.forex import ForexAutoPaperSettings, _apply_canli_sabitler

        # 2026-12-22 kullanıcı talimatı: demo hesapta S3 + ATR oranı 1.8 HIGH_VOL filtresi aktif.
        # 2026-12-23 kullanıcı onayı: demo varsayılanı symbol_adaptive.
        s = ForexAutoPaperSettings()
        self.assertTrue(s.regime_adaptive_enabled)
        self.assertEqual(s.regime_policy, "symbol_adaptive")
        self.assertEqual(s.regime_vol_ratio, 1.8)
        _apply_canli_sabitler(s)
        self.assertTrue(s.regime_adaptive_enabled)
        self.assertEqual(s.regime_policy, "symbol_adaptive")
        # Replay CLI varsayılanları hâlâ kapalı (araştırma tekrarlanabilirliği).
        import scripts.forex_replay_backtest as rp
        self.assertFalse(rp.TUN_REGIME_ADAPTIVE)
        self.assertFalse(rp.TUN_REGIME_TAG)


if __name__ == "__main__":
    unittest.main()
