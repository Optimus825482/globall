"""P0 Görev 3 — köprü korumaları sentetik vaka takımı (2026-12-23 US2000/UK100/JP225).

test_bridge_safety.py / test_bridge_spec_parity.py'ye DOKUNULMADI; çakışmayı önlemek
için eksik vakalar bu bağımsız dosyada kilitlenir:

  * Endeks pip/tick: US2000/UK100/JP225 → pip_size=1.0, digits=2, point=0.01
    altında SL fiyat mesafesi hesabı (sl_pips=24 → fiyatla 24.0 puan mesafe).
  * Spread eşiği sınır davranışı: 3×spread'in ALTINDA → geçer; EŞİTİ → geçer
    (köprü satır 778/782: katı `<` → eşitlik red değildir, kural böyle belgelendi);
    ÜSTÜ (dar) → red.
  * Minimum lot: volume_min ALTINDAKİ istek red (sessiz yukarı yuvarlama yok).
    volume_step: köprüde VAR (satır 708 + 835-836; min_vol tabanlı adım ızgarasına
    aşağı hizalama) — hizalama davranışı test edildi.
  * FRS evren kilidi: OPPORTUNITY_UNIVERSE sabit seviyesinde US2000/UK100/JP225
    yasak; davranışsal (tarama) test: test_opportunity_trades.py:718.
"""
import importlib.util
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    # test_bridge_safety.py'deki köprü import kalıbı (MT5 import stub'i dahil).
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=SimpleNamespace(login=7, currency="USD", margin_mode=2))
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    for timeframe in ('M1', 'M3', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1'):
        setattr(broker, f'TIMEFRAME_{timeframe}', 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)
    # The standalone Windows bridge adjusts console encoding during import.
    with monkeypatch.context() as patches:
        patches.setattr(sys, "stdout", SimpleNamespace())
        spec = importlib.util.spec_from_file_location(
            "mt5_bridge_guards_cases", Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module._REAL_SPEC = module.get_symbol_trading_specs  # stub'lanmadan önceki gerçek fonksiyon
    module.COMMAND_JOURNAL = tmp_path / "commands.db"
    return module


@pytest.fixture
def opening():
    return {
        "id": str(uuid4()), "action": "OPEN_ORDER", "origin": "auto",
        "account_login": "7", "expires_at": time.time() + 60, "generation": "current",
        "symbol": "US2000", "direction": "BUY", "lots": 1.00,
        "risk_budget_usd": 12.0, "sl_pips": 24.0, "tp_pips": 45.0,
    }


@pytest.fixture
def settings():
    return {"auto_trade": True, "generation": "current", "positions_valid": True}


@pytest.fixture
def market(bridge, monkeypatch):
    broker = bridge.mt5
    monkeypatch.setattr(bridge, "resolve_mt5_symbol", lambda symbol: symbol)
    broker.symbol_select = Mock(return_value=True)
    broker.symbol_info = Mock(return_value=SimpleNamespace(
        volume_min=0.001, volume_step=0.001, volume_max=10.0, filling_mode=2,
        digits=5, point=0.00001, trade_stops_level=120,
    ))
    broker.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=1.1, ask=1.1001))
    broker.positions_get = Mock(return_value=())
    broker.order_calc_profit = Mock(side_effect=lambda *args: -130 * args[2])
    broker.last_error = Mock(return_value="timeout")
    for name in ("ORDER_TYPE_BUY", "ORDER_TYPE_SELL", "ORDER_FILLING_IOC",
                 "TRADE_ACTION_DEAL", "ORDER_TIME_GTC", "POSITION_TYPE_BUY"):
        setattr(broker, name, 0)
    return broker


def _use_real_spec(bridge, monkeypatch):
    """market fixture'ının spec stub'ını geri al; köprünün GERÇEK spec fonksiyonu çalışsın."""
    monkeypatch.setattr(bridge, "get_symbol_trading_specs", bridge._REAL_SPEC)


