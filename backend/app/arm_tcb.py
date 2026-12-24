"""TCB M5 — Trend Compression Breakout (yeni strateji adayı, araştırma).

Hipotez
-------
Güçlü trend rejiminde (EMA50/EMA200 aynı yön, ADX(14) >= 22) kısa süreli
sıkışma (son 4 barın toplam aralığı <= 1.0 × ATR14) sonrası önceki 4 barın
zirvesi/dibi kapanışla kırılırsa trend devamı gelir.

Kurallar (kapanmış bar i):
  * Long: EMA50 > EMA200, close > EMA200, ADX >= 22,
          max(high[i-3..i]) - min(low[i-3..i]) <= sıkışma_kat * ATR14,
          close[i] > max(high[i-4..i-1])
  * Short: ayna koşullar.
  * SL = 1.5 × ATR14, TP = 2.0 × SL (2R). Aynı yönde cooldown 4 bar.
  * Saf fonksiyon; gelecekteki barları görmez (bar i yalnız i ve öncesi).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

ENTRY_SOURCE = "tcb_m5"
STRATEGY_ID = "TCB_M5"
STRATEGY_LABEL = "Trend Compression Breakout M5"

ADX_MIN = 22.0
#: 4-bar toplam aralık / ATR(14) sıkışma eşiği (1.5: orta seçicilik)
SQUEEZE_ATR = 1.5
SL_ATR = 1.5
TP_R = 2.0
COOLDOWN_BARS = 4
LOOKBACK = 4


def _normalize(bars: Sequence[Any]) -> List[Tuple[float, float, float, float]]:
    out = []
    for b in bars or []:
        if isinstance(b, dict):
            o, h, l, c = b.get("open"), b.get("high"), b.get("low"), b.get("close")
        elif len(b) >= 5:
            o, h, l, c = b[1], b[2], b[3], b[4]
        elif len(b) == 4:
            o, h, l, c = b
        else:
            continue
        try:
            o, h, l, c = float(o), float(h), float(l), float(c)
        except (TypeError, ValueError):
            continue
        if h >= l and h > 0 and l > 0 and c > 0:
            out.append((o, h, l, c))
    return out


def _ema(values: Sequence[float], period: int) -> List[float]:
    k = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _atr(bars: Sequence[Tuple[float, float, float, float]], period: int = 14) -> List[float]:
    trs = []
    for i in range(1, len(bars)):
        h, l, prev_c = bars[i][1], bars[i][2], bars[i - 1][3]
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    if not trs:
        return [0.0] * len(bars)
    atr = [0.0] * len(bars)
    seed = sum(trs[:period]) / min(period, len(trs))
    cur = seed
    for i in range(1, len(bars)):
        if i <= period:
            cur = seed if i == period else sum(trs[:i]) / i
        else:
            cur = (cur * (period - 1) + trs[i - 1]) / period
        atr[i] = cur
    return atr


def _adx(bars: Sequence[Tuple[float, float, float, float]], period: int = 14) -> List[float]:
    n = len(bars)
    out = [0.0] * n
    if n < 2 * period + 1:
        return out
    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, n):
        up = bars[i][1] - bars[i - 1][1]
        down = bars[i - 1][2] - bars[i][2]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        trs.append(max(bars[i][1] - bars[i][2], abs(bars[i][1] - bars[i - 1][3]),
                       abs(bars[i][2] - bars[i - 1][3])))
    sm_tr = sum(trs[:period]); sm_p = sum(plus_dm[:period]); sm_m = sum(minus_dm[:period])
    dxs = []
    for j in range(period, len(trs)):
        sm_tr = sm_tr - sm_tr / period + trs[j]
        sm_p = sm_p - sm_p / period + plus_dm[j]
        sm_m = sm_m - sm_m / period + minus_dm[j]
        if sm_tr <= 0:
            continue
        pdi = 100 * sm_p / sm_tr; mdi = 100 * sm_m / sm_tr
        if pdi + mdi > 0:
            dxs.append(100 * abs(pdi - mdi) / (pdi + mdi))
    if len(dxs) < period:
        return out
    ax = sum(dxs[:period]) / period
    # dx index corresponds to bars index: first dx at bar index period+? dxs[0] uses j=period -> bar index period? bars starting at 1; j in trs corresponds bar j+1? trs[j] is bar index j+1? trs[0] uses bars 1; j=period -> bars[period+1]. So dxs[t] is bar index period+1+t.
    offset = period + 1
    out[offset] = ax
    for k in range(1, len(dxs)):
        if k < period:
            # iç ilk period dx ortalaması tamamlanana kadar 0 bırak
            continue
    # daha net: tüm dx serisi için Wilder ADX: ilk period dx ortalaması, sonra Wilder
    for t in range(offset + period, n):
        dx_idx = t - offset
        if dx_idx < len(dxs):
            ax = (ax * (period - 1) + dxs[dx_idx]) / period
        out[t] = ax
    for t in range(offset, min(offset + period, n)):
        out[t] = 0.0
    return out


def signal_series(bars: Sequence[Any], *, pip_size: float,
                  adx_min: float = ADX_MIN, squeeze_atr: float = SQUEEZE_ATR,
                  sl_atr: float = SL_ATR, tp_r: float = TP_R,
                  cooldown_bars: int = COOLDOWN_BARS) -> List[Optional[Dict[str, Any]]]:
    """Bar i kapanışında tetiklenen sinyal (yoksa None). Look-ahead yok."""
    norm = _normalize(bars)
    n = len(norm)
    out: List[Optional[Dict[str, Any]]] = [None] * len(bars)
    if n < 60 or pip_size <= 0:
        return out
    closes = [b[3] for b in norm]
    ema50 = _ema(closes, 50)
    ema200 = _ema(closes, 200)
    atr = _atr(norm, 14)
    adx = _adx(norm, 14)
    last_signal = -10**9
    for i in range(60, n):
        if i - last_signal <= cooldown_bars:
            continue
        a = atr[i]
        if a <= 0 or adx[i] < adx_min:
            continue
        hi = max(norm[j][1] for j in range(i - LOOKBACK, i + 1))
        lo = min(norm[j][2] for j in range(i - LOOKBACK, i + 1))
        squeeze = (hi - lo) <= squeeze_atr * a
        if not squeeze:
            continue
        prev_hi = max(norm[j][1] for j in range(i - LOOKBACK, i))
        prev_lo = min(norm[j][2] for j in range(i - LOOKBACK, i))
        c = closes[i]
        action = None
        if ema50[i] > ema200[i] and c > ema200[i] and c > prev_hi:
            action = "BUY"
        elif ema50[i] < ema200[i] and c < ema200[i] and c < prev_lo:
            action = "SELL"
        if not action:
            continue
        sl_pips = round(sl_atr * a / pip_size, 1)
        tp_pips = round(sl_pips * tp_r, 1)
        if sl_pips <= 0 or tp_pips <= 0:
            continue
        out[i] = {"action": action, "sl_pips": sl_pips, "tp_pips": tp_pips,
                  "atr": a, "adx": adx[i], "bar_index": i}
        last_signal = i
    return out


def signal_map(bars: Sequence[Any], *, pip_size: float, **kwargs: Any) -> Dict[int, Dict[str, Any]]:
    """Zaman damgası → sinyal eşlemesi (bars 5'li tuple ise time = b[0])."""
    series = signal_series(bars, pip_size=pip_size, **kwargs)
    out = {}
    for i, sig in enumerate(series):
        if sig is None:
            continue
        b = bars[i]
        ts = int(b[0]) if not isinstance(b, dict) else int(b.get("time", 0))
        out[ts] = sig
    return out
