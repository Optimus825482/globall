"""Completed M5 S3 MOMFLIP timing and frozen ATR regression tests."""
from types import SimpleNamespace

import pytest

from scripts import forex_replay_backtest as replay

forex = replay.forex


def test_live_exit_uses_current_completed_bucket_and_fresh_quote(monkeypatch):
    now = 1205.0
    quote = {"source": "mt5_tick", "spread_known": True, "updated_at": 1204.0}
    bars = [{"time": 600}] * 214 + [{"time": 900}]
    monkeypatch.setattr(forex, "_s3_bars_for", lambda *_: bars)
    monkeypatch.setattr(forex, "_s3_st_dir_series", lambda *_: [-1])
    assert forex._s3_completed_exit_direction("XAUUSD", quote, now, {}) == (900, -1)
    assert forex._s3_completed_exit_direction("XAUUSD", quote, 1224, {}) == (900, 0)
    assert forex._s3_completed_exit_direction("XAUUSD", {**quote, "updated_at": 1199}, now, {}) == (900, 0)
    bars[-1]["time"] = 1200
    assert forex._s3_completed_exit_direction("XAUUSD", quote, now, {}) == (900, 0)
    bars[-1]["time"] = 600
    assert forex._s3_completed_exit_direction("XAUUSD", quote, now, {}) == (900, 0)


@pytest.mark.parametrize("side,sign", [("BUY", 1), ("SELL", -1)])
def test_replay_opt_in_uses_rounded_quote_and_frozen_atr(monkeypatch, side, sign):
    monkeypatch.setattr(replay, "FETCH_INTERVAL", "5m")
    monkeypatch.setattr(replay, "TUN_ST_FLIP_EXIT", True)
    monkeypatch.setattr(replay, "TUN_FLIP_QUOTE", True)
    monkeypatch.setattr(replay, "TUN_ST_FLIP_MIN_ATR", 1.0)
    pos = SimpleNamespace(
        symbol="XAUUSD", entry_price=100, pip_size=1,
        entry_atr_pips=99, s3_signal_atr_pips=5, direction=side, fill_adjust=1, digits=2,
        entry_source="s3_5m", entry_ts=900,
    )
    maps = {"ts_idx": {pos.symbol: {900: 0}}, "s3_st_dirs": {pos.symbol: [-sign]}}

    def flip(move):
        return replay._momflip_exit(pos, (900, 0, 0, 0, 100 + sign * move), maps)

    assert flip(5) is None
    assert flip(5.999) == ("MOMFLIP", 100 + sign * 5)
    pos.s3_signal_atr_pips = 0
    assert flip(20) is None
    pos.s3_signal_atr_pips = 5
    pos.entry_ts = 1200
    assert flip(20) is None


def test_replay_protective_exit_precedes_momflip(monkeypatch):
    pos = replay.SimPos(
        symbol="XAUUSD", direction="BUY", lots=1, entry_price=100, sl_price=95,
        tp_price=120, pip_size=1, pip_val=1, digits=2, opened_bar=0, entry_atr_pips=5,
    )
    book = SimpleNamespace(name="NEW", positions=[pos])
    calls = []
    monkeypatch.setattr(replay, "close_position", lambda _b, _p, reason, px, **_k: calls.append((reason, px)))
    monkeypatch.setattr(replay, "_momflip_exit", lambda *_: pytest.fail("protective exit already triggered"))
    replay.manage_book(book, {pos.symbol: {900: (900, 100, 110, 90, 108)}}, 900)
    assert calls == [("SL", 95)]
