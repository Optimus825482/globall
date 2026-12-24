"""COZUMLER6 — Gemini Hydrogen Regresyon ve Kapsamlı Doğrulama Testleri (t27).

Görev 1: `scripts/mt5_bridge.py` — `load_exit_profiles` / `save_exit_profiles`
  eksik hesap kimliği, broker server bağlama, ertelenmiş tek seferlik geri
  yükleme ve dosya koruma.
Görev 2: `backend/app/routers/forex.py` — `round_lots_to_volume_grid` yukarı
  yuvarlama açığı, ham lot vs izinli min-lot ayrımı, motor ve FRS yolları.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
_ROOT_DIR = Path(__file__).resolve().parents[2]
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.routers import forex as fx  # noqa: E402


def _load_bridge_with_mock_mt5(monkeypatch, account_obj=None, positions=None):
    """`scripts/mt5_bridge.py` modülünü sahte MetaTrader5 adaptörüyle izole yükler."""
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=account_obj)
    broker.positions_get = Mock(return_value=positions if positions is not None else [])
    broker.symbol_info = Mock(return_value=None)
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    broker.POSITION_TYPE_BUY = 0
    broker.POSITION_TYPE_SELL = 1
    for tf in ("M1", "M3", "M5", "M15", "M30", "H1", "H4", "D1"):
        setattr(broker, f"TIMEFRAME_{tf}", 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)

    bridge_path = _ROOT_DIR / "scripts" / "mt5_bridge.py"
    spec = importlib.util.spec_from_file_location("mt5_bridge_t27_test", str(bridge_path))
    mod = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", SimpleNamespace(write=lambda *a, **kw: None, flush=lambda: None))
        spec.loader.exec_module(mod)
    return mod, broker


# ═══════════════════════════════════════════════════════════════════════════════
# GÖREV 1: mt5_bridge.py — Eksik Hesap Kimliği, Server Bağlama ve Ertelenmiş Yükleme
# ═══════════════════════════════════════════════════════════════════════════════

def test_g1_missing_account_identity_must_not_load(tmp_path, monkeypatch):
    """ZORUNLU REGRESYON: A hesabı özetiyle bilet #42 (BE=10) kaydedilir.
    `mt5.account_info()` None ve `account_login` verilmemişken `load_exit_profiles({42})`
    0 dönmeli, dosyayı bozmamalı ve POSITION_EXITS'e yüklememelidir.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=100042, server="BrokerA-Live", currency="USD", margin_mode=2),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 16.0}
    assert br.save_exit_profiles() is True
    raw_before = prof_file.read_text(encoding="utf-8")

    # Bağlantı kesildi / hesap kimliği yok
    broker.account_info.return_value = None
    br.POSITION_EXITS.clear()
    loaded = br.load_exit_profiles({42})
    assert loaded == 0, f"Eksik hesap kimliğinde 0 bekleniyordu, {loaded} yüklendi!"
    assert 42 not in br.POSITION_EXITS
    assert prof_file.read_text(encoding="utf-8") == raw_before


def test_g1_a_account_switch_a_to_b(tmp_path, monkeypatch):
    """(a) Hesap değişimi (A → B): A hesabının profili B hesabına yüklenmez."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=111111, server="BrokerA-Live"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 15.0}
    assert br.save_exit_profiles() is True

    # B hesabına geçildi
    broker.account_info.return_value = SimpleNamespace(login=222222, server="BrokerA-Live")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42}) == 0
    assert 42 not in br.POSITION_EXITS


@pytest.mark.parametrize("bad_login", [None, "", "0", 0, "   "])
def test_g1_b_empty_or_zero_identity_defers_and_preserves(tmp_path, monkeypatch, bad_login):
    """(b) Boş veya '0' kimlikte yükleme ertelenir (0), mevcut POSITION_EXITS silinmez."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=123456, server="BrokerA-Live"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 15.0}
    assert br.save_exit_profiles() is True

    # Bellek-içi başka bir canlı pozisyon korunmalı, dosya bozulmamalı
    broker.account_info.return_value = None
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[99] = {"be_pips": 12.0, "trail_pips": 20.0}
    raw_before = prof_file.read_text(encoding="utf-8")

    loaded = br.load_exit_profiles({42, 99}, account_login=bad_login)
    assert loaded == 0
    assert 42 not in br.POSITION_EXITS
    assert br.POSITION_EXITS[99]["be_pips"] == pytest.approx(12.0)
    assert prof_file.read_text(encoding="utf-8") == raw_before


