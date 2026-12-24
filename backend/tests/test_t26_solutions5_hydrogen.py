"""t26 — Solutions 5 Gemini Hydrogen doğrulama ve hata kanıtı testleri.

Kapsam:
1. FRS sinyal kimliği (bar_ts, skor 3.9->4.0, fiyat değişimi, paralel yarış,
   timeout/pending send, restart, eksik/bozuk bar_ts)
2. Piramitleme (L1 vs L2+, kârdayken izin, PnL<=0 & SL-korumalı iken ret, +$2 eşiği korunur)
3. İşlem bazlı lot (8/1287=0.006216, min_lot altı/üstü, volume_step 0.01/0.05/0.1/1.0,
   min_lot_risk_gate'in aşılmaması, motor->köprü uçtan uca)
4. Çıkış kalıcılığı (emir->köprü->sync->backend, kesintili yazma, bozuk JSON,
   eksik pozisyon listesi, kapanmış bilet, hesap değişimi / account_login, S3 regresyon)
5. Paket denetimi (izlenmeyen dosyalar, gölge default=False, temiz kopya import +
   sahte MT5 entegrasyonu, eksik dosya ile sessiz koruma kaybı kontrolü)
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# Test ortamında backend kökünü path'e ekle
BACKEND_DIR = Path(__file__).resolve().parent.parent.parent / "backend"
SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from app import decision_journal as dj  # noqa: E402
from app import opportunity_trades as ot  # noqa: E402
from app.routers import forex as fx  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_repeat_and_settings(tmp_path, monkeypatch):
    """Her testte bellek-içi repeat tablosunu ve ayarları izole et."""
    with fx._FRS_REPEAT_LOCK:
        fx._FRS_REPEAT_SEEN.clear()
    monkeypatch.setattr(fx, "_FRS_REPEAT_GUARD_FORCE", True)
    orig_dj = getattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False)
    orig_rb = getattr(fx._AUTO_SETTINGS, "risk_budget_shadow", False)
    orig_rg_min = getattr(fx._AUTO_SETTINGS, "frs_repeat_guard_minutes", 30)
    orig_ml_guard = getattr(fx._AUTO_SETTINGS, "min_lot_risk_guard", False)
    orig_ml_mult = getattr(fx._AUTO_SETTINGS, "min_lot_risk_mult", 1.25)
    monkeypatch.setenv("DECISION_JOURNAL_FILE", str(tmp_path / "dj.jsonl"))
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", None)
    yield
    with fx._FRS_REPEAT_LOCK:
        fx._FRS_REPEAT_SEEN.clear()
    fx._AUTO_SETTINGS.decision_journal_enabled = orig_dj
    fx._AUTO_SETTINGS.risk_budget_shadow = orig_rb
    fx._AUTO_SETTINGS.frs_repeat_guard_minutes = orig_rg_min
    fx._AUTO_SETTINGS.min_lot_risk_guard = orig_ml_guard
    fx._AUTO_SETTINGS.min_lot_risk_mult = orig_ml_mult
    fx._DECISION_JOURNAL = None


# ---------------------------------------------------------------------------
# 1. FRS SİNYAL KİMLİĞİ & REPEAT GUARD
# ---------------------------------------------------------------------------

def test_g1_same_bar_score_bump_and_price_move_blocked():
    """Aynı kapanmış mumda skor 3.9 -> 4.0 ve fiyat değişimi aynı kimliği üretir → 2. tetik bloklanır."""
    bar = 1766500200
    b1, r1, fp1 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0850, pip_size=0.0001, bar_ts=bar, score=3.9
    )
    assert b1 is False and r1 == "" and fp1

    b2, r2, fp2 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0895, pip_size=0.0001, bar_ts=bar, score=4.0
    )
    assert b2 is True
    assert r2 == "repeat_guard"
    assert fp2 == fp1


def test_g1_new_bar_allows_new_signal_and_pyramiding():
    """Yeni kapanmış mumda bar_ts değişir → yeni sinyal sayılır ve piramitlemeye izin verilir."""
    b1, _, fp1 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0850, pip_size=0.0001, bar_ts=1766500200, score=4.0
    )
    b2, r2, fp2 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0860, pip_size=0.0001, bar_ts=1766500500, score=4.0
    )
    assert b1 is False
    assert b2 is False and r2 == ""
    assert fp2 != fp1


def test_g1_parallel_race_condition_only_one_allowed():
    """Paralel iki istek aynı anda geldiğinde yalnızca BİRİ geçer, diğeri repeat_guard ile bloklanır."""
    bar = 1766500800
    results = []
    barrier = threading.Barrier(2)

    def _worker(score: float):
        barrier.wait(timeout=5)
        blocked, reason, fp = fx._frs_repeat_guard_block(
            "USDJPY", "SELL", price=157.20, pip_size=0.01, bar_ts=bar, score=score
        )
        results.append((blocked, reason, fp))

    t1 = threading.Thread(target=_worker, args=(3.9,))
    t2 = threading.Thread(target=_worker, args=(4.0,))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(results) == 2
    allowed_count = sum(1 for b, _, _ in results if not b)
    blocked_count = sum(1 for b, r, _ in results if b and r == "repeat_guard")
    assert allowed_count == 1
    assert blocked_count == 1


def test_g1_timeout_pending_send_prevents_duplicate_order():
    """Gönderim zaman aşımı (pending send / timeout) durumunda 2. tetik yine bloklanır (max 1 emir)."""
    fx._AUTO_SETTINGS.decision_journal_enabled = True
    bar = 1766501100
    calls = []

    async def _fake_open(*args, **kwargs):
        calls.append(args)
        return {"ok": False, "reason": "MT5 köprüsü yanıt zaman aşımı (pending)"}

    plan = {
        "symbol": "GBPUSD",
        "direction": "BUY",
        "entry_price": 1.2650,
        "sl_pips": 15.0,
        "tp_pips": 30.0,
        "atr_pips": 12.0,
        "score": 4.0,
        "note": "test timeout",
        "bar_ts": bar,
    }
    spec = {"pip_size": 0.0001, "pip_val": 10.0}

    with patch.object(fx, "open_scan_position", side_effect=_fake_open):
        opened1, skipped1 = [], []
        asyncio.run(ot._open_verified(fx, "GBPUSD", plan, spec, opened1, skipped1))
        opened2, skipped2 = [], []
        asyncio.run(ot._open_verified(fx, "GBPUSD", plan, spec, opened2, skipped2))

    assert len(calls) == 1  # Yalnız ilk deneme gönderime ulaştı; 2. deneme repeat_guard ile kesildi
    assert any("zaman aşımı" in s["reason"] for s in skipped1)
    assert any(s["reason"] == "repeat_guard" for s in skipped2)


def test_g1_restart_persists_repeat_guard_when_journal_enabled(tmp_path, monkeypatch):
    """Journal açıkken süreç restart edilse (_FRS_REPEAT_SEEN temizlense) bile aynı bar bloklanır."""
    fx._AUTO_SETTINGS.decision_journal_enabled = True
    bar = 1766501400
    plan = {
        "symbol": "EURUSD",
        "direction": "SELL",
        "entry_price": 1.0800,
        "sl_pips": 12.0,
        "tp_pips": 24.0,
        "atr_pips": 10.0,
        "score": 3.9,
        "note": "restart test",
        "bar_ts": bar,
    }
    spec = {"pip_size": 0.0001, "pip_val": 10.0}

    async def _ok_open(*args, **kwargs):
        return {"ok": True, "lots": 0.05, "risk_usd": 6.0, "cmd_id": "cmd-1"}

    with patch.object(fx, "open_scan_position", side_effect=_ok_open):
        opened1, skipped1 = [], []
        asyncio.run(ot._open_verified(fx, "EURUSD", plan, spec, opened1, skipped1))
        assert len(opened1) == 1

        # Restart simülasyonu: bellek içi tablo ve journal nesnesi sıfırlanır
        with fx._FRS_REPEAT_LOCK:
            fx._FRS_REPEAT_SEEN.clear()
        fx._DECISION_JOURNAL = None

        opened2, skipped2 = [], []
        asyncio.run(ot._open_verified(fx, "EURUSD", plan, spec, opened2, skipped2))
        assert len(opened2) == 0
        assert any(s["reason"] == "repeat_guard" for s in skipped2)


@pytest.mark.parametrize("bad_bar_ts", [None, "", "bozuk", 0, -100])
def test_g1_invalid_bar_ts_falls_back_to_price_bucket_without_dropping_guard(bad_bar_ts):
    """Eksik/bozuk/0/negatif bar_ts repeat guard'ı DÜŞÜRMEZ; fiyat-kova modunda yine korur."""
    # Doğrudan _frs_repeat_guard_block çağrısı
    b1, _, fp1 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0850, pip_size=0.0001, bar_ts=bad_bar_ts, score=3.9
    )
    b2, r2, fp2 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0850, pip_size=0.0001, bar_ts=bad_bar_ts, score=4.0
    )
    assert b1 is False
    assert b2 is True and r2 == "repeat_guard"
    assert fp1 == fp2 and fp1 != ""

    # Aynı kontrol: bar_ts=0 veya "bozuk" iken fiyat 10 pip kayarsa farklı kova üretmeli
    # (yani bar_ts=0 yanlışlıkla bar_ts moduna girip '0' hashlememeli!)
    b3, _, fp3 = fx._frs_repeat_guard_block(
        "EURUSD", "BUY", price=1.0950, pip_size=0.0001, bar_ts=bad_bar_ts, score=4.0
    )
    assert b3 is False and fp3 != fp1


