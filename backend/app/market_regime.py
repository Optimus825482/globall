"""Kapanmış mumlardan piyasa rejimi çıkaran ortak, saf (deterministik) modül.

Amaç
----
RADAR (klasik skor kolu) ve S3 (SuperTrend + RSI pullback kolu) girişlerini
piyasa rejimine göre yönetmek için tek bir kaynak kullanmak: hem canlı/paper
motoru (``app.routers.forex``) hem replay motoru
(``scripts/forex_replay_backtest.py``) aynı fonksiyonu çağırır.

Tasarım kuralları
-----------------
* **Yalnızca kapanmış mumlar**: çağıran taraf karar barına kadar olan kapalı
  barları verir. Fonksiyon gelecekteki barları görmez; aynı girdi her zaman
  aynı çıktıyı üretir (rastgelelik, ağ, dosya, saat bağımlılığı yoktur).
* **Son ``LOOKBACK`` bar**: gösterge tohumları (Wilder ATR/ADX, EMA) pencere
  başına bağlı olduğundan canlı ve replay aynı pencereyi kullanır. Böylece aynı
  bar için iki motorda aynı rejim etiketi çıkar.
* **Eksik/bozuk veri fail-open**: yetersiz bar, None/NaN/∞ veya geçersiz OHLC
  durumunda ``UNKNOWN`` döner. Rejim kapısı ``UNKNOWN`` rejiminde varsayılan
  (mevcut) davranışı korur; ölçüm eksikliği işlemi sessizce kesmez.
* **Varsayılan kapalı**: adaptif politika yalnızca açıkça etkinleştirilir
  (canlıda ``regime_adaptive_enabled=False``, replay'de ``--regime-adaptive``
  yoksa davranış değişmez).

Rejim sınıfları
---------------
* ``HIGH_VOL``: ATR(14)/ATR(100) >= 1.5 — oynaklık genişlemesi / panik benzeri
  stres. Önceliklidir (trend olsa bile risk yönetimi bunu ayrı görür).
* ``TREND``: ADX(14) >= 25 ve EMA(9/21/50) aynı yönde dizilmiş — trend
  genişlemesi.
* ``RANGE``: yukarıdakiler sağlanmıyor — yatay/testere rejim.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

REGIME_TREND = "TREND"
REGIME_RANGE = "RANGE"
REGIME_HIGH_VOL = "HIGH_VOL"
REGIME_UNKNOWN = "UNKNOWN"
REGIMES = (REGIME_TREND, REGIME_RANGE, REGIME_HIGH_VOL)

#: Aynı bar için canlı/replay paritesini garanti eden pencere (bar).
LOOKBACK = 240
#: Alt sınır: ATR(100) + Wilder ısınması için ~120 bar yeterli.
MIN_BARS = 120

#: Eşikler (tek yerde; test ve rapor bu değerleri referans alır).
ADX_PERIOD = 14
ATR_FAST = 14
ATR_SLOW = 100
EMA_FAST = 9
EMA_MID = 21
EMA_SLOW = 50
ADX_TREND_MIN = 25.0
HIGH_VOL_RATIO = 1.5
ER_PERIOD = 10
#: TREND için Kaufman verimlilik alt sınırı: düşük verimli testere, ADX/EMA
#: hizalansa bile trend sayılmaz (LuxAlgo/standart ~0.15 gürültü eşiği; muhafazakâr 0.25).
ER_TREND_MIN = 0.25

#: Politika sürümü (rapor ve testlerde izlenir).
POLICY_VERSION = "regime-adaptive-v1"

#: Kolun rejim başına açık/kapalı ve lot çarpanı. Sıra: (allow, risk_mult).
#: ``radar`` = klasik skor kolu (entry_source None / "classic" / "radar");
#: ``s3_5m`` / ``s3_15m`` = S3 kolları. Diğer kollar bu politikadan etkilenmez.
#:
#: v1 (seçici): Eylül–Kasım eğitim döneminde
#:   * RADAR RANGE'da iki maliyet senaryosunda da negatif (baz -238, stres -263 USD),
#:     HIGH_VOL'da negatif (baz -265 USD) → yalnız TREND'de açık.
#:   * S3 TREND ve RANGE'da pozitif; HIGH_VOL'da 6 dönemin 5'inde negatif
#:     (baz -147 USD, stres -139 USD) → HIGH_VOL'da kapalı.
#: Ayrıntı: reports/fx_regime/README.md
POLICY_V1: Dict[str, Dict[str, Tuple[bool, float]]] = {
    REGIME_TREND: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_RANGE: {"radar": (False, 0.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_HIGH_VOL: {"radar": (False, 0.0), "s3_5m": (False, 0.0), "s3_15m": (False, 0.0)},
    # Ölçüm yapılamadıysa mevcut davranış korunur (fail-open).
    REGIME_UNKNOWN: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
}

#: Yalnızca yüksek oynaklıkta iki kolu da durduran daha muhafazakâr alternatif.
#: S3 tarafı v1 ile aynıdır; RADAR RANGE'da açık kalır (Aralık doğrulamasında
#: RADAR'ın tek kârlı rejimi RANGE olduğu için karşılaştırma kolu).
POLICY_HIGH_VOL_ONLY: Dict[str, Dict[str, Tuple[bool, float]]] = {
    REGIME_TREND: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_RANGE: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_HIGH_VOL: {"radar": (False, 0.0), "s3_5m": (False, 0.0), "s3_15m": (False, 0.0)},
    REGIME_UNKNOWN: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
}

#: Yalnızca S3 kollarını yüksek oynaklıkta durduran politika; RADAR'a dokunmaz.
#: Daha dar eşik için `compute_features(..., vol_ratio_high=...)` / replay
#: `--regime-vol-ratio` birlikte kullanılır.
POLICY_S3_HIGHVOL: Dict[str, Dict[str, Tuple[bool, float]]] = {
    REGIME_TREND: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_RANGE: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_HIGH_VOL: {"radar": (True, 1.0), "s3_5m": (False, 0.0), "s3_15m": (False, 0.0)},
    REGIME_UNKNOWN: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
}

#: İşlem kesmeyen risk-azaltıcı varyant: TREND/RANGE/UNKNOWN ``POLICY_S3_HIGHVOL``
#: ile aynı; HIGH_VOL'da S3 kolları açık kalır, risk çarpanı yarıya iner.
POLICY_S3_HIGHVOL_RISK_HALF: Dict[str, Dict[str, Tuple[bool, float]]] = {
    REGIME_TREND: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_RANGE: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_HIGH_VOL: {"radar": (True, 1.0), "s3_5m": (True, 0.5), "s3_15m": (True, 0.5)},
    REGIME_UNKNOWN: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
}

#: Aynı varyantın daha agresif risk azaltımı: HIGH_VOL'da S3 risk çarpanı 0.25.
POLICY_S3_HIGHVOL_RISK_QUARTER: Dict[str, Dict[str, Tuple[bool, float]]] = {
    REGIME_TREND: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_RANGE: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
    REGIME_HIGH_VOL: {"radar": (True, 1.0), "s3_5m": (True, 0.25), "s3_15m": (True, 0.25)},
    REGIME_UNKNOWN: {"radar": (True, 1.0), "s3_5m": (True, 1.0), "s3_15m": (True, 1.0)},
}

POLICIES: Dict[str, Dict[str, Dict[str, Tuple[bool, float]]]] = {
    "v1": POLICY_V1,
    "symbol_adaptive": POLICY_HIGH_VOL_ONLY,
    "directional": POLICY_V1,
    "directional_range80": POLICY_HIGH_VOL_ONLY,
    "highvol_only": POLICY_HIGH_VOL_ONLY,
    "s3_highvol": POLICY_S3_HIGHVOL,
    "s3_highvol_only": POLICY_S3_HIGHVOL,
    "s3_highvol_risk_half": POLICY_S3_HIGHVOL_RISK_HALF,
    "s3_highvol_risk_quarter": POLICY_S3_HIGHVOL_RISK_QUARTER,
}


def _finite(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def normalize_bars(bars: Optional[Iterable[Any]]) -> List[Tuple[float, float, float]]:
    """Girdiyi ``[(high, low, close), ...]`` listesine çevirir; bozukları atar.

    Kabul edilen bar biçimleri:
    * mapping: ``{"high": .., "low": .., "close": ..}``
    * 5'li tuple/liste: ``(ts, open, high, low, close)`` (replay/mt5)
    * 4'lü tuple/liste: ``(open, high, low, close)``
    * 3'lü tuple/liste: ``(high, low, close)``
    """
    out: List[Tuple[float, float, float]] = []
    for b in bars or []:
        if isinstance(b, dict):
            h, l, c = _finite(b.get("high")), _finite(b.get("low")), _finite(b.get("close"))
        else:
            try:
                n = len(b)
            except TypeError:
                continue
            if n >= 5:
                h, l, c = _finite(b[2]), _finite(b[3]), _finite(b[4])
            elif n == 4:
                h, l, c = _finite(b[1]), _finite(b[2]), _finite(b[3])
            elif n == 3:
                h, l, c = _finite(b[0]), _finite(b[1]), _finite(b[2])
            else:
                continue
        if h is None or l is None or c is None:
            continue
        if h < l or h <= 0 or l <= 0 or c <= 0:
            continue
        out.append((h, l, c))
    return out


def _wilder_atr(trs: Sequence[float], period: int) -> float:
    if len(trs) < period:
        return float("nan")
    val = sum(trs[:period]) / period
    for tr in trs[period:]:
        val = (val * (period - 1) + tr) / period
    return val


def _ema(closes: Sequence[float], period: int) -> float:
    k = 2.0 / (period + 1.0)
    val = closes[0]
    for c in closes[1:]:
        val += k * (c - val)
    return val


def _adx(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
         period: int) -> float:
    n = len(closes)
    if n < 2 * period + 1:
        return float("nan")
    plus_dm: List[float] = []
    minus_dm: List[float] = []
    trs: List[float] = []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm.append(up if (up > down and up > 0.0) else 0.0)
        minus_dm.append(down if (down > up and down > 0.0) else 0.0)
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                       abs(lows[i] - closes[i - 1])))
    sm_tr = sum(trs[:period])
    sm_p = sum(plus_dm[:period])
    sm_m = sum(minus_dm[:period])
    dxs: List[float] = []
    for j in range(period, len(trs)):
        sm_tr = sm_tr - sm_tr / period + trs[j]
        sm_p = sm_p - sm_p / period + plus_dm[j]
        sm_m = sm_m - sm_m / period + minus_dm[j]
        if sm_tr <= 0.0:
            continue
        pdi = 100.0 * sm_p / sm_tr
        mdi = 100.0 * sm_m / sm_tr
        denom = pdi + mdi
        if denom > 0.0:
            dxs.append(100.0 * abs(pdi - mdi) / denom)
    if len(dxs) < period:
        return float("nan")
    adx = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx


def compute_features(bars: Optional[Iterable[Any]], *,
                     adx_min: float = ADX_TREND_MIN,
                     vol_ratio_high: float = HIGH_VOL_RATIO,
                     er_trend_min: float = ER_TREND_MIN,
                     lookback: int = LOOKBACK,
                     min_bars: int = MIN_BARS) -> Dict[str, Any]:
    """Son kapanmış mumlardan rejim özelliklerini ve etiketi hesaplar.

    Dönen sözlük: ``available``, ``regime``, ``reason``, ``bars`` (kullanılan
    bar sayısı), ``adx``, ``atr_fast``, ``atr_slow``, ``vol_ratio``, ``er``,
    ``ema_fast``, ``ema_mid``, ``ema_slow``, ``ema_aligned``, ``close``,
    ``method``. Eksik veride ``available=False`` ve ``regime=UNKNOWN``.
    """
    norm = normalize_bars(bars)
    if lookback and len(norm) > lookback:
        norm = norm[-int(lookback):]
    n = len(norm)
    base: Dict[str, Any] = {
        "available": False, "method": "deterministic_thresholds_v1",
        "bars": n, "regime": REGIME_UNKNOWN, "reason": "insufficient_data",
        "adx": None, "atr_fast": None, "atr_slow": None, "vol_ratio": None,
        "er": None, "ema_fast": None, "ema_mid": None, "ema_slow": None,
        "ema_aligned": False, "close": None,
    }
    if n < max(int(min_bars), 2 * ADX_PERIOD + 2):
        return base
    highs = [b[0] for b in norm]
    lows = [b[1] for b in norm]
    closes = [b[2] for b in norm]
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
               abs(lows[i] - closes[i - 1])) for i in range(1, n)]
    atr_fast = _wilder_atr(trs, ATR_FAST)
    atr_slow = _wilder_atr(trs, ATR_SLOW)
    adx = _adx(highs, lows, closes, ADX_PERIOD)
    if not (math.isfinite(atr_fast) and math.isfinite(atr_slow) and math.isfinite(adx)) or atr_slow <= 0:
        base["reason"] = "indicator_nan"
        return base
    ema_fast = _ema(closes, EMA_FAST)
    ema_mid = _ema(closes, EMA_MID)
    ema_slow = _ema(closes, EMA_SLOW)
    trend_side = ("BUY" if ema_fast > ema_mid > ema_slow else
                  "SELL" if ema_fast < ema_mid < ema_slow else None)
    aligned = trend_side is not None
    p = min(ER_PERIOD, n - 1)
    net = abs(closes[-1] - closes[-1 - p])
    path = sum(abs(closes[i] - closes[i - 1]) for i in range(n - p, n))
    er = net / path if path > 0 else 0.0
    vol_ratio = atr_fast / atr_slow
    if vol_ratio >= float(vol_ratio_high):
        regime, reason = REGIME_HIGH_VOL, "atr_expansion"
    elif adx >= float(adx_min) and aligned and er >= float(er_trend_min):
        regime, reason = REGIME_TREND, "adx_ema_aligned_and_efficient"
    else:
        regime, reason = REGIME_RANGE, "no_trend_or_expansion"
    base.update({
        "available": True, "regime": regime, "reason": reason,
        "adx": round(adx, 2), "atr_fast": atr_fast, "atr_slow": atr_slow,
        "vol_ratio": round(vol_ratio, 3), "er": round(er, 3),
        "ema_fast": round(ema_fast, 6), "ema_mid": round(ema_mid, 6),
        "ema_slow": round(ema_slow, 6), "ema_aligned": bool(aligned), "trend_side": trend_side,
        "close": closes[-1],
    })
    return base


def classify(bars: Optional[Iterable[Any]], **kwargs: Any) -> str:
    """Sadece rejim etiketini döndürür (``TREND``/``RANGE``/``HIGH_VOL``/``UNKNOWN``)."""
    return str(compute_features(bars, **kwargs).get("regime") or REGIME_UNKNOWN)


def arm_key(entry_source: Optional[str]) -> Optional[str]:
    """Replay/canlı aday kaynağını politika anahtarına çevirir.

    Dönen ``None`` ise kaynak bu politikanın kapsamı dışındadır (dokunulmaz).
    """
    src = str(entry_source or "").strip().lower()
    if src in ("", "classic", "radar", "radar_m5", "m1_m5_radar_scalper"):
        return "radar"
    if src == "s3_5m":
        return "s3_5m"
    if src == "s3_15m":
        return "s3_15m"
    if src.startswith("s3_"):
        return "s3_5m"
    return None


# Frozen exploratory policy. Keep the raw technical gate independent of news bonuses.
RADAR_MIN_SCORE = {
    "BTCUSD": {REGIME_TREND: 90.0, REGIME_RANGE: 80.0},
    "XAUUSD": {REGIME_TREND: 82.0, REGIME_RANGE: 88.0},
}
S3_TREND_ONLY = frozenset({"EURUSD", "GBPUSD", "US30"})


def cap_btc_lots(lots: float, sl_pips: float, pip_val: float, budget_usd: float) -> float:
    """Round down the final BTC stop budget. Never raise volume to the broker minimum."""
    if not all(math.isfinite(v) and v > 0 for v in (lots, sl_pips, pip_val, budget_usd)):
        return 0.0
    per_lot = sl_pips * pip_val
    if not math.isfinite(per_lot) or per_lot <= 0:
        return 0.0
    steps = min(lots, budget_usd / per_lot) * 100
    if not math.isfinite(steps):
        return 0.0
    return math.floor(steps + 1e-10) / 100


def adaptive_decision(entry_source: Optional[str], regime: Optional[str], *,
                      policy: Optional[Dict[str, Dict[str, Tuple[bool, float]]]] = None,
                      policy_name: Optional[str] = None,
                      symbol: Optional[str] = None,
                      trend_side: Optional[str] = None,
                      action: Optional[str] = None,
                      score: Optional[float] = None,
                      s3_btc_budget_pct: Optional[float] = None) -> Dict[str, Any]:
    """Kaynak + rejim için ``{"allow", "risk_mult", "reason", "arm", "regime"}``.

    Kapsam dışı kol, bilinmeyen rejim veya tanımsız kombinasyon: izin ver +
    çarpan 1.0 (fail-open; mevcut davranışı değiştirmez).
    """
    arm = arm_key(entry_source)
    reg = str(regime or REGIME_UNKNOWN).upper()
    chosen_name = str(policy_name or "v1")
    out = {"allow": True, "risk_mult": 1.0, "reason": "not_applicable",
           "arm": arm, "regime": reg, "policy_name": chosen_name,
           "policy_version": f"{POLICY_VERSION}:{chosen_name}"}
    if arm is None:
        return out
    sym = str(symbol or "").strip().upper()
    scoped = policy is None and chosen_name == "symbol_adaptive" and arm in ("radar", "s3_5m")
    if scoped and sym == "BTCUSD":
        # Independent of session multipliers, including when regime data is unavailable.
        # BTC stop bütçesi: RADAR sabit 0.5 (btc_grid: %100 stres negatif); S3 ayar sürülür.
        out["btc_budget_factor"] = 0.5
        if arm == "s3_5m" and s3_btc_budget_pct is not None:
            try:
                _pct = float(s3_btc_budget_pct)
            except (TypeError, ValueError):
                _pct = 50.0
            if math.isfinite(_pct):
                out["btc_budget_factor"] = max(0.0, min(1.0, _pct / 100.0))
    if reg not in REGIMES and reg != REGIME_UNKNOWN:
        out["reason"] = "unknown_regime_fail_open"
        return out
    table = policy if policy is not None else POLICIES.get(chosen_name, POLICY_V1)
    rule = (table.get(reg) or {}).get(arm)
    if rule is None:
        out["reason"] = "unconfigured_fail_open"
        return out
    allow, mult = rule
    if scoped and arm == "s3_5m" and sym in S3_TREND_ONLY and reg == REGIME_RANGE:
        out.update(allow=False, risk_mult=0.0, reason="s3_symbol_range")
        return out
    # Use unrounded EMA order from the same closed candles as the classifier.
    if (policy is None and arm == "radar" and allow
            and chosen_name in ("directional", "directional_range80", "symbol_adaptive")):
        reason = None
        if reg == REGIME_TREND and (trend_side not in ("BUY", "SELL") or action != trend_side):
            reason = "trend_mismatch"
        elif scoped and reg in RADAR_MIN_SCORE.get(sym, {}):
            out["min_score"] = RADAR_MIN_SCORE[sym][reg]
            if (_finite(score) or 0.0) < out["min_score"]:
                reason = "symbol_regime_score"
        elif reg == REGIME_RANGE and (_finite(score) or 0.0) < 80.0:
            reason = "range_score_below_80"
        if reason:
            out.update(allow=False, risk_mult=0.0, reason=reason)
            return out
    out["allow"] = bool(allow)
    out["risk_mult"] = float(mult) if allow else 0.0
    out["reason"] = "allowed" if allow else "regime_blocked"
    return out


def regime_for_bars(bars: Optional[Iterable[Any]]) -> str:
    """Kısayol: kapanmış barlar → rejim («UNKNOWN» dahil)."""
    return classify(bars)


def format_regime_turkish(regime: Optional[str]) -> str:
    return {
        REGIME_TREND: "Trend",
        REGIME_RANGE: "Yatay/Testere",
        REGIME_HIGH_VOL: "Yüksek Oynaklık",
        REGIME_UNKNOWN: "Bilinmiyor",
    }.get(str(regime or REGIME_UNKNOWN).upper(), "Bilinmiyor")
