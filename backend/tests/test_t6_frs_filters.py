"""Görev 6 (2026-12-24) — FRS kalite filtreleri + Görev 5 kalan kararı (`min_lot_risk_mult`).

Görev 6 (frs_filter_*): plan üretiminde (repeat guard'ın hemen yanında) kapanmış
15m/1h mumlardan üç ayarlı filtre değerlendirmesi:
  * `frs_filter_adx_min` (float, 0 = kapalı): ADX(14) < eşik → ret `frs_filter_adx_min`
  * `frs_filter_highvol_block` (bool): market_regime HIGH_VOL → ret `frs_filter_highvol`
  * `frs_filter_htf_align` (bool): 1h trend kesin ters → ret `frs_filter_htf_align`
Üçü de default KAPALI (Görev 6 simülasyonu 22-23 Ara, tek-kötü-gün ağırlıklı pencere →
7 günlük ön-kayıt sonucuna bırakıldı; rapor: reports/fx_roadmap/solutions/t6_frs_filters.md).
Fail-open: gösterge hesaplanamazsa (yetersiz/bozuk bar) engelleme YOK.

Görev 5 kalan kararı: `min_lot_risk_gate` eşiği `ev_loss_risk_mult` (3.0) yerine özel
ayar `min_lot_risk_mult` (default 1.25) — XAUUSD 23 Ara vakası 1.61× → 1.25× engellenir,
3.0× eski davranışla geçerdi. Testler test_t235_fixes.py'de güncellendi.

Çalıştırma:
  cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_t6_frs_filters.py -q"
"""
import asyncio
import random
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.routers import forex as fx  # noqa: E402
from app import market_regime as mr  # noqa: E402
from app import opportunity_trades as ot  # noqa: E402


# --------------------------------------------------------------------------- sentetik barlar

def _bars_trend(n=240, step=0.1, base=100.0, start_ts=1_700_000_000, bucket=900):
    """Monoton yükselen kapanışlar → ADX yüksek (doğrulanmış: 100.0)."""
    out, p = [], base
    for i in range(n):
        c = p + step
        out.append({"time": start_ts + i * bucket, "open": p, "high": p + 0.5, "low": p - 0.5, "close": c})
        p = c
    return out


def _bars_chop(n=240, seed=7, base=100.0, start_ts=1_700_000_000, bucket=900):
    """Deterministik testere (random.Random(seed)) → ADX düşük (doğrulanmış: 17.54)."""
    rng = random.Random(seed)
    out, p = [], base
    for i in range(n):
        c = p + rng.choice([-0.3, -0.2, 0.2, 0.3])
        out.append({"time": start_ts + i * bucket, "open": p, "high": max(p, c) + 1.0, "low": min(p, c) - 1.0, "close": c})
        p = c
    return out


# ============================================================================ ayarlar (default)

def test_task6_settings_defaults_off():
    """Üç filtre de default KAPALI: pencere tek-kötü-gün ağırlıklı → 7 günlük ön-kayıta bırakıldı."""
    s = fx.ForexAutoPaperSettings()
    assert s.frs_filter_adx_min == 0.0
    assert s.frs_filter_highvol_block is False
    assert s.frs_filter_htf_align is False
    # Görev 5 kalan kararı: yeni katsayı default 1.25; ev_loss_risk_mult rolünü korur
    assert s.min_lot_risk_mult == 1.25 and s.ev_loss_risk_mult == 3.0


# ============================================================================ saf değerlendirici

def test_frs_adx15_from_bars_trend_vs_chop():
    adx_trend = fx.frs_adx15_from_bars(_bars_trend())
    adx_chop = fx.frs_adx15_from_bars(_bars_chop())
    assert adx_trend is not None and adx_trend >= 20.0
    assert adx_chop is not None and adx_chop < 20.0


def test_frs_adx15_insufficient_bars_fail_open():
    assert fx.frs_adx15_from_bars([]) is None
    assert fx.frs_adx15_from_bars(_bars_trend(n=10)) is None


def test_frs_filter_evaluate_all_off_no_behavior(monkeypatch):
    """Üç ayar kapalı (default) → (False, ""), barlar bozuk olsa bile hesap yok."""
    called = {"adx": 0}

    def spy(*a, **k):
        called["adx"] += 1
        return 0.0

    monkeypatch.setattr(mr, "_adx", spy)
    for bars in (None, [], [{"time": 1, "open": 1, "high": 1, "low": 1, "close": 1}]):
        blocked, reason = fx.frs_filter_evaluate("XAUUSD", "BUY", bars)
        assert blocked is False and reason == ""
    assert called["adx"] == 0  # kapalıyken gösterge hesaplanmaz