def test_g1_opportunity_plan_corrupt_bar_ts_does_not_bypass_repeat_guard():
    """Plan içinde bozuk string bar_ts ('bozuk') olsa bile repeat guard atlanmamalı."""
    plan = {
        "symbol": "AUDUSD",
        "direction": "BUY",
        "entry_price": 0.6500,
        "sl_pips": 15.0,
        "tp_pips": 30.0,
        "atr_pips": 12.0,
        "score": 4.0,
        "note": "bad bar_ts",
        "bar_ts": "bozuk",
    }
    spec = {"pip_size": 0.0001, "pip_val": 10.0}
    calls = []

    async def _ok_open(*args, **kwargs):
        calls.append(args)
        return {"ok": True, "lots": 0.05, "risk_usd": 7.5, "cmd_id": f"cmd-{len(calls)}"}

    with patch.object(fx, "open_scan_position", side_effect=_ok_open):
        opened1, skipped1 = [], []
        asyncio.run(ot._open_verified(fx, "AUDUSD", plan, spec, opened1, skipped1))
        opened2, skipped2 = [], []
        asyncio.run(ot._open_verified(fx, "AUDUSD", plan, spec, opened2, skipped2))

    assert len(calls) == 1
    assert any(s["reason"] == "repeat_guard" for s in skipped2)


