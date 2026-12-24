"""TCB_M5 yeni strateji adayı birim testleri: saf, deterministik, look-ahead yok."""
from __future__ import annotations

import math
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import arm_tcb as t  # noqa: E402


def _bars(n=300):
    out = []
    price = 100.0
    for i in range(n):
        o = price
        price += 0.05 + 0.02 * math.sin(i * 0.4)
        c = price
        h = max(o, c) + 0.01
        l = min(o, c) - 0.01
        out.append((1_700_000_000 + i * 300, o, h, l, c))
    return out


class TestTCB(unittest.TestCase):
    def test_short_series_no_signal(self):
        self.assertTrue(all(x is None for x in t.signal_series(_bars(59), pip_size=0.0001)))

    def test_deterministic(self):
        bars = _bars()
        self.assertEqual(t.signal_series(bars, pip_size=0.0001), t.signal_series(bars, pip_size=0.0001))

    def test_no_lookahead_prefix(self):
        bars = _bars()
        full = t.signal_series(bars, pip_size=0.0001)
        for i in (80, 150, 220):
            pref = t.signal_series(bars[:i + 1], pip_size=0.0001)
            self.assertEqual(pref[-1], full[i])

    def test_signal_fields_and_cooldown(self):
        bars = _bars()
        sigs = t.signal_series(bars, pip_size=0.0001, squeeze_atr=10.0, adx_min=10.0)
        idx = [i for i, s in enumerate(sigs) if s]
        self.assertTrue(idx)
        for a, b in zip(idx, idx[1:]):
            self.assertGreater(b - a, t.COOLDOWN_BARS)
        s = sigs[idx[0]]
        self.assertIn(s["action"], ("BUY", "SELL"))
        self.assertGreater(s["sl_pips"], 0)
        self.assertGreater(s["tp_pips"], s["sl_pips"])

    def test_signal_map_keys_timestamps(self):
        bars = _bars()
        mp = t.signal_map(bars, pip_size=0.0001, squeeze_atr=10.0, adx_min=10.0)
        for ts, sig in mp.items():
            self.assertIsInstance(ts, int)
            self.assertIn(sig["action"], ("BUY", "SELL"))


if __name__ == "__main__":
    unittest.main()
