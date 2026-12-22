"""Portföy maruziyeti ve büzülmüş isabet alt sınırı (risk kapısı kaldırıldıktan sonra kalan analitik)."""
import pytest

from app import portfolio_analytics as pa

PRICES = {"EURUSD": 1.10, "GBPUSD": 1.30, "USDJPY": 150.0, "XAUUSD": 4000.0, "BTCUSD": 80000.0}


def pos(sym="EURUSD", direction="BUY", lots=0.1, ticket=1):
    return {"ticket": ticket, "symbol": sym, "direction": direction, "lots": lots}


def test_legs_of_splits_fx_and_assets():
    assert pa.legs_of("EURJPY") == ("EUR", "JPY")
    assert pa.legs_of("XAUUSD") == ("XAU", "USD")
    assert pa.legs_of("BTCUSD") == ("BTC", "USD")


def test_exposure_matrix_nets_legs_across_pairs():
    positions = [pos("EURUSD", "BUY", 0.1), pos("GBPUSD", "BUY", 0.1, ticket=2), pos("XAUUSD", "BUY", 0.1, ticket=3)]
    m = pa.exposure_matrix(positions, PRICES)
    # USD kısa: EURUSD (11000) + GBPUSD (13000) + XAUUSD (0.1*100*4000=40000) satıcı bacağı
    assert m["legs"]["USD"] == pytest.approx(-(11000 + 13000 + 40000))
    assert m["legs"]["EUR"] == pytest.approx(11000) and m["usd_net"] < 0
    sell = pa.exposure_matrix([pos("EURUSD", "SELL", 0.1)], PRICES)
    assert sell["legs"]["EUR"] < 0 < sell["legs"]["USD"]


def test_exposure_reports_missing_prices():
    m = pa.exposure_matrix([pos("AUDUSD", "BUY")], PRICES)
    assert m["missing_prices"] == ["AUDUSD"] and m["legs"] == {}


def test_shrunk_win_rate_lower():
    assert pa.shrunk_win_rate_lower(0, 0) < 0.5
    assert pa.shrunk_win_rate_lower(60, 100) < 0.6
    assert pa.shrunk_win_rate_lower(60, 100) > pa.shrunk_win_rate_lower(6, 10)