def _index_market(market, *, bid, ask, volume_min=1.0, volume_step=1.0):
    """2 basamaklı endeks mock'u: point=0.01, digits=2, stops_level=0."""
    market.symbol_info = Mock(return_value=SimpleNamespace(
        volume_min=volume_min, volume_step=volume_step, volume_max=10.0, filling_mode=2,
        digits=2, point=0.01, trade_stops_level=0,
    ))
    market.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=bid, ask=ask))


# ── Endeks pip/tick: SL fiyat mesafesi (pip_size=1.0, digits=2, point=0.01) ──

@pytest.mark.parametrize("symbol", ["US2000", "UK100", "JP225"])
def test_index_sl_price_distance_is_point_sized(bridge, market, monkeypatch, opening, settings, symbol):
    """sl_pips=24 → SL fiyatı bid'in 24.0 puan altında; min_stop_dist (5×point=0.05)
    ve spread eşiği mesafeyi sessizce genişletmez (3×spread vetosu yalnız DAR istekte)."""
    _use_real_spec(bridge, monkeypatch)
    _index_market(market, bid=18000.00, ask=18000.50)   # spread 0.5 → 3× eşiği 1.5 < 24 ✓
    cmd = {**opening, "id": str(uuid4()), "symbol": symbol, "sl_pips": 24.0, "tp_pips": 45.0}
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    result = bridge.execute_command(cmd, settings)
    market.order_send.assert_called_once()
    request = market.order_send.call_args.args[0]
    assert request["sl"] == pytest.approx(17976.00)   # 18000.00 − 24.0 puan
    assert request["tp"] == pytest.approx(18045.50)   # ask 18000.50 + 45.0 puan
    # 2 basamaklı fiyat (digits=2) — eski drift (pip_size 0.0001) olsaydı SL ~17999.9996 olurdu
    assert abs(request["sl"] - (18000.00 - 24.0)) < 1e-9
    assert result["status"] == "rejected"             # broker reddi; köprü kapısı değil


@pytest.mark.parametrize("symbol", ["US2000", "UK100", "JP225"])
def test_index_spec_is_point_sized_not_forex(bridge, symbol):
    """Endeks CFD spec'i asla forex `else` dalına (pip_size 0.0001) düşmesin."""
    spec = bridge.get_symbol_trading_specs(symbol)
    assert spec["pip_size"] == pytest.approx(1.0)
    assert spec["digits"] == 2
    assert spec["pip_val"] == pytest.approx(1.0)


# ── Spread eşiği sınır davranışı (kod: katı `<` → eşitlik geçer) ─────────────

def _spread_setup(bridge, market, monkeypatch, spread_points):
    """US2000 + gerçek spec; spread `spread_points` puan olan tick."""
    _use_real_spec(bridge, monkeypatch)
    bid = 18000.00
    _index_market(market, bid=bid, ask=bid + spread_points)   # spread=1.0 → 3× eşiği 3.0


def test_spread_gate_below_threshold_passes(bridge, market, monkeypatch, opening, settings):
    """SL, 3×spread eşiğinin ÜSTÜNDE → geçer (eşik: spread 1.0 → min 3.0; SL 4.0)."""
    _spread_setup(bridge, market, monkeypatch, spread_points=1.0)
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    cmd = {**opening, "id": str(uuid4()), "sl_pips": 4.0, "tp_pips": 10.0}
    result = bridge.execute_command(cmd, settings)
    market.order_send.assert_called_once()
    request = market.order_send.call_args.args[0]
    assert request["sl"] == pytest.approx(18000.00 - 4.0)   # bid − 4.0 puan
    assert result["status"] == "rejected"                    # broker reddi; köprü kapısı değil


def test_spread_gate_equal_threshold_passes(bridge, market, monkeypatch, opening, settings):
    """SL tam olarak 3×spread'e eşit (3.0 == eşik) → KABUL.

    Sınır davranışı koddaki işaretle uyumlu: köprü satır 778/782 katı `<` kullanır;
    `sl < min_sl` değil → eşitlik vetoya takılmaz. (Gevşek `<=` olsaydı red beklerdik.)
    """
    _spread_setup(bridge, market, monkeypatch, spread_points=1.0)   # eşik 3.0
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    cmd = {**opening, "id": str(uuid4()), "sl_pips": 3.0, "tp_pips": 10.0}
    result = bridge.execute_command(cmd, settings)
    market.order_send.assert_called_once()
    assert market.order_send.call_args.args[0]["sl"] == pytest.approx(18000.00 - 3.0)
    assert result["status"] == "rejected"                    # broker reddi; köprü kapısı değil