# ---------------------------------------------------------------------------
# 2. PİRAMİTLEME (L1 vs L2+)
# ---------------------------------------------------------------------------

def test_g2_l1_first_entry_and_l2_pyramid_rules():
    """L1 ilk giriş serbest; L2+ yalnız toplam PnL > 0 ve (kâr >= +$2 veya SL korumalı) iken izinli."""
    # L1: açık pozisyon yok (gate çağrılmaz, aynı yönde pozisyon yok)
    # L2+: toplam PnL > 0 ve >= +$2 -> İZİN
    ok_profit, _ = fx.pyramid_entry_gate(same_pnl=3.50, sl_protected_all=False)
    assert ok_profit is True

    # L2+: toplam PnL = 0.0 (başabaş) + SL korumalı olsa dahi -> RET
    ok_zero, reason_zero = fx.pyramid_entry_gate(same_pnl=0.0, sl_protected_all=True)
    assert ok_zero is False
    assert "pyramid_nonpositive_total" in reason_zero

    # L2+: toplam PnL < 0 + SL korumalı olsa dahi -> RET
    ok_neg, reason_neg = fx.pyramid_entry_gate(same_pnl=-1.20, sl_protected_all=True)
    assert ok_neg is False
    assert "pyramid_nonpositive_total" in reason_neg

    # L2+: toplam PnL = +1.50 (< +$2.00) ve SL korumasız -> RET (+$2 eşiği korunur)
    ok_low, reason_low = fx.pyramid_entry_gate(same_pnl=1.50, sl_protected_all=False)
    assert ok_low is False
    assert "+$2.00" in reason_low


# ---------------------------------------------------------------------------
# 3. İŞLEM BAZLI LOT & KÖPRÜ PARİTESİ
# ---------------------------------------------------------------------------