def test_frs_filter_evaluate_adx_threshold(monkeypatch):
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)
    # ADX ≥ 20 (trend 100.0) → geçer
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "BUY", _bars_trend())
    assert blocked is False and reason == ""
    # ADX < 20 (testere 17.54) → ret frs_filter_adx_min
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "SELL", _bars_chop())
    assert blocked is True and reason == "frs_filter_adx_min"
    # yetersiz bar → fail-open (engelleme yok)
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "SELL", _bars_trend(n=20))
    assert blocked is False and reason == ""


def test_frs_filter_evaluate_highvol(monkeypatch):
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_highvol_block", True, raising=False)
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"regime": "HIGH_VOL"})
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "BUY", _bars_trend())
    assert blocked is True and reason == "frs_filter_highvol"
    # RANGE/UNKNOWN → engelleme yok (fail-open)
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"regime": "UNKNOWN"})
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "BUY", _bars_trend())
    assert blocked is False and reason == ""


def test_frs_filter_evaluate_htf_align(monkeypatch):
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_htf_align", True, raising=False)
    # 1h trend SELL yönüne ters (UPTREND) → ret; BUY ile uyumlu → geçer
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"trend_side": "BUY"})
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "SELL", _bars_trend(), _bars_trend(bucket=3600))
    assert blocked is True and reason == "frs_filter_htf_align"
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "BUY", _bars_trend(), _bars_trend(bucket=3600))
    assert blocked is False and reason == ""
    # trend_side None (dizilim yok) → fail-open
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"trend_side": None})
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "SELL", _bars_trend(), _bars_trend(bucket=3600))
    assert blocked is False and reason == ""


def test_frs_filter_evaluate_reason_precedence(monkeypatch):
    """ADX eşiği ilk tetiklenendiir (ret nedeni adx); diğer filtreler sırayla bakılır."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_highvol_block", True, raising=False)
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"regime": "HIGH_VOL"})
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "SELL", _bars_chop(), _bars_trend())
    assert blocked is True and reason == "frs_filter_adx_min"


def test_frs_filter_evaluate_indicator_error_fail_open(monkeypatch):
    """Gösterge fonksiyonu patlarsa engelleme YOK (fail-open)."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)
    monkeypatch.setattr(mr, "_adx", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    blocked, reason = fx.frs_filter_evaluate("XAUUSD", "BUY", _bars_trend())
    assert blocked is False and reason == ""


# ============================================================================ plan üretiminde wiring

def _patch_gates(monkeypatch):
    """_open_verified ön kapılarını izole eder (test_t235_fixes deseni)."""
    calls = []

    async def fake_open(sym, direction, sl, tp, atr, score, note, **kwargs):
        calls.append((sym, direction))
        return {"ok": True, "cmd_id": "CMD-1", "lots": 0.02, "risk_usd": 10.0}

    monkeypatch.setattr(fx, "open_scan_position", fake_open)
    monkeypatch.setattr(fx, "scan_lot_estimate", lambda *a, **k: None)
    monkeypatch.setattr(fx, "get_symbol_trading_specs", lambda sym, **k: {"pip_size": 0.1, "pip_val": 10.0})
    monkeypatch.setattr(fx, "_LIVE_SPREAD_PIPS", {})
    monkeypatch.setattr(fx._AUTO_SETTINGS, "dxy_filter_enabled", False, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "correlation_guard", False, raising=False)
    monkeypatch.setattr(fx, "_RADAR_CACHE", None)
    return calls


def _gold_buy_analysis(**kw):
    base = {
        "symbol": "XAUUSD", "ok": True, "bias": "BUY", "score": 3.4, "price": 4000.0, "price_source": "mt5_tick",
        "atr": 8.0, "frames": {"1h": {"atr": 4.0, "score": 3.0}, "1d": {"atr": 30.0, "score": 2.0}},
        "levels": {"resistances": [{"price": 4020.0}], "supports": [{"price": 3980.0}]}, "sources": {"1h": "mt5"},
    }
    base.update(kw)
    return base


_GOLD_SCAN = {"symbol": "XAUUSD", "direction": "BUY", "average": 0.6, "agreement": 1.0, "summary": "AL"}


def test_frs_filters_inert_by_default(monkeypatch):
    """Default (üç ayar kapalı) → davranış yok; klines yükleyicisi çağrILMAZ."""
    calls = _patch_gates(monkeypatch)

    def must_not_load(sym, tf):
        raise AssertionError("kapalı filtre için klines yüklenmemeli")

    monkeypatch.setattr("app.forex_research.get_candles", must_not_load)
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert len(res["opened"]) == 1 and calls == [("XAUUSD", "BUY")]
    assert all("frs_filter" not in s["reason"] for s in res["skipped"])


def test_frs_filter_adx_blocks_in_plan_generation(monkeypatch):
    """ADX < eşik → plan üretilmez (skipped reason frs_filter_adx_min), emir yazılmaz."""
    calls = _patch_gates(monkeypatch)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)
    loaded = []

    def fake_get_candles(sym, tf):
        loaded.append(tf)
        return _bars_chop(), "test"

    monkeypatch.setattr("app.forex_research.get_candles", fake_get_candles)
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert not res["opened"]
    assert res["skipped"] and res["skipped"][0]["reason"] == "frs_filter_adx_min"
    assert calls == [] and loaded == ["15m"]  # 1h yalnız htf_align açıkken yüklenir


