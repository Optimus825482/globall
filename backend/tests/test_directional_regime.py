"""Opt-in RADAR regime policies and replay quote sensitivity."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

BACKEND = Path(__file__).resolve().parents[1]
for directory in (BACKEND.parent, BACKEND):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from app import market_regime as mr  # noqa: E402
from app.routers import forex  # noqa: E402
from scripts import forex_replay_backtest as rp  # noqa: E402


@pytest.mark.parametrize("side,step", [("BUY", 0.1), ("SELL", -0.1)])
def test_direction_on_closed_bars(side, step):
    bars = [(i * 300, p, p + .2, p - .2, p + step)
            for i in range(240) for p in [100 + i * step]]
    with patch.object(rp, "_REGIME_CACHE", {}):
        features = rp._regime_info("TEST", bars, len(bars))
    assert features["trend_side"] == side
    assert features["regime"] == mr.REGIME_TREND
    candidates = [dict(symbol="TEST", action=a, score=90) for a in ("BUY", "SELL")]
    candidates.append(dict(symbol="TEST", action="BUY", entry_source="s3_5m"))
    for name in ("directional", "directional_range80"):
        settings = forex.ForexAutoPaperSettings(regime_policy=name)
        kept, blocked = forex.apply_regime_adaptive_filter(
            candidates, policy_name=settings.regime_policy, bars_loader=lambda *a, **k: bars)
        assert len(kept) == 2 and kept[0]["action"] == side
        assert kept[1]["entry_source"] == "s3_5m"
        assert len(blocked) == 1 and blocked[0][1]["reason"] == "trend_mismatch"


@pytest.mark.parametrize("score,allow", [(79.999, False), (80, True), (None, False),
                                         (float("nan"), False), (float("inf"), False)])
def test_range_threshold(score, allow):
    def decision(policy, arm, regime):
        return mr.adaptive_decision(arm, regime, policy_name=policy, score=score)["allow"]
    assert decision("directional_range80", "classic", "RANGE") is allow
    assert not decision("directional", "radar", "RANGE")
    assert decision("s3_highvol", None, "RANGE")
    for policy in ("directional", "directional_range80"):
        for arm in ("radar", "s3_5m", "s3_15m"):
            assert not decision(policy, arm, "HIGH_VOL")
            assert decision(policy, arm, "UNKNOWN")
        assert decision(policy, "s3_5m", "RANGE")
        assert decision(policy, "donchian", "HIGH_VOL")


def test_news_bonus_cannot_bypass_technical_threshold(monkeypatch):
    monkeypatch.setattr(mr, "compute_features", lambda *a, **k: {"regime": "RANGE"})
    candidates = [dict(symbol="XAUUSD", action="BUY", score=85, technical_score=75),
                  dict(symbol="XAUUSD", action="BUY", score=75, technical_score=85)]
    kept, blocked = forex.apply_regime_adaptive_filter(
        candidates, policy_name="directional_range80", bars_loader=lambda *a, **k: [])
    assert [c["technical_score"] for c in kept] == [85]
    assert blocked[0][1]["reason"] == "range_score_below_80"


@pytest.mark.parametrize("side,sign", [("BUY", 1), ("SELL", -1)])
def test_quote_gate_only_changes_atr_threshold(monkeypatch, side, sign):
    monkeypatch.setattr(rp, "_st_ema_against", lambda *args: True)
    monkeypatch.setattr(rp, "TUN_ST_FLIP_MIN_ATR", 1.0)
    monkeypatch.setattr(rp, "TUN_ST_FLIP_MIN_PNL", 0.0)
    pos = SimpleNamespace(entry_price=100, pip_size=1, entry_atr_pips=5,
                          direction=side, fill_adjust=1, digits=2)
    def flip(move):
        return rp._momflip_exit(pos, (0, 0, 0, 0, 100 + sign * move), {"test": True})
    monkeypatch.setattr(rp, "TUN_FLIP_QUOTE", False)
    assert flip(5) == ("MOMFLIP", 100 + 4 * sign)
    monkeypatch.setattr(rp, "TUN_FLIP_QUOTE", True)
    assert flip(5) is None
    assert flip(6) == ("MOMFLIP", 100 + 5 * sign)
    pos.entry_atr_pips = 0
    assert flip(1) == ("MOMFLIP", 100)
