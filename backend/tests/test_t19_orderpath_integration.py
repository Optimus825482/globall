"""t19 — Gerçek emir yolu entegrasyon testleri (COZUMLER3 Görev 13).

Stub MT5 ile uçtan uca zincir; kod DEĞİŞTİRMEZ, yalnız mevcut davranışı kanıtlar:

FRS emir yolu (uçtan uca):
  plan_trade → open_from_scan/_open_verified (GERÇEK kapılar: min_lot_risk_gate
  RAW ham lotla, piramit `<=0` gate, repeat_guard bar_ts kimliği, filtre ayarları
  default OFF → klines bile yüklenmez) → open_scan_position (GERÇEK) → cmd
  (kuyruk; be_pips/trail_pips plan değerleriyle) → köprü execute_command
  (GERÇEK) → volume_step floor → SL/TP fiyatı → POSITION_EXITS kaydı.
Ret kapıları: MINLOT_RISK / pyramid_nonpositive_total / repeat_guard / spread-veto.

Motor yolu (S3): raw boyutlama (risk_usd / payda, YUVARLANMAMIŞ) → min_lot_risk_gate
→ effective_exit_pips (pos alanı > 0 spec'i ezer; alan yok → spec) → köprü pozisyon
yönetim döngüsünde BE/trail seviyesi (cmd be_pips=10 → döngü 10; S3 alan yok →
spec, davranış değişmez) → kapanış (execute_close_order).

Çalıştırma:
  cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_t19_orderpath_integration.py -q"
"""
import asyncio
import importlib.util
import sys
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
from app import opportunity_trades as ot  # noqa: E402

_BRIDGE_PATH = Path(_BACKEND_DIR).resolve().parent / "scripts" / "mt5_bridge.py"

_BRIDGE_SETTINGS = {"auto_trade": True, "generation": "current", "positions_valid": True}


# ═══════════════════════════════════════════════════════════════ backend sabitleri

def _fx_spec(sym, **_kwargs):
    """Köprüsüz backend spec stub'u (open_scan_position pip_val ister)."""
    is_gold = "XAU" in str(sym).upper() or "GOLD" in str(sym).upper()
    return {"pip_size": 0.1 if is_gold else 0.0001, "pip_val": 10.0, "digits": 2 if is_gold else 5,
            "sl_pips": 0.0, "tp_pips": 0.0, "be_pips": 14.0, "trail_pips": 35.0}


@pytest.fixture
def mt5_state(monkeypatch):
    """Bağlı DEMO hesap + komut kuyruğu izole (test_pyramid_guard_fix deseni)."""
    state = {"connected": True, "auto_trade": True, "emergency": False, "positions_valid": True,
             "generation": "current", "open_positions": [], "pending_commands": [],
             "account": {"server": "ICMarketsSC-Demo", "login": 7, "balance": 1000.0, "equity": 1000.0}}
    monkeypatch.setattr(fx, "_MT5_STATE", state)
    monkeypatch.setattr(fx, "_OUTBOX", None)
    monkeypatch.setattr(fx, "_invalidate_status_cache", lambda: None)
    monkeypatch.setattr(fx, "_log_auto_decision", lambda *a, **k: None)
    monkeypatch.setattr(fx, "_LAST_SYMBOL_ENTRY_TIME", {})
    monkeypatch.setattr(fx, "_OPEN_FAIL_STATE", {})
    monkeypatch.setattr(fx, "_LIVE_SPREAD_PIPS", {})
    monkeypatch.setattr(fx, "_RADAR_CACHE", None)
    monkeypatch.setattr(fx, "scan_lot_estimate", lambda *a, **k: None)
    monkeypatch.setattr(fx, "get_symbol_trading_specs", _fx_spec)
    monkeypatch.setattr(fx, "get_symbol_risk_pct", lambda s, st=None: 1.0)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "max_open_positions", 20, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "max_positions_per_symbol", 2, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "dxy_filter_enabled", False, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "correlation_guard", False, raising=False)
    # Görev 6 filtre ayarları default OFF teyidi (test determinizmi için açıkça yazılır)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 0.0, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_highvol_block", False, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_filter_htf_align", False, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)
    return state


