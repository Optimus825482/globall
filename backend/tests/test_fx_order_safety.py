"""Forex emir g?venli?i: ayar yaz?m? ba?ar?s?zsa ?nceki ayarlar korunur."""
import asyncio

import pytest
from fastapi import HTTPException

from app.routers import forex as fx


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
