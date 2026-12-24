"""Sohbet "Fırsat taraması": Forex / Bitcoin / Altın / ABD endekslerinde (Nasdaq 100, Dow Jones) yönlü fırsat bulunca kayıtlı DEMO hesapta işlem açar.

Akış: TradingView toplu taraması → en net adaylar derin analiz (8 dilim, MT5 öncelikli) → burada çok katmanlı
kapılar → geçenler için `forex.open_scan_position` radarın kullandığı MT5 komut kuyruğuyla DEMO hesaba emir yazar.
Açılan işlemler kapanınca Raporlar > İşlem Raporu'nda `Fırsat Taraması (Sohbet)` stratejisiyle görünür.

Güvenceler
  - Yalnızca sohbetteki "Fırsat taraması" düğmesi (mode=opportunity_scan) işlem açar; serbest metin açmaz.
  - Yalnızca DEMO hesap (bkz. `open_scan_position`); motorun açık pozisyon sınırı ve sembol başına tek pozisyon geçerli.
  - Giriş yalnızca MT5 fiyatı varken: Yahoo/MT5 fiyat farkı sahte stop/hedef üretmesin.
  - Kapılar: TradingView yönü + kendi 8 dilimli analizimiz AYNI yönde, zaman dilimi uyumu; haber: açıklanmamış yakın
    yüksek etkili veri varsa bekler; açıklanmış veri sonucu yalnız bilgi notu olarak yazılır (lot küçültmez);
    karşı seviye neredeyse üstündeyse açılmaz (yakınsa not düşülür); seri-SL soğuması ayrıca uygulanır.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("scalper.opportunity")

OPPORTUNITY_UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "EURJPY", "GBPJPY",
                        "EURGBP", "AUDJPY", "AUDNZD", "XAUUSD", "BTCUSD", "USTEC", "US30"]
DEEP_ANALYSIS_TOP = 6              # taramada en net N sembol derin analiz edilir (ilk 4 BEKLE'ye düşerse sonrakiler kaçmasın)
# Hafta sonu forex/altın/endeks kapalı: yalnızca kripto taranır (BTC, ETH ve sistemde tanımlı altcoinler) ve daha çok aday derin analiz edilir.
#: Hafta sonu taraması (forex/emtia kapalı). 2026-11-09: yalnız izinli kriptolar
#: (`config.CRYPTO_ALLOWED_BASES`). Eski liste 10 coin taşıyordu; 7'si ürün
#: kuralıyla emekliye ayrılmıştı ve derin-analiz kotasını boşa harcıyordu.
WEEKEND_UNIVERSE = ["BTCUSD", "ETHUSD", "XRPUSD"]
WEEKEND_DEEP_TOP = 7


def is_weekend(now_ts: Optional[float] = None) -> bool:
    """Forex haftalık kapanışı: Cuma 22:00 UTC (≈ NY 17:00) → Pazar 22:00 UTC. Saf fonksiyon (zaman parametreli)."""
    from datetime import datetime, timezone
    d = datetime.fromtimestamp(time.time() if now_ts is None else now_ts, timezone.utc)
    wd, h = d.weekday(), d.hour
    return wd == 5 or (wd == 4 and h >= 22) or (wd == 6 and h < 22)


def universe_now(now_ts: Optional[float] = None) -> List[str]:
    """Taranacak evren — MOTORUN KURALLARINA uyar (2026-11-09).

    İki tutarsızlık düzeltildi; ikisi de kullanıcı çıktısında görünüyordu:
      * `blocked_symbols` (sembol koruması) yok sayılıyordu → tarama, motorun
        ASLA açmayacağı bir sembolü "en net yönlü fırsat" diye öneriyordu
        (gözlem: AUDNZD önerildi, oysa AUD kümesi kara listede).
      * Kripto allowlist'i (yalnız BTC/ETH/XRP) uygulanmıyordu → hafta sonu
        evreninin 7/10'u sistemin artık işlem yapmadığı emekli coinlerle
        doluyordu (derin analiz kotası boşa gidiyordu).

    Tek çağıran `routers/forex_chat` fırsat taramasıdır; süzme burada yapılınca
    panel ile motor aynı kuralları görür.
    """
    base = list(WEEKEND_UNIVERSE if is_weekend(now_ts) else OPPORTUNITY_UNIVERSE)
    try:
        from app.config import config as _cfg
        base, _dropped = _cfg.filter_crypto_symbols(base)
    except Exception:  # noqa: BLE001 - filtre kurulamazsa evren boş kalmasın
        pass
    try:
        from app.routers import forex as _fx
        blocked = {str(b).strip().upper() for b in (_fx._AUTO_SETTINGS.blocked_symbols or [])}
        if blocked:
            base = [s for s in base if s.strip().upper() not in blocked]
    except Exception:  # noqa: BLE001
        pass
    return base


def deep_top_now(now_ts: Optional[float] = None) -> int:
    return WEEKEND_DEEP_TOP if is_weekend(now_ts) else DEEP_ANALYSIS_TOP

CONSEC_LOSS_COOLDOWN_SEC = 120 * 60  # aynı sembolde 2 ardışık SL sonrası 2 saat dinlenme
SL_ATR_MULT = 1.5                  # stop = 15 dk ATR × 1.5 (scalping nefes payı; yoksa 5m/30m/1h yedeği)
RR = 2.0                           # hedef = stop × 2.0 (1.5R %65 kısmi TP + %35 runner ile uyumlu)
MIN_AGREEMENT = 0.75               # TradingView zaman dilimi uyumu
MIN_TV_AVG = 0.25                  # TradingView ağırlıklı reytingin mutlak değeri
MIN_OWN_SCORE = 2.0                # kendi analiz puanımızın mutlak değeri (analyze_symbol bias eşiğiyle aynı: ±2.0)
MIN_EXPLICIT_SCORE = 1.5           # kullanıcı sohbette AÇIKÇA emir isterse (yön teknikle aynı olmalı) daha düşük puan yeter
MAX_OWN_SCORE = 5.0                # forex_research.analyze_symbol skor tavanı (-5..+5 ölçeği)
BULL_TRAP_SCORE = MAX_OWN_SCORE * 0.88  # aşırı yükseliş eşiği (tavanın %88'i = 4.4)
BULL_TRAP_MIN_AGREE = 0.60         # bu uzlaşının altındaki aşırı BUY boğa tuzağı sayılır
NEWS_BLOCK_MIN = 30                # AÇIKLANMAMIŞ yüksek etkili veriye bu kadar dakika kala giriş yok (sonucu bilinmiyor)
NEWS_LOOKBACK_MIN = 180            # AÇIKLANMIŞ verinin sonucu bu süre boyunca yönü etkiler
NEWS_DECISIVE = 1.0                # ağırlıklı net etki bu eşiği aşarsa destekler/bloklar (2★=1, 3★=2)
NEWS_SUPPORT_SCORE_RELIEF = 0.5    # veri yönü destekliyorsa teknik puan eşiği bu kadar gevşer
LEVEL_CLEARANCE = 0.8              # karşı seviye en az stop mesafesinin bu katı uzakta olmalı; daha yakınsa LOT küçülür
LEVEL_HARD_BLOCK = 0.15            # seviye stop mesafesinin %15'inden de yakınsa (neredeyse üstünde) yine de açılmaz

# t13 Görev 2: sinyal karar barı önceliği (bar başlangıcı + tf süresi ≤ şimdi = kapanmış).
_SIGNAL_BAR_TF_SEC = (("5m", 300), ("15m", 900), ("30m", 1800), ("1h", 3600))


def _signal_bar_ts(analysis: Dict[str, Any], now_ts: Optional[float] = None) -> int:
    """Sinyalin karar bar zamanı (ts): kapanmış son 5m mum (yoksa 15m/30m/1h yedeği).

    FRS tekrar parmak izinin fiyat-bağımsız kimliğidir: karar barı değişmedikçe
    fiyat kovası ne olursa olsun AYNI tetik sayılır; kapanmış mum değiştiyse
    (bar_ts farklı) yeni sinyaldir. Kapanmışlık: bar_başlangıcı + tf süresi ≤ şimdi
    (açık bar sinyal kararı üretemez). Bulunamazsa 0 döner → çağıran eski
    fiyat-kova moduna düşer (fail-open: eksik kanıt engellemez).
    """
    try:
        candles = analysis.get("candles") or {}
        now = time.time() if now_ts is None else float(now_ts)
        for tf, dur in _SIGNAL_BAR_TF_SEC:
            bars = candles.get(tf) or []
            best = 0
            for b in bars:
                try:
                    t = int(b.get("time", 0) or 0)  # dict bar (analiz biçimi)
                except AttributeError:
                    continue                        # tuple/list tarihsel bar → yok say
                except (TypeError, ValueError):
                    continue
                if t > best and t + dur <= now:
                    best = t
            if best:
                return best
    except Exception:  # noqa: BLE001 — kimlik üretilemezse 0 (eski moda düş)
        pass
    return 0



def news_effect(calendar: Optional[Dict[str, Any]], symbol: str, bias: str) -> Dict[str, Any]:
    """Son `NEWS_LOOKBACK_MIN` dakikada AÇIKLANAN verilerin sonucu bu sembolün yönüne ne yapıyor?

    Her açıklanan olay (2★ ağırlık 1, 3★ ağırlık 2) sembolün BUY/SELL tarafını destekler ya da zayıflatır
    (`yon`: +1/-1, verinin beklenti/gerçekleşen sonucundan). Net etki işlem yönüyle aynı işaretteyse DESTEKLER,
    zıtsa ÇELİŞİR. Döner: {"net", "verdict": supports|opposes|neutral, "lines": [...]}.
    """
    sign = 1 if bias == "BUY" else -1
    net, lines = 0.0, []
    for r in (calendar or {}).get("aciklanan_son_6_saat") or []:
        try:
            ago = -int(r.get("dakika", 0))
            d = int((r.get("yon") or {}).get(symbol, 0))
        except (TypeError, ValueError):
            continue
        if d == 0 or ago < 0 or ago > NEWS_LOOKBACK_MIN:
            continue
        w = 2.0 if int(r.get("stars") or 0) >= 3 else 1.0
        z = r.get("z")
        if z is not None:                                 # z-skoru biliniyorsa: gürültüyü ele, büyük sürprizi ağırlıklandır (kart 2.6)
            if abs(float(z)) < 0.5:
                continue
            w *= min(abs(float(z)), 2.0)
        net += w * d
        verdict = r.get("sonuc") or f"gerçekleşen {r.get('actual')}, beklenen {r.get('forecast')}"
        lines.append(f"{r.get('currency', '')} {r.get('title')} ({verdict}) → {'BUY' if d > 0 else 'SELL'} yönünü destekler")
    aligned = net * sign
    verdict = "supports" if aligned >= NEWS_DECISIVE else "opposes" if aligned <= -NEWS_DECISIVE else "neutral"
    return {"net": net, "verdict": verdict, "lines": lines}


def _effective_agreement(analysis: Dict[str, Any], scan_row: Dict[str, Any], bias: str) -> float:
    """Zaman dilimi uzlaşı oranını [0..1] hesaplar (scan_row, analysis veya frames üzerinden)."""
    candidates: List[float] = []
    for src in (scan_row, analysis):
        if src.get("agreement") is not None:
            try:
                candidates.append(float(src["agreement"]))
            except (TypeError, ValueError):
                pass
    frames = analysis.get("frames") or {}
    if isinstance(frames, dict):
        scores: List[float] = []
        for f in frames.values():
            if isinstance(f, dict) and f.get("score") is not None:
                try:
                    scores.append(float(f["score"]))
                except (TypeError, ValueError):
                    pass
        if scores:
            sign = 1.0 if bias == "BUY" else -1.0
            candidates.append(sum(1 for s in scores if s * sign > 0.0) / len(scores))
    return min(candidates) if candidates else 1.0


def plan_trade(analysis: Dict[str, Any], scan_row: Optional[Dict[str, Any]], calendar: Optional[Dict[str, Any]],
               pip_size: float, explicit: bool = False) -> Dict[str, Any]:
    """Saf karar fonksiyonu: {ok, reason, plan?}. Ağ/DB/MT5 yok (test edilebilir)."""
    sym = analysis.get("symbol")
    if not analysis.get("ok"):
        return {"ok": False, "reason": "analiz verisi yok"}
    bias = analysis.get("bias")
    if bias not in ("BUY", "SELL"):
        return {"ok": False, "reason": f"net yön yok (teknik: {bias})"}
    if not explicit:                   # açık kullanıcı komutunda TradingView toplu tarama kapısı aranmaz
        if not scan_row or scan_row.get("direction") != bias:
            return {"ok": False, "reason": "TradingView yönü kendi analizimizle uyumsuz"}
        if float(scan_row.get("agreement", 0)) < MIN_AGREEMENT or abs(float(scan_row.get("average", 0))) < MIN_TV_AVG:
            return {"ok": False, "reason": "zaman dilimleri yeterince hemfikir değil"}
    scan_row = scan_row or {}
    
    # --- Boğa Tuzağı Denetimi (gerçek -5..+5 skor ölçeği) ---
    score_val = float(analysis.get("score") or 0.0)
    agreement = _effective_agreement(analysis, scan_row, bias)
    if bias == "BUY" and score_val >= BULL_TRAP_SCORE and agreement < BULL_TRAP_MIN_AGREE:
        return {"ok": False, "reason": "AI Tuzak Tespiti: İndikatör uzlaşısı düşük, Boğa Tuzağı (Bull Trap) riski"}
    
    if analysis.get("price_source") not in ("mt5_tick", "mt5_mum"):
        return {"ok": False, "reason": "MT5 anlık fiyatı yok (emir MT5'ten gideceği için gerekli)"}
    frames = analysis.get("frames") or {}
    # 8 zaman dilimli analize yalnız 15m gürültü stopu takmak dar SL → şişen lot → erken SL üretiyordu.
    # 15m ATR × 1.5 ile 1h ATR × 1.0'ın büyüğünü esas al (yoksa 5m/30m/1h yedeği).
    atr_15m = (frames.get("15m") or {}).get("atr")
    atr_1h = (frames.get("1h") or {}).get("atr")
    atr = (
        atr_15m
        or (frames.get("5m") or {}).get("atr")
        or (frames.get("30m") or {}).get("atr")
        or atr_1h
        or analysis.get("atr")
    )
    price = float(analysis.get("price") or 0)
    if not atr or price <= 0 or pip_size <= 0:
        return {"ok": False, "reason": "ATR/fiyat verisi eksik"}
    for e in (calendar or {}).get("yaklasan_24_saat") or []:
        try:
            if int(e.get("stars") or 0) >= 3 and 0 <= int(e.get("dakika", 9999)) <= NEWS_BLOCK_MIN:
                return {"ok": False, "reason": f"{NEWS_BLOCK_MIN} dk içinde yüksek etkili veri: {e.get('title', '')}"}
        except (TypeError, ValueError):
            continue
    # Açıklanmış verinin SONUCU teknik yönü destekler ya da bloklar (veri varsa bile sonuca bakılır).
    effect = news_effect(calendar, sym, bias)
    size_notes = []
    if effect["verdict"] == "opposes":
        size_notes.append("açıklanan veri teknik yönle çelişiyor: %s" % "; ".join(effect["lines"][:2]))
    min_score = (MIN_EXPLICIT_SCORE if explicit else MIN_OWN_SCORE) - (NEWS_SUPPORT_SCORE_RELIEF if effect["verdict"] == "supports" else 0.0)
    if abs(float(analysis.get("score", 0))) < min_score:
        return {"ok": False, "reason": "teknik sinyal gücü düşük"}
    sl_dist = SL_ATR_MULT * float(atr)
    if atr_1h and float(atr_1h) > 0:
        sl_dist = max(sl_dist, float(atr_1h))
    tp_dist = RR * sl_dist
    lv = analysis.get("levels") or {}
    opposing = (lv.get("resistances") if bias == "BUY" else lv.get("supports")) or []
    if opposing:
        gap = abs(float(opposing[0]["price"]) - price)
        if gap < LEVEL_CLEARANCE * sl_dist:
            kind = "dirence" if bias == "BUY" else "desteğe"
            if gap < LEVEL_HARD_BLOCK * sl_dist:
                return {"ok": False, "reason": f"{kind} neredeyse üzerinde ({gap / pip_size:.0f} pip); hedefe yer yok"}
            size_notes.append(f"{kind} yakın ({gap / pip_size:.0f} pip)")
    # PERAKENDE KONUMLANMA (Myfxbook) + BİLEŞİK SENTIMENT: VETO ETMEZ, destek amaçlıdır.
    # Kalabalık (%80+) teknik sinyalle AYNI yönde aşırı yığılmışsa not düşülür (lot küçültülmez);
    # ters yöndeyse likidite desteği notu eklenir.
    try:
        from app import retail_sentiment as _rs
        retail = _rs.brief(sym)
    except Exception:  # noqa: BLE001
        retail = {}
    sentiment_info: Dict[str, Any] = {}
    try:
        from app import sentiment_index as _si
        _s = _si.summarize(sym)
        if isinstance(_s, dict) and _s.get("coverage", 0) > 0:
            sentiment_info = {"score": round(float(_s.get("score") or 0.0), 1), "label": _s.get("label")}
    except Exception:  # noqa: BLE001
        sentiment_info = {}

    retail_support_note = ""
    if isinstance(retail, dict) and retail:
        _lp = float(retail.get("long_pct") or 0.0)
        _sp = float(retail.get("short_pct") or 0.0)
        if bias == "BUY" and _lp >= 80.0:
            size_notes.append(f"perakende aşırı LONG (%{_lp:.0f})")
        elif bias == "SELL" and _sp >= 80.0:
            size_notes.append(f"perakende aşırı SHORT (%{_sp:.0f})")
        elif (bias == "SELL" and _lp >= 80.0) or (bias == "BUY" and _sp >= 80.0):
            retail_support_note = f"; perakende kalabalığına ters yön (likidite desteği)"

    # Standartlaştırılmış SMC (Order Block + BOS/CHoCH + Likidite) & Episodik Dersler
    smc_info: Dict[str, Any] = {}
    try:
        from app import smc_engine as _smc
        c15 = (analysis.get("candles") or {}).get("15m") or (analysis.get("candles") or {}).get("1h") or []
        if c15:
            smc_info = _smc.analyze_smc(c15, direction=bias)
    except Exception:  # noqa: BLE001
        smc_info = {}

    reflection_info: Dict[str, Any] = {}
    try:
        from app import episodic_reflection as _er
        reflection_info = _er.retrieve_relevant_lessons(str(sym or ""), bias, "FIRSAT_TARAMASI", limit=3)
    except Exception:  # noqa: BLE001
        reflection_info = {}

    return {"ok": True, "reason": "tüm kapılar geçti", "plan": {
        "symbol": sym, "direction": bias, "entry_price": price, "sl_pips": round(sl_dist / pip_size, 1),
        "tp_pips": round(tp_dist / pip_size, 1), "atr_pips": round(float(atr) / pip_size, 1), "score": analysis.get("score"),
        # t13 Görev 2: sinyal kimliği — kapanmış karar barı ts'i (fiyat-bağımsız tekrar parmak izi)
        "bar_ts": _signal_bar_ts(analysis),
        "news": effect, "retail": retail, "sentiment": sentiment_info,
        "smc": smc_info, "reflection": reflection_info,
        "note": (f"Kullanıcı komutuyla; teknik {bias} ({float(analysis.get('score', 0)):+.1f})" if explicit else
                 f"Teknik {bias} ({float(analysis.get('score', 0)):+.1f}), TradingView {scan_row.get('summary')}, "
                 f"uyum %{int(float(scan_row.get('agreement', 0)) * 100)}")
                + (f"; haber DESTEKLİYOR: {effect['lines'][0]}" if effect["verdict"] == "supports" else "")
                + retail_support_note
                + (f"; not: " + " | ".join(size_notes) if size_notes else "")}}


async def open_from_scan(analyses: Dict[str, Dict[str, Any]], scan: Dict[str, Any],
                         calendar: Optional[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Tarama sırasına göre adayları değerlendirir; uygun olanlar için DEMO hesaba emir yazar.

    Dönen: {"opened": [...], "skipped": [{"symbol","reason"}]}.
    """
    from app.routers import forex as fx

    rows = {r["symbol"]: r for r in (scan or {}).get("all", [])}
    opened: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for sym, analysis in analyses.items():
        spec = fx.get_symbol_trading_specs(sym)
        verdict = plan_trade(analysis, rows.get(sym), calendar, float(spec.get("pip_size") or 0))
        if not verdict["ok"]:
            skipped.append({"symbol": sym, "reason": verdict["reason"]})
            continue
        plan = verdict["plan"]
        await _open_verified(fx, sym, plan, spec, opened, skipped)
    return {"opened": opened, "skipped": skipped}