@pytest.fixture
def guard_on(monkeypatch):
    """Guard pytest askısını geçersiz kıl + tekrar durumunu izole (test_t13 deseni)."""
    monkeypatch.setattr(fx, "_FRS_REPEAT_GUARD_FORCE", True)
    monkeypatch.setattr(fx, "_FRS_REPEAT_SEEN", {})
    return guard_on


@pytest.fixture
def journal(monkeypatch, tmp_path):
    j = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", j)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)
    return j


def _closed_5m_candles(bar_ts: int) -> dict:
    return {"5m": [{"time": bar_ts, "open": 4000.0, "high": 4001.0, "low": 3999.0, "close": 4000.0}]}


_GOLD_SCAN = {"symbol": "XAUUSD", "direction": "BUY", "average": 0.6, "agreement": 1.0, "summary": "AL"}


def _gold_buy_analysis(bar_ts: int, price: float = 4000.0) -> dict:
    return {
        "symbol": "XAUUSD", "ok": True, "bias": "BUY", "score": 3.4, "price": price, "price_source": "mt5_tick",
        "atr": 8.0, "frames": {"1h": {"atr": 4.0, "score": 3.0}, "1d": {"atr": 30.0, "score": 2.0}},
        "levels": {"resistances": [{"price": price + 20.0}], "supports": [{"price": price - 20.0}]},
        "sources": {"1h": "mt5"},
        "candles": _closed_5m_candles(bar_ts),
    }


def _produce_backend_cmd(monkeypatch) -> dict:
    """FRS plan → open_from_scan (GERÇEK kapılar + GERÇEK open_scan_position) → cmd.

    Dönen cmd `_MT5_STATE["pending_commands"][0]`'dır (kuyruk/outbox ile birebir aynı).
    """
    import app.forex_research as fr_res
    monkeypatch.setattr(fr_res, "get_candles", Mock())  # filtre default OFF → klines YÜKLENMEZ
    bar_ts = int(time.time()) - 900
    res = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts)}, {"all": [_GOLD_SCAN]}, None))
    assert len(res["opened"]) == 1, res
    assert not fr_res.get_candles.called, "filtre ayarları default OFF iken klines yüklenmemeli"
    cmds = fx._MT5_STATE["pending_commands"]
    assert len(cmds) == 1
    return cmds[0]


# ═══════════════════════════════════════════════════════════════ köprü sabitleri

@pytest.fixture
def bridge(monkeypatch, tmp_path):
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=SimpleNamespace(
        login=7, currency="USD", margin_mode=2, server="ICMarketsSC-Demo"))
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    broker.TRADE_ACTION_SLTP = 6
    broker.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    broker.last_error = Mock(return_value="timeout")
    for tf in ("M1", "M3", "M5", "M15", "M30", "H1", "H4", "D1"):
        setattr(broker, f"TIMEFRAME_{tf}", 0)
    for name in ("ORDER_TYPE_BUY", "ORDER_TYPE_SELL", "ORDER_FILLING_IOC",
                 "TRADE_ACTION_DEAL", "ORDER_TIME_GTC", "POSITION_TYPE_BUY"):
        setattr(broker, name, 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)
    with monkeypatch.context() as patches:
        patches.setattr(sys, "stdout", SimpleNamespace())
        spec = importlib.util.spec_from_file_location("mt5_bridge_t19", _BRIDGE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.COMMAND_JOURNAL = tmp_path / "commands.db"
    return module


def _setup_gold_market(bridge, monkeypatch, *, bid=4000.0, ask=4000.5):
    """XAUUSD broker mock'u: pip 0.1, volume_min/step 0.01, spread 0.5 puan."""
    monkeypatch.setattr(bridge, "resolve_mt5_symbol", lambda symbol: symbol)
    monkeypatch.setattr(bridge, "get_symbol_trading_specs", lambda *a, **k: {
        "pip_size": 0.1, "pip_val": 10.0, "digits": 2, "sl_pips": 0.0, "tp_pips": 0.0,
        "be_pips": 14.0, "trail_pips": 35.0})
    b = bridge.mt5
    b.symbol_select = Mock(return_value=True)
    b.symbol_info = Mock(return_value=SimpleNamespace(
        volume_min=0.01, volume_step=0.01, volume_max=10.0, filling_mode=2,
        digits=2, point=0.01, trade_stops_level=0, spread=50))
    b.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=bid, ask=ask))
    b.positions_get = Mock(return_value=())
    b.order_calc_profit = Mock(side_effect=lambda *a, **k: -(50.0 * a[2]))
    return b