def test_g1_c_same_login_different_broker_server_isolated(tmp_path, monkeypatch):
    """(c) Aynı login (123456) ama farklı broker server ('BrokerA-Live' vs 'BrokerB-Demo')
    farklı account_hash üretmeli ve birbirinin profilini yüklememelidir."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=123456, server="BrokerA-Live"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 18.0}
    assert br.save_exit_profiles() is True

    # Aynı login, farklı server
    broker.account_info.return_value = SimpleNamespace(login=123456, server="BrokerB-Demo")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42}) == 0
    assert 42 not in br.POSITION_EXITS

    # Aynı login, aynı server geri gelince yüklenir
    broker.account_info.return_value = SimpleNamespace(login=123456, server="BrokerA-Live")
    assert br.load_exit_profiles({42}) == 1
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(10.0)


def test_g1_c_legacy_v1_login_only_backward_compatibility(tmp_path, monkeypatch):
    """(c-compat) Eski v1 formatı (account_server_bound yok, yalnız login hash'li)
    aynı login'le uyumlu kalır; ancak v2 server-bağlı dosya server bilinmeden yüklenmez."""
    import hashlib

    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=123456, server="BrokerA-Live"),
    )
    legacy_hash = hashlib.sha256(b"123456").hexdigest()[:16]
    prof_file.write_text(
        json.dumps({
            "version": 1,
            "account_hash": legacy_hash,
            "account_masked": "#…3456",
            "exits": {"42": {"be_pips": 11.0, "trail_pips": 19.0}},
        }),
        encoding="utf-8",
    )
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42}) == 1
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(11.0)


def test_g1_d_ticket_collision_across_accounts(tmp_path, monkeypatch):
    """(d) Farklı hesapta aynı ticket #42 çakışması izole edilir."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=555001, server="Srv1"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 14.0}
    assert br.save_exit_profiles() is True

    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42}) == 0
    assert 42 not in br.POSITION_EXITS


def test_g1_e_disconnect_reconnect_pending_restore_once(tmp_path, monkeypatch):
    """(e) Bağlantı kesintisi: açılışta account_info() None → 0 ve pending restore.
    Sonradan kimlik + pozisyon geri gelince check_and_apply_dynamic_exits yalnız BİR KEZ
    geri yükler; sonrasında canlı bellekte yapılan değişiklik üzerine ezilmez."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=888001, server="Live1"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 16.0}
    assert br.save_exit_profiles() is True

    # Restart simülasyonu: başlangıçta account_info None
    br.POSITION_EXITS.clear()
    broker.account_info.return_value = None
    assert br.load_exit_profiles({42}) == 0
    assert 42 not in br.POSITION_EXITS

    # Bağlantı geri geldi, ticket #42 açık
    broker.account_info.return_value = SimpleNamespace(login=888001, server="Live1")
    pos42 = SimpleNamespace(ticket=42, symbol="XAUUSD", comment="SYSA")
    broker.positions_get.return_value = [pos42]
    br.check_and_apply_dynamic_exits(14.0, 20.0)
    assert 42 in br.POSITION_EXITS
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(10.0)

    # Canlıda bellek-içi profil güncellenir; sonraki döngüde dosyadan tekrar ezilmemeli
    br.POSITION_EXITS[42]["be_pips"] = 22.0
    br.check_and_apply_dynamic_exits(14.0, 20.0)
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(22.0)


def test_g1_f_legacy_format_without_account_hash_rejected(tmp_path, monkeypatch):
    """(f) `account_hash` içermeyen eski/eksik dosya biçimi yanlış hesaba uygulanmaz, dosya bozulmaz."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    legacy_payload = json.dumps({
        "version": 0,
        "profiles": {"42": {"be_pips": 10.0}},
        "exits": {"42": {"be_pips": 10.0, "trail_pips": 15.0}},
    })
    prof_file.write_text(legacy_payload, encoding="utf-8")

    br, _ = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=777001, server="Live1"),
    )
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42}) == 0
    assert 42 not in br.POSITION_EXITS
    assert prof_file.read_text(encoding="utf-8") == legacy_payload


def test_g1_g_save_with_unknown_identity_preserves_existing_file(tmp_path, monkeypatch):
    """(g) Bilinmeyen kimlikle save_exit_profiles() mevcut dosyayı ezmez ve False döner."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=999001, server="Live1"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 15.0}
    assert br.save_exit_profiles() is True
    raw_before = prof_file.read_text(encoding="utf-8")

    # Bağlantı koptu, account_info None; save_exit_profiles çağrısı dosyayı bozmamalı
    broker.account_info.return_value = None
    br.POSITION_EXITS.clear()
    assert br.save_exit_profiles() is False
    assert prof_file.read_text(encoding="utf-8") == raw_before


# ═══════════════════════════════════════════════════════════════════════════════
# GÖREV 2: forex.py — round_lots_to_volume_grid Yukarı Yuvarlama Açığı & Akışlar
# ═══════════════════════════════════════════════════════════════════════════════

def test_g2_round_lots_never_rounds_up_below_min():
    """ZORUNLU REGRESYON: `round_lots_to_volume_grid('XAUUSD', 0.006216)` miktarı
    0.01'e ARTIRMAMALIDIR (taban altı ham lot → 0.0, ≤ 0.006216)."""
    out = fx.round_lots_to_volume_grid("XAUUSD", 0.006216)
    assert out <= 0.006216
    assert out == pytest.approx(0.0)


