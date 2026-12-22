import asyncio
import time

import pytest
from fastapi import HTTPException

from app import portfolio_risk
from app.routers import forex as fx


@pytest.fixture
def demo(monkeypatch):
    settings = fx.ForexAutoPaperSettings(risk_gate_mode="enforce", risk_kill_switch=False)
    monkeypatch.setattr(fx, "_AUTO_SETTINGS", settings)
    state = {
        "connected": True, "auto_trade": True, "positions_valid": True,
        "last_ping": time.time(), "open_positions": [], "pending_commands": [],
        "account": {"login": 42, "server": "Demo", "balance": 1000, "equity": 1000},
    }
    monkeypatch.setattr(fx, "_MT5_STATE", state)
    return state


@pytest.mark.parametrize("failure", ["exception", "timeout", "missing_equity", "invalid_decision", "kill"])
def test_scan_refuses_entry_without_valid_portfolio_decision(monkeypatch, demo, failure):
    called = []

    async def risk(*args):
        called.append(True)
        if failure == "exception":
            raise RuntimeError("test")
        if failure == "timeout":
            raise TimeoutError
        return {"blocked": False}

    monkeypatch.setattr(portfolio_risk, "check_entry", risk)
    if failure == "missing_equity":
        del demo["account"]["equity"]
    if failure == "kill":
        fx._AUTO_SETTINGS.risk_kill_switch = True
    result = asyncio.run(fx.open_scan_position("EURUSD", "BUY", 12, 18, 8, 3, "test"))
    assert not result["ok"]
    assert not demo["pending_commands"]
    assert bool(called) is (failure not in {"missing_equity", "kill"})


def test_recent_tick_does_not_refresh_hour_old_indicators(monkeypatch):
    now = 3690
    bars = [{"time": t, "open": 1, "high": 2, "low": 1, "close": 2} for t in range(0, 3600, 300)]
    monkeypatch.setattr(fx, "_MIN_CLOSED_BARS_5M", 2)
    monkeypatch.setattr(fx, "_closed_broker_bars", lambda *args: bars)
    monkeypatch.setattr(fx, "_compute_technical_indicators", lambda *args, **kwargs: {"updated_at": now})
    monkeypatch.setattr(fx, "_TECHNICAL_CACHE", {})
    monkeypatch.setattr(fx, "_CLOSES_CACHE", {})
    monkeypatch.setattr(fx, "_PRICE_TS", {"EURUSD": now})
    fx._rebuild_tech_from_ticks("EURUSD")
    assert not fx._entry_indicator_bar_stale("EURUSD", now)
    fx._PRICE_TS["EURUSD"] = now + 3600
    fx._rebuild_tech_from_ticks("EURUSD")
    assert fx._entry_indicator_bar_stale("EURUSD", now + 3600)


def test_settings_write_failure_keeps_previous_settings(monkeypatch, tmp_path):
    before = fx._AUTO_SETTINGS
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("FOREX_SETTINGS_DISABLE_PERSIST", raising=False)
    monkeypatch.setattr(fx, "_settings_store_path", lambda: str(tmp_path / "missing" / "settings.json"))
    monkeypatch.setattr(fx, "_log_auto_decision", lambda *args, **kwargs: None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(fx.update_forex_auto_paper_settings({"allowed_symbols": ["EURUSD"]}))
    assert exc.value.status_code == 503
    assert fx._AUTO_SETTINGS is before


def test_settings_can_remove_audcad(monkeypatch):
    monkeypatch.setattr(fx, "_AUTO_SETTINGS", fx.ForexAutoPaperSettings(allowed_symbols=["EURUSD", "AUDCAD"]))
    monkeypatch.setattr(fx, "persist_settings", lambda settings: True)
    response = asyncio.run(fx.update_forex_auto_paper_settings({"allowed_symbols": ["EURUSD"]}))
    assert response["requested_settings"]["allowed_symbols"] == ["EURUSD"]
    assert response["settings"]["allowed_symbols"] == ["EURUSD"]
    assert response["persisted_settings"]["allowed_symbols"] == ["EURUSD"]