# --------------------------------------------------------------------------- sohbette açık emir komutu
_TR_FOLD = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
_BUY_RE = re.compile(r"\b(?:buy|long|al|alim|alis)\b")
_SELL_RE = re.compile(r"\b(?:sell|short|sat|satis)\b")
_OPEN_RE = re.compile(r"\bac\b|\bac(?:sin|ar|abilir|amiyor|mak)\w*")
_NOT_A_COMMAND = ("neden", "niye", "nicin", "acildi", "acilmadi", "acilmiyor", "acti", "actim", "acmiyor", "acik",
                  "mantikli", "sence", "uygun mu", "dogru mu", "olur mu", "acmasin", "acma ")


def parse_open_request(text: str, symbols: List[str]) -> Optional[Dict[str, str]]:
    """Saf fonksiyon: "BTC sell aç" / "altında buy açar mısın" → {"symbol","direction"}; komut değilse None.

    Güvenceler: tek sembol + tek yön + açık "aç" fiili şart; soru/olumsuz kalıplar ("neden açmıyor", "mantıklı mı") komut sayılmaz;
    saat içeren mesajlar (zamanlanmış iş) buraya düşmez.
    """
    from app import scheduled_actions as sa
    t = str(text or "").translate(_TR_FOLD).lower()
    if sa._TIME_RE.search(t) or sa._TIME_SPACE_RE.search(t):
        return None
    if any(w in t for w in _NOT_A_COMMAND) or not _OPEN_RE.search(t):
        return None
    buy, sell = bool(_BUY_RE.search(t)), bool(_SELL_RE.search(t))
    if buy == sell or len(symbols) != 1:
        return None
    return {"symbol": symbols[0], "direction": "BUY" if buy else "SELL"}