def _setup_fx_market(bridge, monkeypatch, *, bid=1.1, ask=1.1001):
    """EURUSD broker mock'u: pip 0.0001, volume_min/step 0.01, spec BE 20 / trail 35."""
    monkeypatch.setattr(bridge, "resolve_mt5_symbol", lambda symbol: symbol)
    monkeypatch.setattr(bridge, "get_symbol_trading_specs", lambda *a, **k: {
        "pip_size": 0.0001, "pip_val": 10.0, "digits": 5, "be_pips": 20.0, "trail_pips": 35.0})
    b = bridge.mt5
    b.symbol_select = Mock(return_value=True)
    b.symbol_info = Mock(return_value=SimpleNamespace(
        volume_min=0.01, volume_step=0.01, volume_max=10.0, filling_mode=2,
        digits=5, point=0.00001, trade_stops_level=0, spread=10))
    b.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=bid, ask=ask))
    b.positions_get = Mock(return_value=())
    b.order_calc_profit = Mock(side_effect=lambda *a, **k: -(20.0 * a[2]))
    return b


def _fake_fill(bridge, market):
    """Dolum sonrası pozisyonu broker SL'iyle döndürür (protected=True zinciri)."""

    def _pos(res, symbol):
        req = market.order_send.call_args.args[0]
        return SimpleNamespace(ticket=555, identifier=555, sl=req["sl"],
                               price_open=req["price"], magic=bridge.BRIDGE_MAGIC)

    monkeypatch_like = None
    bridge._filled_position = _pos  # test modülü: monkeypatch yerine doğrudan (fixture-başına taze modül)
    return monkeypatch_like


# ═══════════════════════════════════════════════════ A) FRS emir yolu uçtan uca

def test_frs_order_path_end_to_end_positive(mt5_state, guard_on, journal, bridge, monkeypatch):
    """plan → open_from_scan (min_lot_risk_gate RAW + piramit + repeat guard +
    filtre default OFF) → cmd → köprü execute_command → volume_step floor →
    SL/TP fiyatı → POSITION_EXITS. Pozitif vaka."""
    _setup_gold_market(bridge, monkeypatch)
    market = bridge.mt5
    market.order_send.return_value = SimpleNamespace(retcode=10009, order=30, deal=31,
                                                     price=4000.5, volume=0.02)
    _fake_fill(bridge, market)

    cmd = _produce_backend_cmd(monkeypatch)
    # cmd alanları: plan değerleri taşınır (t13 Görev 3 kanıtı, uçtan uca)
    assert cmd["symbol"] == "XAUUSD" and cmd["direction"] == "BUY"
    assert cmd["lots"] == pytest.approx(0.02)
    assert cmd["sl_pips"] == pytest.approx(60.0) and cmd["tp_pips"] == pytest.approx(120.0)
    assert cmd["risk_budget_usd"] == pytest.approx(12.0)          # 0.02 × 60p × $10
    assert cmd["be_pips"] == pytest.approx(60.0)                  # sl × 1.0 (1.0R kilidi)
    assert cmd["trail_pips"] == pytest.approx(72.0)               # sl × 1.2
    assert cmd["disable_scalper_be"] is True
    assert cmd["account_login"] == "7" and cmd["generation"] == "current"
    assert cmd["expires_at"] > time.time()

    result = bridge.execute_command(cmd, _BRIDGE_SETTINGS)
    market.order_send.assert_called_once()
    req = market.order_send.call_args.args[0]
    # volume_step floor: köprü lotu 0.01 ızgarasında gönderir
    assert req["volume"] == pytest.approx(0.02)
    assert abs(req["volume"] / 0.01 - round(req["volume"] / 0.01)) < 1e-9
    # SL/TP fiyatı: BUY → SL bid altında 60p, TP ask üstünde 120p
    assert req["sl"] == pytest.approx(3994.00)                    # 4000.0 − 60×0.1
    assert req["tp"] == pytest.approx(4012.50)                    # 4000.5 + 120×0.1
    assert req["price"] == pytest.approx(4000.5)                  # ask
    assert result["success"] is True and result["status"] == "filled"
    assert result["protected"] is True
    assert "risk_over_budget" not in result                        # 1.2 risk ≤ 12 bütçe
    # cmd be/trail alanları POSITION_EXITS'e yazıldı (mt5_bridge.py:1305-1311 öncülü)
    exits = bridge.POSITION_EXITS[result["ticket"]]
    assert exits["be_pips"] == pytest.approx(60.0)
    assert exits["trail_pips"] == pytest.approx(72.0)
    assert exits["sl_pips"] == pytest.approx(60.0)
    assert exits["disable_scalper_be"] is True
    assert exits["entry_atr_pips"] == pytest.approx(40.0)