def test_g3_min_lot_risk_gate_xau_8_over_1287_and_both_sides():
    """8 / 1287 ≈ 0.006216 örneği ve minimumun iki yanı (altı/üstü) kontrolü."""
    fx._AUTO_SETTINGS.min_lot_risk_guard = True
    fx._AUTO_SETTINGS.min_lot_risk_mult = 1.25

    # Taban altı, risk bütçesini aşan: 8 / 1287 = 0.006216 -> 0.01 * 1287 = 12.87 > 1.25 * 8 = 10.0 -> RET
    raw = 8.0 / 1287.0
    ok_fail, reason, fl = fx.min_lot_risk_gate("XAUUSD", raw, 1287.0, 8.0, 1.25, min_lot=0.01)
    assert ok_fail is False
    assert "MINLOT_RISK" in reason
    assert fl == 0.01

    # Taban altı ama kabul edilebilir risk: 8 / 900 = 0.00889 -> 0.01 * 900 = 9.0 <= 10.0 -> İZİN
    ok_pass, _, _ = fx.min_lot_risk_gate("XAUUSD", 8.0 / 900.0, 900.0, 8.0, 1.25, min_lot=0.01)
    assert ok_pass is True

    # Taban üstü: 0.02 >= 0.01 -> kapı doğrudan İZİN
    ok_above, _, _ = fx.min_lot_risk_gate("XAUUSD", 0.02, 1287.0, 8.0, 1.25, min_lot=0.01)
    assert ok_above is True


@pytest.mark.parametrize("step,expected_grid", [
    (0.01, 0.13),
    (0.05, 0.10),
    (0.10, 0.10),
    (1.00, 1.00),
])
def test_g3_volume_step_grid_and_scan_lot_parity(step, expected_grid, monkeypatch):
    """Farklı volume_step (0.01, 0.05, 0.1, 1.0) değerlerinde backend + FRS ızgara uyumu."""
    min_v = 1.0 if step == 1.0 else step
    monkeypatch.setitem(fx.VOLUME_LIMITS, "TESTSYM", {"min": min_v, "step": step, "max": None, "src": "test"})
    req_lot = 1.37 if step == 1.0 else 0.13
    grid_lot = fx.round_lots_to_volume_grid("TESTSYM", req_lot)
    assert grid_lot == pytest.approx(expected_grid, abs=1e-6)

    # _scan_lot_size da aynı volume_step ızgarasına uymalı (ör. step=0.05 iken 0.13 değil 0.10 üretmeli)
    if step == 0.05:
        lots, err = fx._scan_lot_size("TESTSYM", sl_pips=10.0, balance=10000.0, pip_val=10.0)
        if lots is not None:
            steps = round((lots - min_v) / step, 6)
            assert abs(steps - round(steps)) < 1e-6, f"FRS lot {lots} step={step} ızgarası dışında!"


# ---------------------------------------------------------------------------
# 4. ÇIKIŞ KALICILIĞI & HESAP DEĞİŞİMİ
# ---------------------------------------------------------------------------

def test_g4_exit_profiles_account_switch_isolation(tmp_path, monkeypatch):
    """Hesap değiştiğinde (account_login farklı) eski exit_profiles.json yeni hesaba UYGULANMAMALI."""
    import mt5_bridge as br
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[77001] = {"be_pips": 18.0, "trail_pips": 25.0, "entry_atr_pips": 14.0}
    assert br.save_exit_profiles(account_login=11111111) is True

    # Hesap değişti (22222222) ama aynı ticket (77001) var!
    br.POSITION_EXITS.clear()
    restored = br.load_exit_profiles(live_tickets={77001}, account_login=22222222)
    assert restored == 0
    assert 77001 not in br.POSITION_EXITS


