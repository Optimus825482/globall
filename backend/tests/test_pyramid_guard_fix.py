"""P0 piramitleme deliği düzeltmesi + Görev 3 (2026-12-24) — tek davranış değişikliği.

Kapsam:
  * saf kapı: aynı-yön TOPLAM pnl <= 0 → RET (`pyramid_nonpositive_total`), SL-korunmuş
    istisna sıfır/negatif toplamda GEÇERLİ DEĞİL (delik: eski `any()` kontrolü; Görev 3
    ile başabaş toplam da ekleme için yeterli sayılmaz — katı `> 0` şartı),
  * toplam pnl > 0 VE tüm katmanlar risksiz (SL girişte) → İZİN (istisna),
  * motor tarafı: `forex.open_scan_position` FRS piramit kapısı,
  * köprü tarafı: `scripts/mt5_bridge.py` execute_market_order aynı kural,
  * eşzamanlı istek + tekrar tetik (journal tekrar_bayragi).

Kural: "TOPLAM vs SON KATMAN" alternatifi kullanıcı kararına bırakıldı (p0_c
raporu); burada yalnız mevcut TOPLAM (same_pnl) testi + minimum düzeltme.

Çalıştırma:
  cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_pyramid_guard_fix.py -q"
"""
import asyncio
import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.routers import forex as fx  # noqa: E402
from app import decision_journal as dj  # noqa: E402

# --------------------------------------------------------------------------- saf kapı


def test_gate_allows_positive_total():
    ok, reason = fx.pyramid_entry_gate(+5.0, sl_protected_all=False)
    assert ok and reason == ""


def test_gate_blocks_negative_total_even_if_all_sl_protected():
    """DELİK: eski kod `any()` ile risksiz tek katmanı yeterli sayıp negatif
    toplamda ek girişe izin veriyordu. Düzeltme: toplam <= 0 → istisna yok."""
    ok, reason = fx.pyramid_entry_gate(-1.0, sl_protected_all=True)
    assert not ok and "pyramid_nonpositive_total" in reason


def test_gate_blocks_zero_total_when_all_protected():
    """Görev 3 (2026-12-24): başabaş (0) toplam artık İSTİSNA DEĞİL — katı `> 0`
    şartı; eski davranış (0 → izin) kaldırıldı."""
    ok, reason = fx.pyramid_entry_gate(0.0, sl_protected_all=True)
    assert not ok and "pyramid_nonpositive_total" in reason


def test_gate_blocks_below_profit_threshold_when_not_protected():
    ok, reason = fx.pyramid_entry_gate(1.0, sl_protected_all=False)
    assert not ok and "yeterli kârda değil" in reason
    ok2, reason2 = fx.pyramid_entry_gate(-1.0, sl_protected_all=False)
    assert not ok2 and "pyramid_nonpositive_total" in reason2
    ok3, _ = fx.pyramid_entry_gate(2.0, sl_protected_all=False)
    assert ok3


def test_bridge_gate_same_semantics():
    spec = importlib.util.spec_from_file_location(
        "mt5_bridge_gate", Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 — köprü modülü MT5 paketi olmadan yüklenemeyebilir; saf kural forex tarafında testli
        pytest.skip("mt5_bridge saf import edilemedi (MetaTrader5 paketi yok)")
    for pnl, prot in [(5.0, False), (-1.0, True), (0.0, True), (1.0, False), (2.0, False)]:
        assert mod.pyramid_entry_gate(pnl, prot) == fx.pyramid_entry_gate(pnl, prot)


def test_gate_concurrent_calls_consistent():
    """Eşzamanlı istek: saf kapı karar tutarlı (thread-safe, durum yok)."""
    results = []

    def worker():
        for _ in range(50):
            results.append(fx.pyramid_entry_gate(-1.0, True))
            results.append(fx.pyramid_entry_gate(+5.0, False))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(not ok for ok, r in results if "pyramid_nonpositive_total" in r)
    assert results[0] == fx.pyramid_entry_gate(-1.0, True)


# --------------------------------------------------------------------------- motor tarafı (forex.open_scan_position)


@pytest.fixture
def mt5_state(monkeypatch):
    """Bağlı DEMO hesap + komut kuyruğu izole (test_opportunity_trades deseni)."""
    state = {"connected": True, "auto_trade": True, "open_positions": [], "pending_commands": [],
             "account": {"server": "ICMarketsSC-Demo", "login": 42, "balance": 1000.0, "equity": 1000.0}}
    monkeypatch.setattr(fx, "_MT5_STATE", state)
    monkeypatch.setattr(fx, "_OUTBOX", None)
    monkeypatch.setattr(fx, "_invalidate_status_cache", lambda: None)
    monkeypatch.setattr(fx, "_log_auto_decision", lambda *a, **k: None)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "max_open_positions", 20, raising=False)
    return state


