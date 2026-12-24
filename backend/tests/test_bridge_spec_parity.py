"""Köprü spec parite kilidi: scripts/mt5_bridge.py ↔ backend forex.get_symbol_trading_specs.

2026-12-23 US2000/UK100 olayı: köprüde endeks dalı YOKTU; semboller forex `else`
dalına düşüyordu (pip_size 0.0001, pip_val 10.0) ve SL broker min stop 0.05 point'a
çakılıp TP spread içinde kalıyordu (26 işlem 1–8 sn'de kapandı). Backend'deki
(forex.py:3339) endeks dalı köprüye aynen taşındı; bu test tüm sembol evreninde
pip_size / digits / pip_val eşitliğini kilitler (drift → kırmızı).
"""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest


PARITY_SYMBOLS = ["US2000", "UK100", "JP225", "DE40", "HK50", "SWI20", "GER40",
                  "US30", "USTEC", "XAUUSD", "BTCUSD", "EURUSD", "USDJPY"]


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    # test_bridge_safety.py'deki köprü import kalıbı (MT5 import stub'i dahil)
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=SimpleNamespace(login=7, currency="USD", margin_mode=2))
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    for timeframe in ('M1', 'M3', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1'):
        setattr(broker, f'TIMEFRAME_{timeframe}', 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)
    # t20 P1 Görev 3: çıkış planı kalıcılığı testte repo outputs'a yazmasın (hermetik).
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(tmp_path / "exit_profiles.json"))
    # The standalone Windows bridge adjusts console encoding during import.
    with monkeypatch.context() as patches:
        patches.setattr(sys, "stdout", SimpleNamespace())
        spec = importlib.util.spec_from_file_location(
            "mt5_bridge_spec_parity", Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("symbol", PARITY_SYMBOLS)
def test_bridge_and_backend_specs_agree(bridge, symbol):
    from app.routers import forex as fx

    backend = fx.get_symbol_trading_specs(symbol)
    script = bridge.get_symbol_trading_specs(symbol)
    for key in ("pip_size", "digits", "pip_val"):
        assert script[key] == pytest.approx(backend[key]), (
            f"{symbol}.{key}: köprü {script[key]} != backend {backend[key]} (spec drift)"
        )


@pytest.mark.parametrize("symbol", ["US2000", "UK100", "JP225", "DE40", "HK50", "SWI20", "GER40"])
def test_index_symbols_use_point_sized_pips(bridge, symbol):
    """Endeks CFD'leri asla forex `else` dalına (pip_size 0.0001) düşmesin."""
    spec = bridge.get_symbol_trading_specs(symbol)
    assert spec["pip_size"] == 1.0
    assert spec["digits"] == 2
    assert spec["pip_val"] == 1.0