def test_bridge_volume_step_floors_raw_request(bridge, monkeypatch):
    """Köprü volume_step floor: 0.025 lot isteği 0.02'ye FLOOR'lanır (yukarı değil)."""
    _setup_fx_market(bridge, monkeypatch)
    market = bridge.mt5
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    cmd = {"id": str(uuid4()), "action": "OPEN_ORDER", "origin": "auto", "account_login": "7",
           "account_server": "ICMarketsSC-Demo", "expires_at": time.time() + 60,
           "generation": "current", "symbol": "EURUSD", "direction": "BUY", "lots": 0.025,
           "risk_budget_usd": 12.0, "sl_pips": 24.0, "tp_pips": 45.0}
    result = bridge.execute_command(cmd, _BRIDGE_SETTINGS)
    market.order_send.assert_called_once()
    assert market.order_send.call_args.args[0]["volume"] == pytest.approx(0.02)
    assert result["status"] == "rejected"      # broker reddi; köprü kapısı değil


# ── ret kapıları ──────────────────────────────────────────────────────────────

def test_gate_minlot_risk_blocks_wide_sl_cmd(mt5_state, journal):
    """MINLOT_RISK: XAUUSD 128.7p SL × bakiye $800 → ham lot 0.0062; taban lot riski
    $12.94 > 1,25×$8 → RED; emir YAZILMAZ."""
    fx._MT5_STATE["account"]["balance"] = 800.0
    res = asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 128.7, 240.0, 40.0, 3.4, "n"))
    assert not res["ok"] and "MINLOT_RISK" in res["reason"]
    assert not fx._MT5_STATE["pending_commands"]


def test_gate_pyramid_nonpositive_blocks_cmd(mt5_state, journal):
    """pyramid_nonpositive_total: toplam pnl ≤ 0 + SL-korunmuş görünüm → RET (delik kapalı)."""
    fx._MT5_STATE["open_positions"].append({
        "symbol": "XAUUSD", "direction": "BUY", "pnl_usd": -1.0,
        "entry_price": 4000.0, "sl_price": 4010.0,          # BUY: SL girişte = risksiz görünür
    })
    res = asyncio.run(fx.open_scan_position("XAUUSD", "BUY", 60.0, 120.0, 40.0, 3.4, "n"))
    assert not res["ok"] and "pyramid_nonpositive_total" in res["reason"]
    assert not fx._MT5_STATE["pending_commands"]


