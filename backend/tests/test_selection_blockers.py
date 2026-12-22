"""Seçim/izleme regresyonları: motor çiftleri, kara liste/kanıt kapsamı, LLM süre bütçesi."""
import asyncio

from app import forex_research, llm_trade_review as ltr
from app.routers import forex as fx


def test_watch_reserves_engine_pairs_after_chat_scan(monkeypatch):
    """Sohbet taraması 14×8 çift eklese bile DXY/Radar çiftleri izlemeden düşmemeli."""
    monkeypatch.setattr(fx, "_FOREX_VIEWED", {})
    tfs = [t[0] for t in forex_research.TIMEFRAMES]
    syms = ["UK100", "XAUUSD", "NAS100", "GBPJPY", "AUDUSD", "USDJPY", "EURUSD",
            "GBPUSD", "USDCHF", "USDCAD", "EURJPY", "AUDJPY", "EURGBP", "BTCUSD"]
    for sym in syms:
        for tf in tfs:
            fx._note_forex_viewed(sym, tf)
    watch = fx._get_forex_watch()
    pairs = {(w["symbol"], w["interval"]) for w in watch}
    assert len(watch) <= fx._MT5_WATCH_MAX
    for must in [("DXY", "5m"), ("BTCUSD", "5m"), ("GBPUSD", "5m"),
                 ("US30", "5m"), ("XAUUSD", "5m")]:
        assert must in pairs, f"motor çifti izleme listesinden düştü: {must}"


def test_chat_scan_universe_excludes_blocked_symbols(monkeypatch):
    monkeypatch.setattr(fx._AUTO_SETTINGS, "allowed_symbols", ["XAUUSD", "AUDUSD", "AUDCAD", "BTCUSD"])
    monkeypatch.setattr(fx._AUTO_SETTINGS, "blocked_symbols", ["AUDUSD", "AUDCAD"])
    assert forex_research.scan_universe() == ["XAUUSD", "BTCUSD"]


def test_radar_gate_reports_blocked_and_proof_scope(monkeypatch):
    cand = {"display": "X", "action": "BUY", "score": 96.0, "spread_pips": 1.0,
            "atr_pips": 20.0, "adx": 30.0, "supertrend_dir": 1, "category": "major",
            "body_ratio": 0.6, "dist_ema21_pct": 0.05}
    monkeypatch.setattr(fx._AUTO_SETTINGS, "blocked_symbols", ["AUDUSD"])
    g1 = fx._evaluate_signal_gate("AUDUSD", cand, 12, {"regime": "USD_NEUTRAL"}, is_weekend=False)
    assert "blocked_symbol" in g1["blocked_by"] and not g1["signal_ready"]
    # GBPUSD: kara listede değil ama varsayılan kanıt kapsamı dışında
    g2 = fx._evaluate_signal_gate("GBPUSD", cand, 12, {"regime": "USD_NEUTRAL"}, is_weekend=False)
    assert "proof_scope" in g2["blocked_by"] and not g2["signal_ready"]


def test_gate_snapshot_scope_respects_blocked_symbol(monkeypatch):
    monkeypatch.setattr(fx._AUTO_SETTINGS, "allowed_symbols", ["AUDUSD", "XAUUSD"])
    monkeypatch.setattr(fx._AUTO_SETTINGS, "blocked_symbols", ["AUDUSD"])
    tick = {"action": "BUY", "score": 96.0, "spread_pips": 0.1, "adx": 30.0, "supertrend_dir": 1}
    snap = fx.get_symbol_gate_snapshot("AUDUSD", tick=tick, now_ts=1_000_000.0)
    scope = next(g for g in snap["gates"] if g["key"] == "scope")
    assert scope["status"] == "block"
    assert "kara liste" in scope["detail"].lower()


def test_risk_gate_defaults_to_shadow_and_downgrades_persisted_enforce():
    assert fx.ForexAutoPaperSettings().risk_gate_mode == "shadow"
    assert fx.merge_settings_payload({"risk_gate_mode": "enforce"}).risk_gate_mode == "shadow"
    assert fx.merge_settings_payload({"risk_gate_mode": "off"}).risk_gate_mode == "off"


def test_llm_review_primary_budget_covers_measured_latency(monkeypatch):
    fb = {"provider": {}, "model": {"name": "yedek"}, "skills": []}

    async def get_fb():
        return fb

    monkeypatch.setattr(ltr.database, "get_fallback_llm_config", get_fb)
    budgets = []

    async def fake_ask_once(dossier, budget, cfg):
        budgets.append(budget)
        if cfg is None:
            raise TimeoutError("yavaş")
        verdict = {"decision": "APPROVE", "confidence": 70, "summary": "ok",
                   "reasons": [], "risks": [], "checks": {}}
        return verdict, "yedek"

    monkeypatch.setattr(ltr, "_ask_once", fake_ask_once)
    verdict, model = asyncio.run(ltr.ask_llm({}, 45.0))
    assert budgets[0] >= 30.0 and budgets[1] >= 20.0
    assert model == "yedek (yedek)" and verdict["decision"] == "APPROVE"