async def open_requested(analysis: Dict[str, Any], direction: str, calendar: Optional[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Kullanıcının sohbette açıkça istediği işlemi aynı kapılardan (daha düşük puan eşiğiyle) DEMO hesaba yazar.

    Kapılar: teknik yön istenen yönle AYNI olmalı (aksi halde açılmaz), MT5 fiyatı, yaklaşan yüksek etkili veri, haber çelişkisi
    (lot küçülür), seviye boşluğu (lot küçülür), lot/risk bütçesi, açık pozisyon/DEMO denetimi. Soğuma yoktur.
    """
    from app.routers import forex as fx
    sym = str(analysis.get("symbol") or "")
    opened: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    spec = fx.get_symbol_trading_specs(sym)
    if analysis.get("ok") and analysis.get("bias") in ("BUY", "SELL") and analysis["bias"] != direction:
        skipped.append({"symbol": sym, "reason": f"teknik yön {analysis['bias']}, istenen {direction}: ters yönde açılmadı"})
        return {"opened": opened, "skipped": skipped}
    verdict = plan_trade(analysis, None, calendar, float(spec.get("pip_size") or 0), explicit=True)
    if not verdict["ok"]:
        skipped.append({"symbol": sym, "reason": verdict["reason"]})
        return {"opened": opened, "skipped": skipped}
    await _open_verified(fx, sym, verdict["plan"], spec, opened, skipped)
    return {"opened": opened, "skipped": skipped}


async def _open_verified(fx: Any, sym: str, plan: Dict[str, Any], spec: Dict[str, Any],
                         opened: List[Dict[str, Any]], skipped: List[Dict[str, Any]]) -> None:
    """Kapılardan geçmiş planı lot hesabıyla DEMO hesaba yazar (opened/skipped listelerine ekler)."""
    # 1) Spread / ATR ve Spread / SL Maliyet Kapısı
    try:
        spread_pips = float((getattr(fx, "_LIVE_SPREAD_PIPS", {}) or {}).get(sym) or 0.0)
        atr_pips = float(plan.get("atr_pips") or 0.0)
        sl_pips_val = float(plan.get("sl_pips") or 0.0)
        is_crypto = bool(fx.is_crypto_symbol(sym)) if hasattr(fx, "is_crypto_symbol") else False
        max_ratio = 0.35 if is_crypto else 0.25
        if spread_pips > 0 and atr_pips > 0 and (spread_pips / atr_pips) > max_ratio:
            skipped.append({
                "symbol": sym,
                "reason": f"spread/ATR oranı yüksek ({spread_pips:.1f}/{atr_pips:.1f} = {spread_pips / atr_pips:.2f} > {max_ratio:.2f})",
            })
            return
        max_sl_cost = 0.25
        if spread_pips > 0 and sl_pips_val > 0 and (spread_pips / sl_pips_val) > max_sl_cost:
            skipped.append({
                "symbol": sym,
                "reason": f"spread/SL maliyeti yüksek ({spread_pips:.1f}/{sl_pips_val:.1f} = %{spread_pips / sl_pips_val * 100:.0f} > %{max_sl_cost * 100:.0f})",
            })
            return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat spread/ATR kapısı hatası (%s): %s", sym, exc)

    # 2) DXY Rejim Kapısı
    try:
        if getattr(getattr(fx, "_AUTO_SETTINGS", None), "dxy_filter_enabled", False):
            dxy = fx.get_dxy_regime() if hasattr(fx, "get_dxy_regime") else None
            if dxy is not None and hasattr(fx, "dxy_entry_veto"):
                veto = fx.dxy_entry_veto(sym, plan["direction"], dxy)
                if veto == "dxy_conflict":
                    skipped.append({"symbol": sym, "reason": "DXY dolar rejimiyle çelişiyor"})
                    return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat DXY kapısı hatası (%s): %s", sym, exc)

    # 3) Korelasyon Kalkanı (aynı sembol hariç — kârlı piramitlemeyi kendiyle engellemez)
    try:
        if getattr(getattr(fx, "_AUTO_SETTINGS", None), "correlation_guard", False):
            bias = fx.get_usd_bias(sym, plan["direction"]) if hasattr(fx, "get_usd_bias") else "USD_NEUTRAL"
            if bias != "USD_NEUTRAL":
                canon = fx.canonical_symbol if hasattr(fx, "canonical_symbol") else (lambda s: str(s).upper())
                self_key = canon(sym)
                mt5_st = getattr(fx, "_MT5_STATE", None) or {}
                auto_st = getattr(fx, "_AUTO_STATE", None) or {}
                corr_positions = []
                for p in list(mt5_st.get("open_positions") or []) + list(auto_st.get("open_positions") or []):
                    psym = str(p.get("symbol") or "").upper()
                    if not psym or canon(psym) == self_key:
                        continue
                    corr_positions.append((psym, fx.get_usd_bias(psym, p.get("direction", "BUY"))))
                for c in list(mt5_st.get("pending_commands") or []):
                    if c.get("action") == "OPEN_ORDER":
                        csym = str(c.get("symbol") or "").upper()
                        if not csym or canon(csym) == self_key:
                            continue
                        corr_positions.append((csym, fx.get_usd_bias(csym, c.get("direction", "BUY"))))
                if corr_positions and hasattr(fx, "_FX_CORR"):
                    ok, why = fx._FX_CORR.cluster_check(sym, bias, corr_positions)
                    if not ok:
                        skipped.append({
                            "symbol": sym,
                            "reason": f"korelasyon kalkanı: {why or 'aynı USD yönünde yoğunlaşma'}",
                        })
                        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat korelasyon kapısı hatası (%s): %s", sym, exc)

    # 4) EV Kalkanı Kapısı (son 24s zarar üreten bloke sembole giriş yok)
    try:
        if hasattr(fx, "get_all_symbol_ev_status"):
            ev_res = fx.get_all_symbol_ev_status(time.time())
            sym_u = str(sym or "").upper()
            for ev_item in (ev_res or {}).get("symbols") or []:
                if str(ev_item.get("symbol") or "").upper() == sym_u and ev_item.get("is_blocked"):
                    skipped.append({
                        "symbol": sym,
                        "reason": f"EV Kalkanı bloke ({ev_item.get('reason') or 'son 24s zarar limiti'})",
                    })
                    return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat EV kalkanı kapısı hatası (%s): %s", sym, exc)

    # 5) Radar Faz 1 & Faz 2 Quant / Makro Kalkanı (Kalman aşırı uzama, Hurst testere, HMM şok, Makro karşıtlık)
    try:
        rc = getattr(fx, "_RADAR_CACHE", None)
        if isinstance(rc, tuple) and len(rc) >= 2 and isinstance(rc[1], dict):
            sym_u = str(sym or "").upper()
            rcand = next((c for c in (rc[1].get("candidates") or []) if str(c.get("symbol") or "").upper() == sym_u), None)
            if isinstance(rcand, dict):
                p_dir = str(plan.get("direction") or "").upper()
                kz = float(rcand.get("kalman_zscore") or 0.0)
                if rcand.get("kalman_overextended") and ((p_dir == "BUY" and kz >= 2.2) or (p_dir == "SELL" and kz <= -2.2)):
                    if abs(kz) >= 2.8:
                        skipped.append({"symbol": sym, "reason": f"Kalman aşırı uzama (Z={kz:+.1f}): geç kovalama engellendi"})
                        return
                if rcand.get("hmm_regime") == "SHOCK_VOLATILITY":
                    hmm_conf = float(rcand.get("hmm_confidence") or 0.0)
                    if hmm_conf >= 0.85:
                        skipped.append({"symbol": sym, "reason": "HMM şok volatilite rejimi: işlem pas geçildi"})
                        return
                if rcand.get("macro_alignment") == "OPPOSING":
                    m_delta = float(rcand.get("macro_delta") or 0.0)
                    if m_delta <= -5.0:
                        skipped.append({"symbol": sym, "reason": f"Güçlü karşıt makro baskı ({rcand.get('macro_note') or m_delta})"})
                        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat quant/makro kapısı hatası (%s): %s", sym, exc)

    # 5b) 1D EMA 12/50 Ana Yön (Daily Bias) + Meta-Labeling Olasılık Skoru
    meta_context: Dict[str, Any] = {}
    try:
        from app.daily_bias_filter import get_daily_bias, daily_bias_alignment

        dbias = get_daily_bias(fx, sym)
        d_align = daily_bias_alignment(dbias.get("bias", "NEUTRAL"), plan.get("direction", ""))
        rc_meta = getattr(fx, "_RADAR_CACHE", None)
        rcand_m = {}
        if isinstance(rc_meta, tuple) and len(rc_meta) >= 2 and isinstance(rc_meta[1], dict):
            rcand_m = next((c for c in (rc_meta[1].get("candidates") or []) if str(c.get("symbol") or "").upper() == str(sym).upper()), {}) or {}
        sp_val = float((getattr(fx, "_LIVE_SPREAD_PIPS", {}) or {}).get(sym) or 0.0)
        sl_v = float(plan.get("sl_pips") or 0.0)
        hurst_reg = str(rcand_m.get("hurst_regime") or "UNKNOWN")
        hmm_reg = str(rcand_m.get("hmm_regime") or "UNKNOWN")
        kz_val = float(rcand_m.get("kalman_zscore") or 0.0)
        macro_align = str(rcand_m.get("macro_alignment") or "NEUTRAL")
        spread_ratio = (sp_val / sl_v) if (sp_val > 0 and sl_v > 0) else 0.0
        meta_context = {
            "daily_alignment": d_align,
            "hurst_regime": hurst_reg,
            "hmm_regime": hmm_reg,
            "kalman_zscore": kz_val,
            "macro_alignment": macro_align,
            "spread_sl_ratio": spread_ratio,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat daily-bias/meta kapısı hatası (%s): %s", sym, exc)

    # 6) Seri-SL Soğuması (aynı sembolde son 2 kapanış zararlıysa 2 saat dinlenme)
    try:
        canon = fx.canonical_symbol if hasattr(fx, "canonical_symbol") else (lambda s: str(s).upper())
        self_key = canon(sym)
        closed_pool = list((getattr(fx, "_MT5_STATE", None) or {}).get("closed_trades") or []) + \
                      list((getattr(fx, "_AUTO_STATE", None) or {}).get("closed_trades") or [])
        sym_closed = [
            tr for tr in closed_pool
            if isinstance(tr, dict) and canon(str(tr.get("symbol") or "")) == self_key
        ]
        if len(sym_closed) >= 2:
            sym_closed.sort(key=lambda tr: float(tr.get("exit_ts") or tr.get("close_time") or 0.0), reverse=True)
            last2 = sym_closed[:2]
            if all(float(tr.get("pnl_usd", tr.get("profit", 0.0)) or 0.0) < 0.0 for tr in last2):
                latest_exit = float(last2[0].get("exit_ts") or last2[0].get("close_time") or 0.0)
                if latest_exit > 0 and (time.time() - latest_exit) < CONSEC_LOSS_COOLDOWN_SEC:
                    rem_min = int((CONSEC_LOSS_COOLDOWN_SEC - (time.time() - latest_exit)) / 60.0)
                    skipped.append({"symbol": sym, "reason": f"Seri-SL soğuması: son 2 işlem zararlı (~{rem_min} dk bekleme)"})
                    return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fırsat seri-SL soğuma kapısı hatası (%s): %s", sym, exc)

    # 6c) FRS tekrar koruması (2026-12-24 Görev 2, ENFORCE): aynı (strateji+sembol+yön+
    # sinyal-barı) tetik parmak izi `frs_repeat_guard_minutes` penceresi içinde tekrar
    # teklif edilirse plan üretilmez (ret nedeni "repeat_guard"). t13 Görev 2: kimlik
    # kapanmış karar barı ts'idir (fiyat-bağımsız) — aynı sinyal fiyat değişince
    # yeniden kabul edilmez; mum değiştiyse yeni sinyal serbest; bar bulunamazsa eski
    # fiyat-kova moduna düşer. t20 P1 Görev 1: parmak izindeki skor bandı bileşeni
    # kaldırıldı — aynı bar içinde skor 3.9→4.0 geçişi artık AYNI kimlik üretir
    # (mükerrer emir hatası kapandı); `score` alanı uyum için geçilir, kullanılmaz.
    # Bu nokta `_shadow_repeat_journal` (gölge, ENGELLEMEZ)
    # çağrısının hemen üstüdür — blok durumunda gölge kaydı/açılış akışı hiç çalışmaz.
    try:
        _rg_pip_size = float(spec.get("pip_size") or 0.0)
        _rg_price = float(plan.get("entry_price") or 0.0) or None
        try:
            _raw_bt = plan.get("bar_ts")
            _rg_bar_ts = int(_raw_bt) if _raw_bt not in (None, "", False) else None
            if _rg_bar_ts is not None and _rg_bar_ts <= 0:
                _rg_bar_ts = None
        except (TypeError, ValueError):
            _rg_bar_ts = None
        _rg_blocked, _rg_reason, _rg_fp = fx._frs_repeat_guard_block(
            sym, plan["direction"], price=_rg_price, pip_size=_rg_pip_size,
            bar_ts=_rg_bar_ts, score=float(plan.get("score") or 0.0),
            ekstra={"kanal": "FRS", "sl_pips": plan.get("sl_pips"), "plan_note": str(plan.get("note") or "")[:120]},
        )
        if _rg_blocked:
            skipped.append({"symbol": sym, "reason": _rg_reason or "repeat_guard"})
            logger.info("FRS tekrar koruması: %s %s sinyali pencere içinde tekrar — plan reddedildi (repeat_guard)",
                        sym, plan["direction"])
            return
    except Exception as exc:  # noqa: BLE001 — koruma hatası fail-open: yanlış blok yerine izin
        logger.warning("FRS tekrar koruması hatası (%s): %s", sym, exc)

    # 6d) FRS kalite filtreleri (2026-12-24 Görev 6, ENFORCE — yalnız ayarla):
    # ADX eşiği / HIGH_VOL rejim bloğu / 1h trend hizası, kapanmış 15m-1h mumlardan.
    # Üç ayar da default KAPALI (Görev 6 simülasyonu tek-kötü-gün ağırlıklı pencere —
    # 7 günlük ön-kayıt sonucuna bırakıldı) → default'da sıfır maliyet, davranış yok.
    # Gösterge hesaplanamazsa fail-open: eksik kanıt işlemi kesmez.
    # Ret nedeni `frs_filter_<ad>` (rapor: reports/fx_roadmap/solutions/t6_frs_filters.md).
    try:
        _frs_min_adx = float(getattr(fx._AUTO_SETTINGS, "frs_filter_adx_min", 0.0) or 0.0)
        _frs_hv = bool(getattr(fx._AUTO_SETTINGS, "frs_filter_highvol_block", False))
        _frs_htf = bool(getattr(fx._AUTO_SETTINGS, "frs_filter_htf_align", False))
        if _frs_min_adx > 0.0 or _frs_hv or _frs_htf:
            from app import forex_research as _fr_res

            def _closed(bars, bucket):
                """Yalnız kapanmış barlar (bar başlangıcı + kova ≤ şimdi); biçim bozuksa geçer."""
                out = []
                for b in bars or []:
                    try:
                        t = int(b.get("time", 0) or 0)
                    except AttributeError:  # tuple/list bar → tarihsel, kapalı varsay
                        out.append(b)
                        continue
                    if t + bucket <= time.time():
                        out.append(b)
                return out

            _bars15 = _closed(_fr_res.get_candles(sym, "15m")[0], 900)
            _bars1h = None
            if _frs_htf:
                _bars1h = _closed(_fr_res.get_candles(sym, "1h")[0], 3600)
            _frs_blocked, _frs_reason = fx.frs_filter_evaluate(sym, plan["direction"], _bars15, _bars1h)
            if _frs_blocked:
                skipped.append({"symbol": sym, "reason": _frs_reason})
                logger.info("FRS kalite filtresi: %s %s planı reddedildi (%s) — 15m bar %d",
                            sym, plan["direction"], _frs_reason, len(_bars15))
                return
    except Exception as exc:  # noqa: BLE001 — filtre hatası fail-open: yanlış blok yerine izin
        logger.warning("FRS kalite filtreleri hatası (%s): %s", sym, exc)

    # 6b) P0-B/C gölge wiring (2026-12-24): plan üretiminden sonra ortak risk
    # bütçesi simülasyonu, tekrar kontrolü ve karar günlüğü. Bayraklar
    # (risk_budget_shadow / decision_journal_enabled) kapalıyken sıfır maliyet;
    # hiçbiri kararı ENGELLEMEZ (yalnız decision_journal kaydı).
    try:
        _ot_pip_size = float(spec.get("pip_size") or 0.0)
        _ot_price = float(plan.get("entry_price") or 0.0) or None
        _ot_bar_ts = int(plan.get("bar_ts") or 0) or None
        _ot_fp = fx._decision_fingerprint(fx.FIRSAT_COMMENT_TAG, sym, plan["direction"], _ot_price, _ot_pip_size,
                                          bar_ts=_ot_bar_ts, score=float(plan.get("score") or 0.0))
        _ot_is_repeat = fx._shadow_repeat_journal(
            symbol=sym, direction=plan["direction"], strategy_tag=fx.FIRSAT_COMMENT_TAG,
            price=_ot_price, pip_size=_ot_pip_size,
            bar_ts=_ot_bar_ts, score=float(plan.get("score") or 0.0),
            ekstra={"kanal": "FRS", "sl_pips": plan.get("sl_pips")},
        )
        _ot_lots = 0.0
        try:
            _ot_lots = float(fx.scan_lot_estimate(sym, float(plan.get("sl_pips") or 0.0)) or 0.0)
        except Exception:  # noqa: BLE001 — lot tahmini yoksa min-lot üzerinden simüle edilir
            _ot_lots = 0.0
        fx._shadow_risk_evaluate(
            symbol=sym, direction=plan["direction"], channel="FRS",
            strategy=str(getattr(fx, "FIRSAT_LABEL", "FRS")), sinyal_id=_ot_fp,
            sl_pips=float(plan.get("sl_pips") or 0.0),
            pip_val=float(spec.get("pip_val") or 0.0),
            lots=_ot_lots, entry_price=_ot_price,
            ekstra={"kanal": "FRS", "shadow_repeat": bool(_ot_is_repeat),
                    "plan_tp_pips": plan.get("tp_pips"), "plan_score": plan.get("score")},
        )
        _ot_extra = {"kanal": "FRS", "shadow_repeat": bool(_ot_is_repeat),
                     "plan_note": str(plan.get("note") or "")[:200]}
        # 2026-12-24 B-6 onaylı salt-kayıt eki: karar barı KAPANMIŞ mum olduğundan
        # (bar_ts + tf <= şimdi) kapanış zamanı ms olarak ekstra'ya yazılır.
        try:
            if _ot_bar_ts:
                _now_s = time.time()
                for _tf_name, _dur in _SIGNAL_BAR_TF_SEC:
                    if _ot_bar_ts + int(_dur) <= _now_s:
                        _ot_extra["m5_last_closed_bar_ts_utc_ms"] = int(
                            (_ot_bar_ts + int(_dur)) * 1000)
                        _ot_extra["m5_signal_bar_tf"] = str(_tf_name)
                        break
        except Exception:  # noqa: BLE001 — kanıt eksikliği kaydı engellemez
            pass
        fx._journal_decision(
            sinyal_id=_ot_fp, sembol=sym, yon=plan["direction"],
            strateji=str(getattr(fx, "FIRSAT_LABEL", "FRS")), fiyat=_ot_price,
            sl=float(plan.get("sl_pips") or 0.0), ret_nedeni=None, dolum="pending",
            ekstra=_ot_extra,
        )
    except Exception as exc:  # noqa: BLE001 — gölge wiring ticareti kesmesin
        logger.debug("FRS gölge wiring hatası (%s): %s", sym, exc)

    open_kwargs: Dict[str, Any] = {}
    try:
        import inspect
        sig = inspect.signature(fx.open_scan_position)
        if "meta_context" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            open_kwargs["meta_context"] = meta_context
    except Exception:  # noqa: BLE001
        pass
    res = await fx.open_scan_position(sym, plan["direction"], plan["sl_pips"], plan["tp_pips"], plan["atr_pips"],
                                float(plan.get("score") or 0), plan["note"], **open_kwargs)
    if not res.get("ok"):
        skipped.append({"symbol": sym, "reason": res.get("reason", "emir yazılamadı")})
        return
    opened.append({"symbol": sym, "direction": plan["direction"], "lots": res["lots"], "risk_usd": res["risk_usd"],
                   "sl_pips": plan["sl_pips"], "tp_pips": plan["tp_pips"], "cmd_id": res["cmd_id"], "note": plan["note"]})
    logger.info("Fırsat işlemi demo hesaba iletildi: %s %s %s lot (%s)", sym, plan["direction"], res["lots"], res["cmd_id"])


def describe_opening(result: Dict[str, List[Dict[str, Any]]], names: Dict[str, str]) -> str:
    lines: List[str] = []
    for o in result["opened"]:
        nm = names.get(o["symbol"], o["symbol"])
        lines.append(f"• {nm} {o['direction']}: demo hesapta işlem açıldı — {o['lots']} lot, stop {o['sl_pips']:.0f} pip, "
                     f"hedef {o['tp_pips']:.0f} pip, risk ${o['risk_usd']:.2f}. {o['note']}")
    for s_ in result["skipped"]:
        nm = names.get(s_["symbol"], s_["symbol"])
        lines.append(f"• {nm}: açılmadı — {s_['reason']}")
    if not result["opened"]:
        lines.insert(0, "Şu an tüm kapılardan geçen yönlü fırsat yok; işlem açılmadı.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- periyodik otonom fırsat taraması

_AUTO_SCAN_LOCK = asyncio.Lock()
_AUTO_SCAN_STATE: Dict[str, Any] = {
    "last_run_ts": None,
    "next_run_ts": None,
    "running": False,
    "status": "idle",
    "last_trigger": "",
    "scanned_count": 0,
    "top": [],
    "opened": [],
    "skipped": [],
    "h1_h4_scanners": [],
    "error": None,
    "duration_sec": None,
}


def get_auto_scan_state() -> Dict[str, Any]:
    """Periyodik fırsat taraması durumunun güvenli kopyasını ayarlarla zenginleştirerek döner."""
    enabled = True
    interval_min = 10
    try:
        from app.routers import forex as fx
        enabled = bool(getattr(fx._AUTO_SETTINGS, "auto_opportunity_scan_enabled", True))
        interval_min = int(getattr(fx._AUTO_SETTINGS, "auto_opportunity_scan_interval_min", 10))
    except Exception:  # noqa: BLE001
        pass
    st = dict(_AUTO_SCAN_STATE)
    st["top"] = list(_AUTO_SCAN_STATE.get("top") or [])
    st["opened"] = list(_AUTO_SCAN_STATE.get("opened") or [])
    st["skipped"] = list(_AUTO_SCAN_STATE.get("skipped") or [])
    st["h1_h4_scanners"] = list(_AUTO_SCAN_STATE.get("h1_h4_scanners") or [])
    st["enabled"] = enabled
    st["interval_min"] = interval_min
    return st


def _sentiment_rank_bonus(symbol: str, direction: str) -> float:
    """Bileşik sentiment skoruyla (-100..+100) yumuşak sıralama bonusu (veto etmez)."""
    try:
        from app import sentiment_index as _si
        s = _si.summarize(symbol)
        if not isinstance(s, dict) or not s.get("coverage"):
            return 0.0
        sc = float(s.get("score") or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0
    d = str(direction or "").upper()
    if (d == "BUY" and sc >= 25.0) or (d == "SELL" and sc <= -25.0):
        return 0.15
    if (d == "BUY" and sc <= -50.0) or (d == "SELL" and sc >= 50.0):
        return -0.10
    return 0.0


async def run_periodic_opportunity_scan(trigger: str = "auto") -> Dict[str, Any]:
    """Evreni tarar, en net adayları derin analiz + ekonomik takvimle sınar ve geçenleri DEMO hesaba açar."""
    async with _AUTO_SCAN_LOCK:
        started = time.perf_counter()
        _AUTO_SCAN_STATE["running"] = True
        _AUTO_SCAN_STATE["status"] = "running"
        _AUTO_SCAN_STATE["last_trigger"] = str(trigger or "auto")
        _AUTO_SCAN_STATE["error"] = None
        try:
            from app import forex_news, forex_research
            from app.routers import forex as fx, forex_chat

            # FRS kanalı ölçümü negatif (−0.183R); kanal pozitife dönene kadar evren
            # sabit listede. 2026-12-24 kullanıcı onayı. (US2000/UK100/JP225 vb.
            # endeks/ekstra semboller FRS taramasına giremez; BTC/XAU/NQ/Dow korunur.)
            syms = [s for s in forex_research.scan_universe() if s in OPPORTUNITY_UNIVERSE]
            blocked_syms = {
                str(s).upper() for s in (getattr(fx._AUTO_SETTINGS, "blocked_symbols", None) or [])
            }
            if blocked_syms:
                syms = [s for s in syms if str(s).upper() not in blocked_syms]
            scan = await forex_research.run_blocking(forex_research.scan_opportunities, syms, 8)
            if not scan or not scan.get("all"):
                _AUTO_SCAN_STATE["status"] = "error"
                _AUTO_SCAN_STATE["error"] = "Tarama verisi alınamadı"
                _AUTO_SCAN_STATE["last_run_ts"] = time.time()
                _AUTO_SCAN_STATE["duration_sec"] = round(time.perf_counter() - started, 2)
                _AUTO_SCAN_STATE["running"] = False
                return get_auto_scan_state()

            eligible = [r for r in (scan.get("all") or []) if float(r.get("agreement") or 0) >= MIN_AGREEMENT]
            eligible.sort(
                key=lambda r: (
                    float(r.get("agreement") or 0.0) + _sentiment_rank_bonus(str(r.get("symbol") or ""), str(r.get("direction") or "")),
                    abs(float(r.get("average") or 0.0)),
                ),
                reverse=True,
            )
            ranked = [r["symbol"] for r in eligible]
            picked = (ranked or [r["symbol"] for r in (scan.get("top") or [])])[:deep_top_now()]

            async def _analyze_one(sym: str):
                async def _work():
                    await forex_research.run_blocking(forex_research.mt5_request, sym)
                    await forex_research.run_blocking(forex_research.mt5_wait, sym)
                    return await forex_research.run_blocking(forex_research.analyze_symbol, sym)
                try:
                    return sym, await asyncio.wait_for(_work(), timeout=16.0)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Periyodik fırsat taraması analiz hatası (%s): %s", sym, exc)
                    return sym, None

            pairs = await asyncio.gather(*(_analyze_one(s) for s in picked))
            analyses: Dict[str, Dict[str, Any]] = {sym: a for sym, a in pairs if isinstance(a, dict)}

            cal = None
            try:
                cur: set = set()
                for sym in picked:
                    cur |= forex_research.currencies_for(sym)
                items = await forex_news.get_forex_news(force_refresh=False)
                cal = forex_chat.compact_calendar(items, time.time(), cur, picked)
                await forex_chat.attach_surprise_z(cal)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Periyodik fırsat taraması takvim hatası: %s", exc)

            outcome = await open_from_scan(analyses, scan, cal)
            compact_top = [
                {
                    "symbol": r.get("symbol"),
                    "direction": r.get("direction"),
                    "summary": r.get("summary"),
                    "agreement": r.get("agreement"),
                    "average": r.get("average"),
                }
                for r in (scan.get("top") or [])
            ]
            _AUTO_SCAN_STATE["scanned_count"] = int(scan.get("scanned") or len(scan.get("all") or []))
            _AUTO_SCAN_STATE["top"] = compact_top
            _AUTO_SCAN_STATE["opened"] = list(outcome.get("opened") or [])
            _AUTO_SCAN_STATE["skipped"] = list(outcome.get("skipped") or [])
            _AUTO_SCAN_STATE["last_run_ts"] = time.time()
            _AUTO_SCAN_STATE["duration_sec"] = round(time.perf_counter() - started, 2)
            _AUTO_SCAN_STATE["status"] = "ok"
            _AUTO_SCAN_STATE["error"] = None
            logger.info(
                "[PeriodicOpportunityScan] %s tamamlandı: %d tarandı, %d açıldı, %d elendi (%.2fs)",
                trigger, _AUTO_SCAN_STATE["scanned_count"],
                len(_AUTO_SCAN_STATE["opened"]), len(_AUTO_SCAN_STATE["skipped"]),
                _AUTO_SCAN_STATE["duration_sec"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[PeriodicOpportunityScan] tarama hatası: %s", exc)
            _AUTO_SCAN_STATE["status"] = "error"
            _AUTO_SCAN_STATE["error"] = str(exc) or type(exc).__name__
            _AUTO_SCAN_STATE["last_run_ts"] = time.time()
            _AUTO_SCAN_STATE["duration_sec"] = round(time.perf_counter() - started, 2)
        finally:
            _AUTO_SCAN_STATE["running"] = False
        return get_auto_scan_state()


async def periodic_opportunity_scan_loop() -> None:
    """Başlangıçta 45 sn bekler, ardından ayarlı aralıkla otonom fırsat taramasını yürütür."""
    await asyncio.sleep(45)
    while True:
        try:
            from app.routers import forex as fx
            enabled = bool(getattr(fx._AUTO_SETTINGS, "auto_opportunity_scan_enabled", True))
            interval_min = max(5, min(120, int(getattr(fx._AUTO_SETTINGS, "auto_opportunity_scan_interval_min", 10))))
            interval_sec = interval_min * 60.0
            if not enabled:
                _AUTO_SCAN_STATE["next_run_ts"] = None
                await asyncio.sleep(15)
                continue
            now = time.time()
            last_run = _AUTO_SCAN_STATE.get("last_run_ts")
            due_ts = now if last_run is None else (float(last_run) + interval_sec)
            _AUTO_SCAN_STATE["next_run_ts"] = due_ts
            if now >= due_ts:
                await run_periodic_opportunity_scan(trigger="auto")
                try:
                    from app import bb_squeeze_h1, donchian_h1, h4_trend_scanners, macd_cross_h4
                    h_rows = []
                    h_rows.extend(await donchian_h1.run_donchian_h1_scan() or [])
                    h_rows.extend(await bb_squeeze_h1.run_bb_squeeze_h1_scan() or [])
                    h_rows.extend(await macd_cross_h4.run_macd_cross_h4_scan() or [])
                    h_rows.extend(await h4_trend_scanners.run_h4_trend_scans() or [])
                    scan_ts = round(time.time(), 2)
                    _AUTO_SCAN_STATE["h1_h4_scanners"] = [
                        {
                            "ts": scan_ts,
                            "symbol": r.get("symbol"),
                            "strategy": r.get("strategy"),
                            "strategy_label": r.get("strategy_label"),
                            "signal": r.get("signal", "HOLD"),
                            "price": r.get("price"),
                            "sl_pips": r.get("sl_pips"),
                            "tp_pips": r.get("tp_pips"),
                            "reason": r.get("reason", ""),
                        }
                        for r in h_rows
                        if isinstance(r, dict)
                    ]
                except Exception as _dh_exc:  # noqa: BLE001
                    logger.warning("[H1_H4_SCANNERS] periyodik tarama hatası: %s", _dh_exc)
                _AUTO_SCAN_STATE["next_run_ts"] = time.time() + interval_sec
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[PeriodicOpportunityScan] döngü hatası: %s", exc)
            await asyncio.sleep(30)
