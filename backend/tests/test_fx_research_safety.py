"""Offline replay and untouched holdout regression checks."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "backend"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from app import forex_ml
from scripts import forex_replay_backtest as replay


def bar(ts, price):
    return (ts, price, price, price, price)


def test_conversion_and_lot_size_ignore_unclosed_and_future_bars(monkeypatch):
    monkeypatch.setattr(replay, "FETCH_INTERVAL", "5m")
    data = {"USDCAD": [bar(0, 1.2), bar(300, 1.7)], "CADUSD": [bar(120, 0.8)]}
    before = replay._entry_pip_value(data, "EURCAD", 300, .0001, 10)
    data["USDCAD"].append(bar(86_400, 2.0))
    data["CADUSD"].append(bar(86_400, 0.5))
    after = replay._entry_pip_value(data, "EURCAD", 300, .0001, 10)
    assert before == after == pytest.approx(10 / 1.2)
    assert replay.size_lots("EURCAD", 20, before) == replay.size_lots("EURCAD", 20, after)
    assert replay._entry_pip_value(data, "EURCAD", 250, .0001, 10) is None
    assert replay._entry_pip_value(data, "EURCAD", 600, .0001, 10) == pytest.approx(10 / 1.7)


def test_cli_normalizes_mixed_sources_independently(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"EURGBP": [bar(15_400, 0.9)]}))
    output = tmp_path / "report.json"
    monkeypatch.setattr(replay, "fetch_candles_from_db", lambda *args: {"GBPUSD": [bar(11_800, 1.3)]})
    seen = {}
    def record(data, *args, **kwargs):
        seen.update(data)
        return {"variants": {}}
    monkeypatch.setattr(replay, "run_replay", record)
    args = ["replay", "--source", "auto", "--symbols", "GBPUSD,EURGBP",
            "--bar-tz-offset", "2", "--cache", str(cache), "--out", str(output)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit, match="--cache-tz-offset"):
        replay.main()
    monkeypatch.setattr(sys, "argv", [*args, "--cache-tz-offset", "3"])
    replay.main()
    assert seen["GBPUSD"][0][0] == seen["EURGBP"][0][0] == 4600
    zones = json.loads(output.read_text())["source_timezones"]
    assert zones["historical_candles"]["utc_offset_hours"] == 2
    assert zones["cache"]["utc_offset_hours"] == 3


def test_holdout_changes_metrics_but_not_profile_features_or_parameters():
    pytest.importorskip("sklearn")
    rows = [
        {"id": i, "created_at": f"{i:04d}", "shadow_pips": (-1, 1)[i % 2],
         "features": {"ta_score": (10, 90)[i % 2]}, "strategy": "train"}
        for i in range(800)
    ]
    mutated = rows[:560] + [
        {**r, "shadow_pips": -r["shadow_pips"], "strategy": "holdout_only"}
        for r in rows[560:]
    ]
    original = forex_ml.train(rows, test_fraction=0.30)
    changed = forex_ml.train(mutated, test_fraction=0.30)
    assert original["trained"] and changed["trained"]
    for key in ("best_profile", "selected_hyperparams", "feature_names", "coefficients", "medians", "strategies"):
        assert original[key] == changed[key]
    assert "holdout_only" not in changed["strategies"]
    assert original["brier_test"] != changed["brier_test"]
    unselected = "zengin" if original["best_profile"] == "temel" else "temel"
    assert "brier_test" not in original["profiles"][unselected]
    assert "brier_test" not in original["models"]["hist_gradient_boosting"]