def test_gate_repeat_guard_blocks_same_bar_offer(mt5_state, guard_on, journal, monkeypatch):
    """repeat_guard: aynı bar_ts + farklı fiyat → plan üretilmez, open_scan_position
    hiç çağrılmaz; yeni kapanmış mum (bar_ts değişti) → serbest."""
    bar_ts = int(time.time()) - 900
    res1 = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts)}, {"all": [_GOLD_SCAN]}, None))
    assert len(res1["opened"]) == 1
    # aynı bar, fiyat 4001.0'a kaydı — eski kova modunda kabul olurdu; bar_ts kimliği RET
    res2 = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts, price=4001.0)}, {"all": [_GOLD_SCAN]}, None))
    assert not res2["opened"]
    assert res2["skipped"][0]["reason"].startswith("repeat_guard")
    assert len(fx._MT5_STATE["pending_commands"]) == 1       # 2. emir yazılmadı
    # komut köprüye teslim edildi (kuyruk boş) → yeni kapanmış mum yeni sinyal
    monkeypatch.setattr(fx, "_OUTBOX", None)
    fx._MT5_STATE["pending_commands"] = []
    res3 = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts - 300, price=4001.0)}, {"all": [_GOLD_SCAN]}, None))
    assert len(res3["opened"]) == 1
    assert len(fx._MT5_STATE["pending_commands"]) == 1


def test_gate_spread_veto_blocks_backend_cmd_at_bridge(mt5_state, guard_on, journal, bridge, monkeypatch):
    """spread-veto: backend cmd'si köprüde son savunma hattına takılır — SL spread'in
    3 katından darsa emir GÖNDERİLMEZ (sessiz genişletme yok)."""
    _setup_gold_market(bridge, monkeypatch)                   # spread 0.5 puan → min 1.5 puan
    market = bridge.mt5
    cmd = _produce_backend_cmd(monkeypatch)
    narrow = dict(cmd, id=str(uuid4()), sl_pips=0.5)          # 0.5p × 0.1 = 0.05 puan < 1.5
    result = bridge.execute_command(narrow, _BRIDGE_SETTINGS)
    assert result["success"] is False
    assert "SL spread'e göre çok dar" in result["error"]
    market.order_send.assert_not_called()


def test_frs_filter_settings_default_off():
    """Filtre ayarları default OFF (t6): kapalıyken davranış yok, klines yüklenmez;
    min_lot_risk_mult default 1,25 (t13 deploy paketi)."""
    s = fx.ForexAutoPaperSettings()
    assert float(s.frs_filter_adx_min) == 0.0
    assert s.frs_filter_highvol_block is False
    assert s.frs_filter_htf_align is False
    assert float(s.min_lot_risk_mult) == pytest.approx(1.25)


# ═══════════════════════════════════════════════════ B) Motor yolu (S3) → BE/trail → kapanış

def test_engine_s3_raw_sizing_gate_and_exit_pips():
    """Motor zinciri (saf adımlar): raw hesap (yuvarlanmamış) → min_lot_risk_gate
    (ham değerle; motor wiring'i kaynak-kontrolü test_t13_orderpath'te) → lot tabana
    → effective_exit_pips: pos alanı > 0 spec'i ezer, S3 alan yok → spec."""
    risk_usd, denom = 10.0, 1250.0
    raw = risk_usd / denom                                    # 0.008 — YUVARLANMAMIŞ
    ok, reason, floor = fx.min_lot_risk_gate("XAUUSD", raw, denom, risk_usd, 1.25)
    assert ok and reason == "" and floor == pytest.approx(0.01)
    lots = round(max(raw, floor), 2)                          # 0.01 ızgarası
    assert lots == pytest.approx(0.01)
    spec = {"be_pips": 25.0, "trail_pips": 40.0}
    # S3 pozisyonu: alan yok → spec (davranış değişmez)
    assert fx.effective_exit_pips({}, spec) == (pytest.approx(25.0), pytest.approx(40.0))
    # pos alanı > 0 → döngü 10'u kullanır (spec 25 ezilir)
    assert fx.effective_exit_pips({"be_pips": 10.0, "trail_pips": 12.0}, spec) == (
        pytest.approx(10.0), pytest.approx(12.0))


