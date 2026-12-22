"""Cross-check the opt-in policy, live candidate path and final replay lot cap."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for directory in (ROOT, ROOT / "backend"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from app import market_regime as mr
from app.routers import forex
from scripts import forex_replay_backtest as replay


@pytest.mark.parametrize("symbol,trend,flat", [("BTCUSD", 90, 80), ("XAUUSD", 82, 88)])
def test_score_boundaries_and_direction(symbol, trend, flat):
    for regime, threshold in (("TREND", trend), ("RANGE", flat)):
        for score, allowed in [(threshold, True), (threshold - .01, False), (None, False)]:
            result = mr.adaptive_decision("classic", regime, policy_name="symbol_adaptive",
                                          symbol=symbol, trend_side="BUY", action="BUY", score=score)
            assert result["allow"] is allowed
            assert result["min_score"] == threshold
        if regime == "TREND":
            assert not mr.adaptive_decision("radar", regime, policy_name="symbol_adaptive",
                                            symbol=symbol, trend_side="BUY", action="SELL", score=99)["allow"]


@pytest.mark.parametrize("symbol", ["EURUSD", "GBPUSD", "US30", "BTCUSD", "XAUUSD", "NAS100"])
def test_s3_range_only_affects_targeted_symbols(symbol):
    def allowed(regime, arm="s3_5m"):
        return mr.adaptive_decision(arm, regime, symbol=symbol, policy_name="symbol_adaptive")["allow"]
    assert allowed("RANGE") == (symbol not in {"EURUSD", "GBPUSD", "US30"})
    assert allowed("TREND") and allowed("RANGE", "s3_15m")
    assert not allowed("HIGH_VOL")
    assert allowed("HIGH_VOL", "donchian")


def test_live_gate_uses_technical_score_and_separate_budget(monkeypatch):
    cfg = forex.ForexAutoPaperSettings(regime_policy="symbol_adaptive")
    monkeypatch.setattr(mr, "compute_features", lambda *a, **k: {"regime": "RANGE"})
    candidates = [dict(symbol="BTCUSD", entry_source="classic", action="SELL", technical_score=79, score=95),
                  dict(symbol="BTCUSD", entry_source="s3_5m", action="BUY", risk_mult=.25)]
    kept, blocked = forex.apply_regime_adaptive_filter(
        candidates, policy_name=cfg.regime_policy, bars_loader=lambda *a, **k: [])
    assert len(kept) == len(blocked) == 1
    assert blocked[0][1]["reason"] == "symbol_regime_score"
    assert kept[0]["regime_decision"]["btc_budget_factor"] == .5
    assert kept[0]["risk_mult"] == .25
    assert all("regime_decision" not in c for c in candidates)


@pytest.mark.parametrize("mult,limit,expected", [(1, None, .5), (.25, None, .12), (1, 35, .17), (.01, None, 0)])
def test_replay_applies_cap_after_session_rules(monkeypatch, mult, limit, expected):
    monkeypatch.setattr(replay, "BALANCE", 10000)
    monkeypatch.setattr(replay.forex, "get_symbol_risk_pct", lambda s: 1)
    monkeypatch.setattr(replay, "size_lots", lambda *a: 1)
    monkeypatch.setattr(replay.forex, "apply_risk_normalization", lambda *a: (1, False))
    cand = dict(symbol="BTCUSD", price=80000, spread_pips=1, pip_size=1, pip_val=1,
                action="BUY", digits=2, risk_mult=mult, max_risk_usd=limit, btc_budget_factor=.5)
    pos = replay.open_position(cand, 100, 200, 0, 0)
    assert (pos.lots if pos else 0) == expected
