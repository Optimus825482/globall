"""risk_budget.py testleri — COZUMLER.md P0 Görev B (gölge modül).

Çalıştırma:
    cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_risk_budget.py -q"
"""
from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

# Depo kökünden çalıştırma (`backend\venv\Scripts\python.exe -m pytest backend\tests\...`)
# `app` paketini bulabilsin diye backend dizini sys.path'e eklenir.
_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.risk_budget import (
    DEFAULT_MAX_DAY_LOSS_USD,
    RiskBudgetManager,
    RiskRequest,
    cluster_keys,
    day_key,
    evaluate_day_loss_breaker,
    floor_lots,
    simulate,
)

DAY0 = 1_700_000_000.0  # sabit epoch (UTC gündüz)


def _req(**over) -> RiskRequest:
    base = dict(
        symbol="EURUSD", direction="SELL", balance=1000.0, channel="FRS",
        ts=DAY0, sl_pips=10.0, pip_val=10.0, entry_price=1.1000,
        commission_per_lot=0.0,
    )
    base.update(over)
    return RiskRequest(**base)


# --------------------------------------------------------------------------- küme haritası

def test_cluster_keys_usd_grouping():
    # 23 Ara gözlemi: USDJPY BUY ile EURUSD/GBPUSD/NZDUSD SELL → aynı USD-LONG kümesi
    assert "USD-LONG" in cluster_keys("USDJPY", "BUY")
    assert "USD-LONG" in cluster_keys("EURUSD", "SELL")
    assert "USD-LONG" in cluster_keys("GBPUSD", "SELL")
    assert "USD-LONG" in cluster_keys("NZDUSD", "SELL")
    assert "USD-LONG" in cluster_keys("USDCHF", "BUY")
    assert "USD-SHORT" in cluster_keys("EURUSD", "BUY")
    # USD-dışı çaprazlar USD tavanına katılmaz
    assert "USD-LONG" not in cluster_keys("EURJPY", "SELL")
    # XAU gölge USD karşıtlığı (~)
    assert cluster_keys("XAUUSD", "BUY")[1] == "USD-SHORT~"


# --------------------------------------------------------------------------- lot

def test_floor_lots_rounds_down():
    assert floor_lots(0.037, 0.01, 0.01) == pytest.approx(0.03)
    assert floor_lots(0.019, 0.01, 0.01) == pytest.approx(0.01)
    assert floor_lots(0.155, 0.05, 0.10) == pytest.approx(0.15)
    assert floor_lots(0.05, 0.05, 0.10) == pytest.approx(0.05)


# --------------------------------------------------------------------------- atomiklik

def test_atomic_two_concurrent_requests_cannot_exceed_limit():
    """2+ eşzamanlı istek toplamı limiti aşamaz (atomik rezerv)."""
    mgr = RiskBudgetManager(total_cap_pct=0.01)  # toplam tavan: bakiyenin %1'i = $10
    lock = threading.Lock()
    accepted: list[float] = []

    def worker(i: int) -> None:
        res = mgr.reserve_budget(
            {"balance": 1000.0, "day_realized": 0.0},
            _req(symbol="USDJPY", direction="BUY", sl_pips=10.0, pip_val=10.0,
                 lots_planned=0.03, risk_budget_usd=100.0),  # 0.03 × 100 = $3 risk
        )
        with lock:
            if res.ok:
                accepted.append(res.planned_risk_usd)

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(worker, range(10)))

    # $3'lük 10 istek → en fazla 3'ü geçebilir (toplam ≤ $10)
    assert sum(accepted) <= 10.0 + 1e-9
    assert len(accepted) <= 3
    assert mgr.total_usage(day_key(DAY0)) == pytest.approx(sum(accepted))


# --------------------------------------------------------------------------- küme tavanı

def test_cluster_cap_blocks_third_usd_long_but_not_other_cluster():
    mgr = RiskBudgetManager(cluster_caps={"USD-LONG": 0.05})  # %5 = $50
    r1 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="USDJPY", direction="BUY", lots_planned=0.2,
                                                      risk_budget_usd=1000.0))  # $20
    assert r1.ok
    r2 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="EURUSD", direction="SELL", lots_planned=0.2,
                                                      risk_budget_usd=1000.0))  # $20
    assert r2.ok
    # 3. USD-LONG istek: $20 + $20 + $20 > $50 → RED
    r3 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="GBPUSD", direction="SELL", lots_planned=0.2,
                                                      risk_budget_usd=1000.0))
    assert not r3.ok and r3.reason_code == "CLUSTER_CAP"
    # USD-dışı küme etkilenmez
    r4 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="EURJPY", direction="SELL", lots_planned=0.2,
                                                      risk_budget_usd=1000.0))
    assert r4.ok


# --------------------------------------------------------------------------- min-lot red