def test_spread_gate_above_threshold_rejects(bridge, market, monkeypatch, opening, settings):
    """SL, 3×spread eşiğinin ALTINDA → emir GÖNDERİLMEZ (sessiz genişletme yok)."""
    _spread_setup(bridge, market, monkeypatch, spread_points=1.0)   # eşik 3.0
    cmd = {**opening, "id": str(uuid4()), "sl_pips": 2.0, "tp_pips": 10.0}
    result = bridge.execute_command(cmd, settings)
    assert result["success"] is False
    assert "SL spread'e göre çok dar" in result["error"]
    assert "min 3x" in result["error"]
    market.order_send.assert_not_called()


# ── Minimum lot ve lot adımı ─────────────────────────────────────────────────

def test_lot_below_volume_min_is_rejected(bridge, market, monkeypatch, opening, settings):
    """volume_min ALTINDAKİ istek red edilir; yukarı yuvarlanmaz (risk sessiz büyümez)."""
    _use_real_spec(bridge, monkeypatch)
    _index_market(market, bid=18000.00, ask=18000.50, volume_min=0.10, volume_step=0.01)
    cmd = {**opening, "id": str(uuid4()), "lots": 0.05}
    result = bridge.execute_command(cmd, settings)
    assert result["success"] is False
    assert "istenen lot broker minimumunun altında" in result["error"]
    assert "istenen=0.05" in result["error"] and "min=0.1" in result["error"]
    market.order_send.assert_not_called()


@pytest.mark.parametrize("volume_min,volume_step,lots,expected", [
    # min_vol tabanlı adım ızgarası: lots = min + floor((lots−min)/step)×step
    (1.00, 1.00, 2.50, 2.00),   # adım ızgarasına AŞAĞI hizalanır (2.5 → 2.0)
    (0.10, 0.03, 0.20, 0.19),   # 0.20 → 0.10 + 3×0.03 = 0.19
    (0.10, 0.01, 0.25, 0.25),   # ızgarada kalır
])
def test_lot_is_aligned_to_volume_step_grid(bridge, market, monkeypatch, opening, settings,
                                            volume_min, volume_step, lots, expected):
    """volume_step kontrolü köprüde VAR (satır 708 + 835-836): lot min_vol tabanlı
    adım ızgarasına hizalanır; ızgara dışı hacim broker'a ham gönderilmez."""
    _use_real_spec(bridge, monkeypatch)
    _index_market(market, bid=18000.00, ask=18000.50,
                  volume_min=volume_min, volume_step=volume_step)
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    cmd = {**opening, "id": str(uuid4()), "lots": lots}
    result = bridge.execute_command(cmd, settings)
    market.order_send.assert_called_once()
    assert market.order_send.call_args.args[0]["volume"] == pytest.approx(expected)
    assert result["status"] == "rejected"                    # broker reddi; köprü kapısı değil


# ── FRS evren kilidi (sabit seviyesi; davranışsal test: test_opportunity_trades.py:718) ──

def test_frs_universe_excludes_index_symbols():
    """US2000/UK100/JP225 (+ diğer endeksler) FRS tarama evreninde OLMAMALI.

    OPPORTUNITY_UNIVERSE sabit listede kilitli; tarama davranışının kendisi
    `test_opportunity_trades.py::test_run_periodic_opportunity_scan_narrows_universe_to_fixed_list`
    ile kilitli. Bu test yalnız sabitin kaymadığını (drift) denetler.
    """
    from app import opportunity_trades as ot

    for sym in ("US2000", "UK100", "JP225", "DE40", "HK50", "SWI20", "GER40", "NAS100"):
        assert sym not in ot.OPPORTUNITY_UNIVERSE, f"{sym} FRS evrenine girdi"