def test_cmd_exit_fields_drive_bridge_exit_loop_then_close(bridge, monkeypatch):
    """Köprü tarafı (mt5_bridge.py:1305-1311): backend cmd alanları (be_pips/trail_pips)
    POSITION_EXITS'e uygulanır → pozisyon yönetim döngüsü BE seviyesini pos alanından
    okur (be=10 → pnl 12p'de BE; spec 20'de olmazdı) → kapanış."""
    _setup_fx_market(bridge, monkeypatch)
    market = bridge.mt5
    market.order_send.return_value = SimpleNamespace(retcode=10009, order=30, deal=31,
                                                     price=1.1001, volume=0.01)
    _fake_fill(bridge, market)
    cmd = {"id": str(uuid4()), "action": "OPEN_ORDER", "origin": "auto", "account_login": "7",
           "account_server": "ICMarketsSC-Demo", "expires_at": time.time() + 60,
           "generation": "current", "symbol": "EURUSD", "direction": "BUY", "lots": 0.01,
           "risk_budget_usd": 12.0, "sl_pips": 4.0, "tp_pips": 22.0,
           "be_pips": 10.0, "trail_pips": 12.0, "disable_scalper_be": False,
           "tp_cancel_on_trail": False, "entry_atr_pips": 8.0, "partial_pips": 0.0}
    result = bridge.execute_command(cmd, _BRIDGE_SETTINGS)
    assert result["status"] == "filled" and result["ticket"] == 555
    exits = bridge.POSITION_EXITS[555]
    assert exits["be_pips"] == pytest.approx(10.0) and exits["trail_pips"] == pytest.approx(12.0)
    assert exits["sl_pips"] == pytest.approx(4.0)

    # çıkış döngüsü: pnl 12p; pips_for_1usd = 10 (0.01 lot × $10) → taban tetik 13.5p;
    # pos be=10 → tetik 10p → BE KURULUR; spec be=20 olsaydı tetik 13.5p'de kalırdı.
    bridge.CURRENT_SETTINGS.update(breakeven_enabled=True)
    market.order_send.reset_mock()
    market.order_send.return_value = SimpleNamespace(retcode=10009)
    pos = SimpleNamespace(ticket=555, symbol="EURUSD", type=0, volume=0.01, profit=1.2,
                          price_open=1.1000, price_current=1.1012, sl=1.0988, tp=1.1023,
                          magic=bridge.BRIDGE_MAGIC)
    market.positions_get = Mock(side_effect=[(pos,), ()])
    bridge.check_and_apply_dynamic_exits(14.0, 20.0)
    market.order_send.assert_called_once()
    req = market.order_send.call_args.args[0]
    assert req["action"] == bridge.mt5.TRADE_ACTION_SLTP
    assert req["position"] == 555
    assert req["sl"] == pytest.approx(1.1010)                 # giriş + 10p BE kilidi
    assert bridge.POSITION_PROTECTION_MAP[555] == "BREAKEVEN"
    # kapanış: pozisyon broker'da yok → filled (already_closed)
    close = bridge.execute_close_order({"ticket": 555})
    assert close["success"] is True and close["status"] == "filled"


def test_s3_position_without_exit_fields_keeps_spec_fallback(bridge, monkeypatch):
    """S3: POSITION_EXITS kaydı YOK → döngü spec değerlerini kullanır, pnl 12p
    spec tetiklerinin (BE 20/trail 35) altında kaldığından DOKUNMAZ."""
    _setup_fx_market(bridge, monkeypatch)
    market = bridge.mt5
    bridge.CURRENT_SETTINGS.update(breakeven_enabled=True)
    assert not bridge.POSITION_EXITS
    pos = SimpleNamespace(ticket=777, symbol="EURUSD", type=0, volume=0.01, profit=1.2,
                          price_open=1.1000, price_current=1.1012, sl=1.0988, tp=1.1023,
                          magic=bridge.BRIDGE_MAGIC)
    market.positions_get = Mock(return_value=(pos,))
    bridge.check_and_apply_dynamic_exits(14.0, 20.0)
    market.order_send.assert_not_called()
    assert bridge.POSITION_PROTECTION_MAP == {}