def test_min_lot_over_budget_rejects_candidate():
    # Küçük bakiye + geniş stop: taban 0.01 lot riski bütçenin 2 katını (hard mult) aşıyor
    mgr = RiskBudgetManager()
    res = mgr.reserve_budget(
        {"balance": 100.0},
        _req(symbol="XAUUSD", direction="SELL", lots_planned=0.01,
             sl_pips=200.0, pip_val=10.0),  # 0.01 × 200 × 10 = $20 > $100×1%×2 = $2
    )
    assert not res.ok
    assert res.reason_code == "MIN_LOT_OVER_BUDGET"
    assert res.planned_risk_usd == pytest.approx(20.0)


def test_min_lot_within_hard_mult_is_allowed():
    # Taban lot riski bütçenin ≤ RISK_HARD_MULT katı → izin (mevcut canlı davranış)
    mgr = RiskBudgetManager()
    res = mgr.reserve_budget(
        {"balance": 1000.0},
        _req(symbol="XAUUSD", direction="SELL", lots_planned=0.01,
             sl_pips=150.0, pip_val=10.0),  # $15 ≤ $1000×1%×2 = $20
    )
    assert res.ok and res.lots == pytest.approx(0.01)


# --------------------------------------------------------------------------- eksik bilgi ret

def test_missing_fields_gives_explicit_rejection():
    mgr = RiskBudgetManager()
    for over, code in [
        ({"sl_pips": None}, "MISSING_SL_PIPS"),
        ({"pip_val": None}, "MISSING_PIP_VAL"),
        ({"symbol": None}, "MISSING_SYMBOL"),
        ({"balance": None}, "MISSING_BALANCE"),
        ({"ts": None}, "MISSING_TS"),
        ({"direction": "LONG"}, "MISSING_DIRECTION"),
    ]:
        res = mgr.reserve_budget({"balance": 1000.0}, _req(**over))
        assert not res.ok
        assert res.reason_code == code
        assert res.missing_fields  # açık alan listesi boş olamaz


# --------------------------------------------------------------------------- günlük fren

def test_day_breaker_blocks_and_resets_next_day():
    mgr = RiskBudgetManager(breaker={"max_day_loss_usd": -75.0})
    # Gün 1: realize −80 → ret
    res = mgr.reserve_budget(
        {"balance": 800.0, "day_realized": -80.0, "sym_day_sl": 0, "sym_day_pnl": 0.0},
        _req(ts=DAY0),
    )
    assert not res.ok and res.reason_code == "DAY_BREAKER"
    # Gün 2 (UTC gün sıfırlama): aynı realize ile yeni gün → geçer
    res2 = mgr.reserve_budget(
        {"balance": 800.0, "day_realized": 0.0, "sym_day_sl": 0, "sym_day_pnl": 0.0},
        _req(ts=DAY0 + 86400.0),
    )
    assert res2.ok
    assert day_key(DAY0) != day_key(DAY0 + 86400.0)


def test_day_breaker_broker_day_boundary():
    # Broker günü (offset +3): 01:00 UTC broker gününde; 21:00 UTC broker ertesi güne sarkar
    daystart = DAY0 - (DAY0 % 86400)
    t_early = daystart + 1 * 3600          # 01:00 UTC → broker 04:00 (aynı broker günü)
    t_late = daystart + 21 * 3600          # 21:00 UTC → broker ertesi gün 00:00
    assert day_key(t_early, "utc") == day_key(t_late, "utc")          # UTC'de aynı gün
    assert day_key(t_early, "broker", 3.0) != day_key(t_late, "broker", 3.0)  # broker günü değişti


def test_day_breaker_channel_filter():
    # Yalnız FRS kanalına fren; RADAR kanalı etkilenmez
    kw = {"max_day_loss_usd": -75.0, "channels": ["FRS"]}
    assert evaluate_day_loss_breaker("EURUSD", 0, 0.0, -80.0, channel="FRS", **kw)[0] is True
    assert evaluate_day_loss_breaker("EURUSD", 0, 0.0, -80.0, channel="RADAR", **kw)[0] is False
    # Manager üzerinden
    mgr = RiskBudgetManager(breaker=kw)
    assert not mgr.reserve_budget({"balance": 800.0, "day_realized": -80.0},
                                  _req(channel="FRS")).ok
    assert mgr.reserve_budget({"balance": 800.0, "day_realized": -80.0},
                              _req(channel="RADAR")).ok