def test_frs_filter_adx_passes_strong_trend(monkeypatch):
    """ADX ≥ eşik → plan üretilir, emir yazılır."""
    calls = _patch_gates(monkeypatch)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)
    monkeypatch.setattr("app.forex_research.get_candles", lambda sym, tf: (_bars_trend(), "test"))
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert len(res["opened"]) == 1 and calls == [("XAUUSD", "BUY")]


def test_frs_filter_highvol_blocks_in_plan_generation(monkeypatch):
    """HIGH_VOL rejimi → plan üretilmez (skipped reason frs_filter_highvol)."""
    calls = _patch_gates(monkeypatch)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_highvol_block", True, raising=False)
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"regime": "HIGH_VOL"})
    monkeypatch.setattr("app.forex_research.get_candles", lambda sym, tf: (_bars_trend(), "test"))
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert not res["opened"]
    assert res["skipped"] and res["skipped"][0]["reason"] == "frs_filter_highvol"
    assert calls == []


def test_frs_filter_htf_blocks_opposite_trend(monkeypatch):
    """1h trend işlem yönüne kesin ters → plan üretilmez (frs_filter_htf_align)."""
    calls = _patch_gates(monkeypatch)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_htf_align", True, raising=False)
    monkeypatch.setattr(mr, "compute_features", lambda bars, **k: {"trend_side": "SELL"})
    monkeypatch.setattr("app.forex_research.get_candles", lambda sym, tf: (_bars_trend(), "test"))
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert not res["opened"]
    assert res["skipped"] and res["skipped"][0]["reason"] == "frs_filter_htf_align"
    assert calls == []


def test_frs_filter_fail_open_without_bars(monkeypatch):
    """Klines yüklenemez (boş) → engelleme yok, plan üretilir (eksik kanıt kesmez)."""
    calls = _patch_gates(monkeypatch)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_highvol_block", True, raising=False)
    monkeypatch.setattr("app.forex_research.get_candles", lambda sym, tf: ([], "test"))
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert len(res["opened"]) == 1 and calls == [("XAUUSD", "BUY")]


def test_frs_filter_loader_error_fail_open(monkeypatch):
    """Klines yükleyicisi patlarsa → engelleme yok (fail-open)."""
    calls = _patch_gates(monkeypatch)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 20.0, raising=False)

    def boom(sym, tf):
        raise RuntimeError("kaynak yok")

    monkeypatch.setattr("app.forex_research.get_candles", boom)
    res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert len(res["opened"]) == 1 and calls == [("XAUUSD", "BUY")]


# ============================================================================ min_lot_risk_mult (Görev 5 kalan kararı)

def test_minlot_risk_mult_gate_boundaries(monkeypatch):
    """1.25×: XAU vakası (1.61×) RED; 3.0×: eski davranış geçer; guard False: yok."""
    # XAUUSD 23 Ara vakası: bütçe $8, SL 128.7p, taban 0.01 → taban risk $12.87 = 1.61×
    ok, reason, floor = fx.min_lot_risk_gate("XAUUSD", 8.0 / 1287.0, 1287.0, 8.0, 1.25)
    assert not ok and "MINLOT_RISK" in reason and floor == pytest.approx(0.01)
    ok_old, reason_old, _ = fx.min_lot_risk_gate("XAUUSD", 8.0 / 1287.0, 1287.0, 8.0, 3.0)
    assert ok_old and reason_old == ""  # 3.0× ($24.0 > $12.87) → eski davranış izin
    # guard kapalı → ayar kapısı hiç red üretmez
    monkeypatch.setattr(fx._AUTO_SETTINGS, "min_lot_risk_guard", False, raising=False)
    ok2, reason2, _ = fx._minlot_risk_gate_for_candidate("XAUUSD", 8.0 / 1287.0, 1287.0, 8.0)
    assert ok2 and reason2 == ""