def test_g2_allow_min_floor_explicit_separation():
    """Ham lot (allow_min_floor=False, default) ile izinli min-lot (allow_min_floor=True) ayrımı."""
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.006216, allow_min_floor=False) == pytest.approx(0.0)
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.006216, allow_min_floor=True) == pytest.approx(0.01)
    # Tavan tabanın altındaysa allow_min_floor=True bile tavanı aşmaz → 0.0
    assert fx.round_lots_to_volume_grid("US2000", 0.3, lot_ceiling=0.5, allow_min_floor=True) == pytest.approx(0.0)


def test_g2_8usd_1287_no_order_engine_and_frs(monkeypatch):
    """(b) 8 USD / 1287 örneğinde hem motor hem FRS yolunda emir üretilmez."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "min_lot_risk_guard", True, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "min_lot_risk_mult", 1.25, raising=False)

    # 1) Motor yolu: _minlot_risk_gate_for_candidate reddeder
    raw_unrounded = 8.0 / 1287.0  # 0.006216
    ok, reason, _ = fx._minlot_risk_gate_for_candidate("XAUUSD", raw_unrounded, 1287.0, 8.0)
    assert ok is False and "MINLOT_RISK" in reason

    # 2) Guard kapalı olsa bile grid tek başına 0.006216'yı 0.01'e çekmez (0.0 döner → emir yok)
    assert fx.round_lots_to_volume_grid("XAUUSD", raw_unrounded) == pytest.approx(0.0)

    # 3) FRS yolu: _scan_lot_size None döner
    # risk_usd = 8.0 için balance=1000, eff_risk_pct=0.8% -> risk_usd=8.0
    monkeypatch.setattr(fx, "SCAN_RISK_PCT", 0.8)
    lots, err = fx._scan_lot_size("XAUUSD", sl_pips=128.7, balance=1000.0, pip_val=10.0)
    assert lots is None and "MINLOT_RISK" in err


def test_g2_8usd_900_valid_min_lot_not_rejected(monkeypatch):
    """(c) Geçerli minimum lot (8 USD / 900 → $9.00 <= $10.00) reddedilmez; lot = 0.01 korunur."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "min_lot_risk_guard", True, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "min_lot_risk_mult", 1.25, raising=False)
    monkeypatch.setattr(fx, "SCAN_RISK_PCT", 0.8)

    raw_unrounded = 8.0 / 900.0  # 0.008889
    ok, reason, floor = fx._minlot_risk_gate_for_candidate("XAUUSD", raw_unrounded, 900.0, 8.0)
    assert ok is True and reason == "" and floor == pytest.approx(0.01)

    # Motor yolundaki akış: gate izinli → floor'a çekilir → risk_norm → grid
    mt5_lots = fx.round_lots_to_volume_grid("XAUUSD", raw_unrounded, lot_ceiling=0.06, allow_min_floor=True)
    assert mt5_lots == pytest.approx(0.01)
    mt5_lots, risk_skip = fx.apply_risk_normalization("XAUUSD", mt5_lots, 90.0, 10.0, 8.0)
    assert risk_skip is False and mt5_lots == pytest.approx(0.01)
    mt5_lots = fx.round_lots_to_volume_grid("XAUUSD", mt5_lots, lot_ceiling=0.06)
    assert mt5_lots == pytest.approx(0.01)

    # FRS yolu: _scan_lot_size 0.01 üretir
    lots, err = fx._scan_lot_size("XAUUSD", sl_pips=90.0, balance=1000.0, pip_val=10.0)
    assert lots == pytest.approx(0.01) and err == ""


@pytest.mark.parametrize("step,min_v,inputs", [
    (0.01, 0.01, [0.001, 0.006216, 0.01, 0.019, 0.0235, 0.139]),
    (0.05, 0.05, [0.01, 0.049, 0.05, 0.09, 0.13, 0.19]),
    (0.10, 0.10, [0.05, 0.099, 0.10, 0.19, 0.37]),
    (1.00, 1.00, [0.3, 0.99, 1.0, 1.37, 2.9]),
])
def test_g2_d_ceiling_and_steps_never_increase_amount(step, min_v, inputs, monkeypatch):
    """(d) Tavan ve farklı broker adımlarında (0.01, 0.05, 0.10, 1.0) basamak yuvarlaması
    hiçbir durumda miktarı artırmaz."""
    monkeypatch.setitem(fx.VOLUME_LIMITS, "T27SYM", {"min": min_v, "step": step, "max": None, "src": "test"})
    for req in inputs:
        out = fx.round_lots_to_volume_grid("T27SYM", req)
        assert out <= req + 1e-9, f"step={step}, req={req} → out={out} miktarı artırdı!"
        if req < min_v:
            assert out == pytest.approx(0.0)
        else:
            steps = (out - min_v) / step
            assert abs(steps - round(steps)) < 1e-6

    # Tavan koruması
    ceil = min_v + step * 2.0
    assert fx.round_lots_to_volume_grid("T27SYM", ceil + step * 5.0, lot_ceiling=ceil) <= ceil + 1e-9