def test_engine_blocks_negative_total_even_if_sl_protected(mt5_state):
    """Kâr eşiği altındaki −1 toplam, risksiz görünse bile RET olmalı (delik)."""
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": -1.0,
        "entry_price": 4000.0, "sl_price": 4010.0,   # BUY: SL girişin üstünde = risksiz görünür
    })
    res = asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n"))
    assert not res["ok"] and "pyramid_nonpositive_total" in res["reason"]
    assert not mt5_state["pending_commands"]


def test_engine_blocks_zero_total_when_all_protected(mt5_state):
    """Görev 3: başabaş (0) toplam + SL-korunmuş katmanlar → yine RET (istisna yok)."""
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": 0.0,
        "entry_price": 4000.0, "sl_price": 4005.0,
    })
    res = asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n"))
    assert not res["ok"] and "pyramid_nonpositive_total" in res["reason"]
    assert not mt5_state["pending_commands"]


def test_engine_allows_positive_total_without_protection(mt5_state):
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": 5.0,
        "entry_price": 4000.0, "sl_price": 0.0,
    })
    res = asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n"))
    assert res["ok"] and mt5_state["pending_commands"]


def test_engine_below_threshold_without_protection_blocks(mt5_state):
    """Tek katman, toplam +1 ve SL risksiz değil → kâr eşiği RET
    (karma koruma kombinasyonları saf kapı testinde birebir karşılanır)."""
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": 1.0,
        "entry_price": 4000.0, "sl_price": 0.0,
    })
    res = asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n"))
    assert not res["ok"] and "yeterli kârda değil" in res["reason"]
    assert not mt5_state["pending_commands"]


def test_engine_sell_side_negative_total_blocks(mt5_state):
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "SELL", "pnl_usd": -5.0,
        "entry_price": 4000.0, "sl_price": 3995.0,   # SELL: SL girişin altında = risksiz görünür
    })
    res = asyncio.run(fx.open_scan_position("XAUUSD", "SELL", 60.0, 90.0, 40.0, 3.4, "n"))
    assert not res["ok"] and "pyramid_nonpositive_total" in res["reason"]


def test_engine_concurrent_requests_no_double_gate_bypass(mt5_state):
    """Eşzamanlı istek: her ikisi de aynı negatif durumu görür ve RET eder."""
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": -3.0,
        "entry_price": 4000.0, "sl_price": 4010.0,
    })
    async def run_two():
        return await asyncio.gather(
            fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n1"),
            fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n2"),
        )
    res1, res2 = asyncio.run(run_two())
    assert not res1["ok"] and not res2["ok"]
    assert not mt5_state["pending_commands"]


def test_engine_repeat_rejections_marked_repeat_in_journal(mt5_state, monkeypatch, tmp_path):
    """Tekrar tetik: aynı ret vakasının journal kaydı `tekrar_bayragi=repeat` taşır."""
    journal = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", journal)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", True, raising=False)
    mt5_state["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": -1.0,
        "entry_price": 4000.0, "sl_price": 4010.0,
    })
    asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n"))
    asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 90.0, 40.0, 3.4, "n"))
    recs = journal.read_all()
    assert len(recs) == 2
    assert recs[0].tekrar_bayragi == "new" and "pyramid_nonpositive_total" in (recs[0].ret_nedeni or "")
    assert recs[1].tekrar_bayragi == "repeat"
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)