def test_g4_exit_profiles_corrupt_json_and_interrupted_tmp(tmp_path, monkeypatch):
    """Bozuk JSON, yarım .tmp dosyası, kapanmış bilet ve eksik pozisyon listesi güvenli (fail-open)."""
    import mt5_bridge as br
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    # 1) Yarım .tmp var, asıl dosya yok -> 0
    prof_file.with_suffix(".json.tmp").write_text("{yarim_kalmis", encoding="utf-8")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles(live_tickets={101}, account_login=11111111) == 0

    # 2) Bozuk JSON -> 0 (exception yok)
    prof_file.write_text("{bozuk json!!!", encoding="utf-8")
    assert br.load_exit_profiles(live_tickets={101}, account_login=11111111) == 0

    # 3) Kapanmış bilet filtrelenir, yalnız canlı bilet yüklenir
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[101] = {"be_pips": 15.0, "trail_pips": 20.0}
    br.POSITION_EXITS[102] = {"be_pips": 12.0, "trail_pips": 18.0}
    assert br.save_exit_profiles(account_login=11111111) is True

    br.POSITION_EXITS.clear()
    restored = br.load_exit_profiles(live_tickets={101}, account_login=11111111)
    assert restored == 1
    assert 101 in br.POSITION_EXITS and 102 not in br.POSITION_EXITS


# ---------------------------------------------------------------------------
# 5. PAKET DENETİMİ & EKSİK DOSYA KORUMA KAYBI
# ---------------------------------------------------------------------------

def test_g5_shadow_flags_defaults():
    """2026-12-24 kullanıcı onayı: decision_journal varsayılan AÇIK (yalnız
    kayıt; repeat guard journal ile kalıcı). risk_budget_shadow ise hâlâ
    kapalı varsayılmalı (kullanıcı ortak portföy risk yönetimi istemiyor)."""
    s = fx.ForexAutoPaperSettings()
    assert s.decision_journal_enabled is True
    assert s.risk_budget_shadow is False


def test_g5_missing_decision_journal_does_not_silently_drop_repeat_guard(monkeypatch):
    """decision_journal modülü eksik/import edilemez olsa bile repeat guard sessizce düşmemeli."""
    import app as app_pkg
    with monkeypatch.context() as m:
        m.delattr(app_pkg, "decision_journal", raising=False)
        m.setitem(sys.modules, "app.decision_journal", None)
        b1, _, fp1 = fx._frs_repeat_guard_block(
            "EURUSD", "BUY", price=1.0850, pip_size=0.0001, bar_ts=1766502000, score=4.0
        )
        b2, r2, fp2 = fx._frs_repeat_guard_block(
            "EURUSD", "BUY", price=1.0855, pip_size=0.0001, bar_ts=1766502000, score=4.0
        )
    assert b1 is False and fp1 != ""
    assert b2 is True and r2 == "repeat_guard" and fp2 == fp1


def test_g3_scan_lot_size_and_bridge_end_to_end_min_lot_parity(monkeypatch):
    """FRS _scan_lot_size: 8/1287 reddedilir, step=0.05 ızgarasına uyar ve köprüyle eşleşir."""
    fx._AUTO_SETTINGS.min_lot_risk_guard = True
    fx._AUTO_SETTINGS.min_lot_risk_mult = 1.25

    # 8 / 1287 ≈ 0.006216 senaryosu (balance=1000, eff_risk=0.8% -> risk=8.0, pip_val=10, sl=128.7)
    lots_fail, reason_fail = fx._scan_lot_size("XAUUSD", sl_pips=128.7, balance=1000.0, pip_val=10.0)
    assert lots_fail is None
    assert "MINLOT_RISK" in reason_fail

    # step=0.05 iken 0.13 gibi ara değer 0.10 ızgarasına düşmeli (köprü floor formülüyle aynı)
    monkeypatch.setitem(fx.VOLUME_LIMITS, "GRIDTEST", {"min": 0.05, "step": 0.05, "max": None, "src": "test"})
    lots_ok, reason_ok = fx._scan_lot_size("GRIDTEST", sl_pips=10.0, balance=1733.33, pip_val=10.0)
    assert reason_ok == "" and lots_ok is not None
    steps = round((lots_ok - 0.05) / 0.05, 6)
    assert abs(steps - round(steps)) < 1e-6


def test_g4_exit_profiles_missing_live_tickets_returns_zero(tmp_path, monkeypatch):
    """Eksik pozisyon listesi (live_tickets=None) durumunda yanlış pozisyona profil yüklenmez."""
    import mt5_bridge as br
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[88001] = {"be_pips": 16.0, "trail_pips": 22.0}
    assert br.save_exit_profiles(account_login=11111111) is True

    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles(live_tickets=None, account_login=11111111) == 0
    assert 88001 not in br.POSITION_EXITS