def test_symbol_sl_and_loss_rules():
    # Aynı sembolde gün içinde 2 SL → 3. giriş engellenir (3 SL kuralı: max_sym_sl=2)
    blocked, msg = evaluate_day_loss_breaker("XAUUSD", 2, -20.0, -10.0)
    assert blocked and "SL" in msg
    # Sembol gün zararı eşiği −85
    blocked2, _ = evaluate_day_loss_breaker("XAUUSD", 0, -86.0, -10.0)
    assert blocked2
    # Kripto: SL limiti +1 (3), kayıp eşiği ×1.5 (−127.5)
    assert evaluate_day_loss_breaker("BTCUSD", 2, -20.0, -10.0, is_crypto=True)[0] is False
    assert evaluate_day_loss_breaker("BTCUSD", 3, -20.0, -10.0, is_crypto=True)[0] is True
    assert evaluate_day_loss_breaker("BTCUSD", 0, -128.0, -10.0, is_crypto=True)[0] is True


def test_default_thresholds_match_forex_py():
    # Mevcut kod eşikleri: gün −75 / sembol-gün −85 / 2 SL
    assert DEFAULT_MAX_DAY_LOSS_USD == -75.0
    assert evaluate_day_loss_breaker("EURUSD", 0, 0.0, -75.0)[0] is True   # <= eşiği engeller
    assert evaluate_day_loss_breaker("EURUSD", 0, 0.0, -74.99)[0] is False


# --------------------------------------------------------------------------- release / reconcile

def test_release_frees_budget():
    mgr = RiskBudgetManager(total_cap_pct=0.05)  # $50 toplam tavan
    r1 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="USDJPY", direction="BUY", lots_planned=0.5,
                                                      risk_budget_usd=1000.0))
    assert r1.ok  # $50 → tavan dolu
    r2 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="EURUSD", direction="SELL", lots_planned=0.2,
                                                      risk_budget_usd=1000.0))
    assert not r2.ok and r2.reason_code == "DAY_CAP"
    assert mgr.release(r1.reserve_id)
    r3 = mgr.reserve_budget({"balance": 1000.0}, _req(symbol="EURUSD", direction="SELL", lots_planned=0.2,
                                                      risk_budget_usd=1000.0))
    assert r3.ok


def test_reconcile_after_restart():
    mgr = RiskBudgetManager(cluster_caps={"USD-LONG": 0.05})
    mgr.reserve_budget({"balance": 1000.0}, _req(symbol="USDJPY", direction="BUY", lots_planned=0.3,
                                                 risk_budget_usd=1000.0))
    assert mgr.total_usage(day_key(DAY0)) == pytest.approx(30.0)
    n = mgr.reconcile([
        {"symbol": "EURUSD", "direction": "SELL", "balance": 1000.0, "ts": DAY0,
         "sl_pips": 10.0, "pip_val": 10.0, "lots": 0.2, "channel": "FRS"},
    ], now_ts=DAY0)
    assert n == 1
    assert mgr.total_usage(day_key(DAY0)) == pytest.approx(20.0)


# --------------------------------------------------------------------------- simulate

def test_simulate_returns_timeline_rows_and_blocks_losses():
    events = [
        {"kind": "ENTRY", "ts": DAY0, "symbol": "USDJPY", "direction": "BUY", "channel": "FRS",
         "balance": 1000.0, "day_realized": 0.0, "sl_pips": 10.0, "pip_val": 10.0,
         "outcome_usd": 5.0, "lots_planned": 0.02},
        {"kind": "ENTRY", "ts": DAY0 + 60, "symbol": "GBPUSD", "direction": "SELL", "channel": "FRS",
         "balance": 1000.0, "day_realized": 0.0, "sl_pips": 10.0, "pip_val": 10.0,
         "outcome_usd": -12.0, "lots_planned": 0.02},
        {"kind": "CLOSE", "ts": DAY0 + 120, "symbol": "USDJPY", "pnl_usd": 5.0},
        {"kind": "ENTRY", "ts": DAY0 + 180, "symbol": "EURUSD", "direction": "SELL", "channel": "FRS",
         "balance": 1000.0, "day_realized": -76.0, "sl_pips": 10.0, "pip_val": 10.0,
         "outcome_usd": -9.0, "lots_planned": 0.02},
    ]
    rows = simulate(events, breaker={"max_day_loss_usd": -75.0},
                    cluster_caps={"USD-LONG": 0.05})
    dec = [r for r in rows if r["kind"] == "ENTRY"]
    # 1. giriş: USD-LONG kümesi boş, bütçe içi → OK
    assert dec[0]["decision"] == "OK"
    # 2. giriş: USD-LONG $20 + $20 > %5 ($50) sınırında... 20+20=40 ≤ 50 → OK
    assert dec[1]["decision"] == "OK"
    # 3. giriş: gün realize −76 ≤ −75 → fren
    assert dec[2]["decision"] == "DAY_BREAKER"
    assert dec[2]["blocked_loss_usd"] == pytest.approx(9.0)
    # Kaçırılan kazanç alanı: pozitif sonuçlu ret olmadı
    assert all(r["missed_gain_usd"] == 0.0 for r in dec)