# --------------------------------------------------------------------------- köprü tarafı (scripts/mt5_bridge.py)


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=SimpleNamespace(login=7, currency="USD", margin_mode=2))
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    for timeframe in ('M1', 'M3', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1'):
        setattr(broker, f'TIMEFRAME_{timeframe}', 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)
    with monkeypatch.context() as patches:
        patches.setattr(sys, "stdout", SimpleNamespace())
        spec = importlib.util.spec_from_file_location(
            "mt5_bridge_pyr", Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.COMMAND_JOURNAL = tmp_path / "commands.db"
    return module


@pytest.fixture
def pyr_opening():
    return {
        "id": str(uuid4()), "action": "OPEN_ORDER", "origin": "auto",
        "account_login": "7", "expires_at": time.time() + 60, "generation": "current",
        "symbol": "EURUSD", "direction": "BUY", "lots": 0.10,
        "risk_budget_usd": 12.0, "sl_pips": 4.0,
    }


@pytest.fixture
def pyr_settings():
    return {"auto_trade": True, "generation": "current", "positions_valid": True}


@pytest.fixture
def pyr_market(bridge, monkeypatch):
    broker = bridge.mt5
    monkeypatch.setattr(bridge, "resolve_mt5_symbol", lambda symbol: symbol)
    monkeypatch.setattr(bridge, "get_symbol_trading_specs", lambda *args, **kwargs: {"pip_size": 0.0001})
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


def _pos(profit: float, entry: float, sl: float) -> SimpleNamespace:
    return SimpleNamespace(type=0, profit=profit, sl=sl, price_open=entry, symbol="EURUSD", ticket=1)


def test_bridge_blocks_negative_total_even_if_sl_protected(bridge, pyr_market, pyr_opening, pyr_settings):
    """DELİK: risksiz tek katman, negatif toplamda bile ek girişe izin veriyordu.
    SL girişin ÜSTÜNDE (BUY risksiz görünür) ama toplam −1 → RET."""
    pyr_market.positions_get = Mock(return_value=(_pos(-1.0, 1.1000, 1.1010),))
    res = bridge.execute_command(pyr_opening, pyr_settings)
    assert not res["success"]
    assert "pyramid_nonpositive_total" in str(res.get("error", ""))
    pyr_market.order_send.assert_not_called()


def test_bridge_blocks_zero_total_when_all_protected(bridge, pyr_market, pyr_opening, pyr_settings):
    """Görev 3: başabaş (0) toplam artık istisna değil — köprü tarafında da RET."""
    pyr_market.positions_get = Mock(return_value=(_pos(0.0, 1.1000, 1.1010),))  # BUY: SL girişin üstünde
    res = bridge.execute_command(pyr_opening, pyr_settings)
    assert not res["success"] and "pyramid_nonpositive_total" in str(res.get("error", ""))
    pyr_market.order_send.assert_not_called()


def test_bridge_blocks_below_threshold_when_not_protected(bridge, pyr_market, pyr_opening, pyr_settings):
    pyr_market.positions_get = Mock(return_value=(_pos(1.0, 1.1000, 0.0),))
    res = bridge.execute_command(pyr_opening, pyr_settings)
    assert not res["success"] and "kârda/risksiz değil" in str(res.get("error", ""))
    pyr_market.order_send.assert_not_called()


def test_bridge_allows_positive_total_without_protection(bridge, pyr_market, pyr_opening, pyr_settings):
    pyr_market.positions_get = Mock(return_value=(_pos(5.0, 1.1000, 0.0),))
    pyr_market.order_send.return_value = SimpleNamespace(retcode=10009, comment="ok", order=0, deal=0)
    res = bridge.execute_command(pyr_opening, pyr_settings)
    assert "PİRAMİTLEME" not in str(res.get("error", ""))
    assert pyr_market.order_send.called


def test_bridge_sequential_retrigger_blocked(bridge, pyr_market, pyr_opening, pyr_settings):
    """Eşzamanlı/ardışık istek: ilk emir dolar, ikinci istek negatif pozisyonu
    görür ve RET edilir (delik düzeltmesiyle)."""
    pyr_market.order_send.return_value = SimpleNamespace(retcode=10009, comment="ok", order=0, deal=0)
    pyr_market.positions_get = Mock(return_value=())     # ilk istek: boş portföy
    first = bridge.execute_command(pyr_opening, pyr_settings)
    assert "PİRAMİTLEME" not in str(first.get("error", ""))
    # ikinci istek: dolum sonrası aynı-yön pozisyon zararda ve risksiz görünür
    # (SL girişe çekilmiş) — delik düzeltmesiyle yine RET
    pyr_market.positions_get = Mock(return_value=(_pos(-0.5, 1.1000, 1.1010),))
    second = bridge.execute_command({**pyr_opening, "id": str(uuid4())}, pyr_settings)
    assert not second["success"] and "pyramid_nonpositive_total" in str(second.get("error", ""))
    assert pyr_market.order_send.call_count == 1


# --------------------------------------------------------------------------- gölge wiring davranışı


def test_shadow_risk_evaluate_off_by_default(monkeypatch, tmp_path):
    """Bayraklar kapalıyken: sıfır maliyet (None döner), journal'e satır YAZILMAZ."""
    journal = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", journal)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "risk_budget_shadow", False, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)
    out = fx._shadow_risk_evaluate(symbol="EURUSD", direction="BUY", channel="RADAR",
                                   sl_pips=10.0, pip_val=10.0, lots=0.10, balance=1000.0)
    assert out is None
    assert journal.read_all() == []


def test_shadow_risk_evaluate_records_without_blocking(monkeypatch, tmp_path):
    """Gölge açıkken: karar journal'e 'shadow:' önekiyle yazılır; engelleme yok."""
    journal = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", journal)
    monkeypatch.setattr(fx, "_MT5_STATE", {"connected": False, "open_positions": [], "account": {}})
    monkeypatch.setattr(fx, "_AUTO_STATE", {"balance": 1000.0, "open_positions": []})
    monkeypatch.setattr(fx._AUTO_SETTINGS, "risk_budget_shadow", True, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)
    out = fx._shadow_risk_evaluate(symbol="EURUSD", direction="BUY", channel="RADAR",
                                   sl_pips=10.0, pip_val=10.0, lots=0.10, balance=1000.0,
                                   day_realized=0.0)
    assert isinstance(out, dict) and "reason_code" in out
    recs = journal.read_all()
    assert len(recs) == 1 and (recs[0].ret_nedeni or "").startswith("shadow:")
    assert recs[0].ekstra.get("shadow_decision") == out["reason_code"]


def test_shadow_risk_evaluate_day_breaker_visible(monkeypatch, tmp_path):
    """Gün pnl −80 → gölge karar DAY_BREAKER (canlı davranış zaten aynı kuralı uygular)."""
    journal = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", journal)
    monkeypatch.setattr(fx, "_MT5_STATE", {"connected": False, "open_positions": [], "account": {}})
    monkeypatch.setattr(fx, "_AUTO_STATE", {"balance": 1000.0, "open_positions": []})
    monkeypatch.setattr(fx._AUTO_SETTINGS, "risk_budget_shadow", True, raising=False)
    out = fx._shadow_risk_evaluate(symbol="EURUSD", direction="BUY", channel="RADAR",
                                   sl_pips=10.0, pip_val=10.0, lots=0.10, balance=1000.0,
                                   day_realized=-80.0)
    assert out["reason_code"] == "DAY_BREAKER"
    recs = journal.read_all()
    assert len(recs) == 1 and "shadow:DAY_BREAKER" in (recs[0].ret_nedeni or "")


def test_shadow_repeat_journal_flags_repeat(monkeypatch, tmp_path):
    """Gölge tekrar koruması: tekrar vakası 'shadow_repeat' olarak ayrı kayda yazılır, ENGELLEMEZ."""
    journal = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", journal)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", True, raising=False)
    fp = fx._decision_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, 0.1)
    journal.record(dj.DecisionRecord(utc_ts=time.time(), sinyal_id=fp, sembol="XAUUSD", yon="BUY"))
    is_rep = fx._shadow_repeat_journal(symbol="XAUUSD", direction="BUY", strategy_tag="FRS",
                                       price=4000.0, pip_size=0.1)
    assert is_rep is True
    recs = journal.read_all()
    assert len(recs) == 2
    assert recs[-1].ret_nedeni == "shadow_repeat" and recs[-1].tekrar_bayragi == "repeat"
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)