def test_g4_order_bridge_sync_backend_be_trail_and_s3_regression(tmp_path, monkeypatch):
    """Emir -> köprü POSITION_EXITS -> restart -> backend effective_exit_pips ve S3 çıkış regresyonu."""
    import mt5_bridge as br
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    # Emir açılışında köprüye gelen be_pips/trail_pips kaydedilir
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[99001] = {"be_pips": 18.0, "trail_pips": 26.0, "entry_atr_pips": 12.0}
    assert br.save_exit_profiles(account_login=33334444) is True

    # Köprü restart -> /sync sonrası backend'e giden pozisyon objesi
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles(live_tickets={99001}, account_login=33334444) == 1
    synced_pos = {
        "ticket": 99001,
        "symbol": "EURUSD",
        "be_pips": br.POSITION_EXITS[99001]["be_pips"],
        "trail_pips": br.POSITION_EXITS[99001]["trail_pips"],
    }
    spec = {"be_pips": 10.0, "trail_pips": 14.0}
    be_eff, tr_eff = fx.effective_exit_pips(synced_pos, spec)
    assert be_eff == 18.0 and tr_eff == 26.0

    # S3 çıkış regresyonu: pozisyon alanı yoksa spec fallback korunur
    s3_pos = {"ticket": 99002, "symbol": "BTCUSD", "entry_source": "s3_supertrend_rsi"}
    s3_spec = {"be_pips": 20.0, "trail_pips": 30.0}
    s3_be, s3_tr = fx.effective_exit_pips(s3_pos, s3_spec)
    assert s3_be == 20.0 and s3_tr == 30.0


def test_g5_clean_temp_copy_package_import_and_fake_mt5_integration():
    """Temiz geçici kopyada deploy paket listesiyle import ve sahte MT5 entegrasyon testi."""
    import subprocess
    repo_root = Path(__file__).resolve().parent.parent.parent
    with tempfile.TemporaryDirectory() as td:
        tmp_root = Path(td)
        shutil.copytree(repo_root / "backend" / "app", tmp_root / "backend" / "app",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (tmp_root / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_root / "scripts" / "mt5_bridge.py", tmp_root / "scripts" / "mt5_bridge.py")

        # İzlenmeyen kritik dosyaların kopyada mevcut olduğunu doğrula
        assert (tmp_root / "backend" / "app" / "decision_journal.py").exists()
        assert (tmp_root / "backend" / "app" / "risk_budget.py").exists()

        exit_file = tmp_root / "exit_profiles.json"
        script = (
            "import os, sys, types, unittest.mock; "
            f"sys.path.insert(0, r'{tmp_root / 'backend'}'); "
            f"sys.path.insert(0, r'{tmp_root / 'scripts'}'); "
            "fake_mt5 = unittest.mock.MagicMock(); "
            "fake_mt5.account_info.return_value = types.SimpleNamespace(login=12345678); "
            "sys.modules['MetaTrader5'] = fake_mt5; "
            "from app import decision_journal, risk_budget, opportunity_trades; "
            "from app.routers import forex as fx; "
            "assert fx.ForexAutoPaperSettings().decision_journal_enabled is True; "
            "assert fx.ForexAutoPaperSettings().risk_budget_shadow is False; "
            "import mt5_bridge as br; "
            f"os.environ['MT5_EXIT_PROFILES_PATH'] = r'{exit_file}'; "
            "br.POSITION_EXITS[55001] = {'be_pips': 14.0, 'trail_pips': 20.0}; "
            "assert br.save_exit_profiles(account_login=12345678) is True; "
            "br.POSITION_EXITS.clear(); "
            "assert br.load_exit_profiles(live_tickets={55001}, account_login=12345678) == 1; "
            "assert br.load_exit_profiles(live_tickets={55001}, account_login=99999999) == 0; "
            "print('CLEAN_COPY_OK')"
        )
        sub_env = os.environ.copy()
        sub_env["PYTHONUTF8"] = "1"
        sub_env["PYTHONIOENCODING"] = "utf-8"
        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(tmp_root),
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert res.returncode == 0, f"Temiz kopya entegrasyon hatası: {res.stderr}"
        assert "CLEAN_COPY_OK" in res.stdout