def test_settings_new_fields_default_false():
    """2026-12-24 güncel varsayımlar: decision_journal_enabled=True (kullanıcı
    onayı — yalnız kayıt); risk_budget_shadow=False (kullanıcı ortak portföy
    risk yönetimi istemiyor)."""
    s = fx.ForexAutoPaperSettings()
    assert s.decision_journal_enabled is True
    assert s.risk_budget_shadow is False


def test_pyramid_third_layer_gate():
    """2026-12-24 (kullanıcı onayı): 3. katman yalnız mevcut HER İKİ pozisyon
    kârdaysa (pnl > 0) açılır; toplam telafi yetmez."""
    # Her ikisi kârda → OK
    ok, reason = fx.pyramid_third_layer_gate([3.2, 1.1])
    assert ok is True and reason == ""
    # Biri zararda (toplam kâra rağmen) → RET
    ok, reason = fx.pyramid_third_layer_gate([8.0, -1.5])
    assert ok is False and "pyramid_third_layer_requires_two_profitable" in reason
    # Biri sıfır/mikro-negatif → RET
    ok, reason = fx.pyramid_third_layer_gate([0.0, 5.0])
    assert ok is False
    # Tek pozisyon (2 katman yok) → RET (kural 3. katmana özgü)
    ok, reason = fx.pyramid_third_layer_gate([4.0])
    assert ok is False and "beklenen 2" in reason
    # Sıra bağımsız: [-2, +2] ve [+2, -2] aynı sonucu verir
    assert fx.pyramid_third_layer_gate([-2.0, 2.0])[0] is False
    assert fx.pyramid_third_layer_gate([2.0, -2.0])[0] is False
