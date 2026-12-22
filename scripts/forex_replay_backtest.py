#!/usr/bin/env python3
"""Forex Otonom Scalper — 7 Günlük Walk-Forward Replay (Eski vs Yeni A/B).

Aynı Yahoo Finance 5M mum serisi üzerinde iki varyantı bar-bar simüle eder:

  OLD  — CMO/CCI'siz skor, sabit spec TP/SL, DXY/korelasyon/saat filtresi yok
  NEW  — CMO+CCI+üçlü teyit, ATR çıkış motoru + kısmi kâr, DXY rejim vetosu,
         FX korelasyon kalkanı, zayıf saat kalkanı

Ek olarak NEW varyantında yeni kapılardan (DXY / SAAT / KORELASYON) bloklanan
her aday giriş için "gölge defter" tutulur: filtre ne reddettiğini ölçer
(kapı bazında varsayımsal PnL — negatifse filtre doğru karar vermiş demektir).

Kullanım:
    python scripts/forex_replay_backtest.py --days 7
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import math
import os
import sys
import time
import urllib.request
import numpy as np
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.app.routers import forex  # noqa: E402
from backend.app.forex_correlation import FXCorrelationMonitor  # noqa: E402
from backend.app import forex_news, forex_news_bias  # noqa: E402

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
INDICATOR_WINDOW = 260      # bar — canlı motor ~576 bar (2d) kullanır; hız için kırpıldı
CORR_REFRESH_EVERY = 36     # bar (≈ 3 saat)
MAX_OPEN_POSITIONS = 6
MAX_PER_SYMBOL_DIR = 3
PYRAMID_MIN_PROFIT_USD = 0.20
RISK_PCT = 1.0
BALANCE = 10000.0
TRADES_PER_BAR_CAP = 3
SHADOW_MAX_CONCURRENT = 60
BASE_BE_PIPS = 14.0         # canlı ayar varsayılanları (Motorla aynı)
TUN_BE_PIPS_OVERRIDE = 0.0     # >0: spec BE tetik mesafesini (pip) ez - zaman-dilimi merdiveni testi
TUN_BE_USD_FX = 1.0            # FX BE dolar-kurali esigi (1.0 = canli). 0 = dolar-kurali BE KAPALI
TUN_MAX_SPREAD_FX = 3.0        # FX giris kapisi: spread bu pip degerini asarsa giris yok (3.0 = canli)
TUN_SLIP_PIPS = 0.0            # --slip-pips: bacak basina aleyhe kayma (pip) — maliyet stresi (0 = kapali)
TUN_TRAIL_PIPS_OVERRIDE = 0.0  # >0: spec trailing mesafesini (pip) ez - zaman-dilimi merdiveni testi
BASE_TRAIL_PIPS = 20.0
TUN_COST_AWARE_EXITS = False
TUN_COST_BE_R = 1.0  # Broker maliyetine duyarlı BE tetik R-oranı (1.0 = 1R kârda kilitle)
TUN_NEWS_BIAS = False
TUN_NEWS_CALENDAR_PATH = ""
TUN_NEWS_WINDOW_SEC = 1800.0
TUN_NEWS_BLOCK_OPPOSING = True
TUN_NEWS_BYPASS_FILTERS = False
TUN_NEWS_SCORE_BUMP = 10.0
BLOCKED_HOURS: List[int] = []
CATEGORY_SPREAD_PIPS = {"major": 1.2, "commodity": 2.5, "crypto": 12.0, "index": 3.0, "cross": 2.0}
# Gerçek spread profili (--spread-profile ile yüklenir): {SYMBOL: avg_pips}; boşsa kategori spread'i kullanılır
SPREAD_PROFILE: Dict[str, float] = {}
#: Saat-duyarlı spread (2026-11-12): {SYMBOL: {UTC saat: pips}}. Varsa saat bazlı
#: değer düz ortalama tabloyu EZER — rollover (21-23 UTC) maliyeti tek sayıya sığmıyor.
SPREAD_PROFILE_HOURLY: Dict[str, Dict[int, float]] = {}
#: Profil saatlerinin hangi saat diliminde olduğu (bar damgası sunucu saatiyse kaydırma).
SPREAD_PROFILE_TZ_HOURS = 0
#: Bar damgası düzeltmesi (saat). MT5 barları BROKER saatinde (ICMarkets UTC+2);
#: replay bunları UTC sanıyordu → saat kapıları 2 saat kayık (2026-11-12 bulgusu).
#: 0 = eski davranış (karşılaştırma için); 2 = gerçek UTC.
# Replay-local sembol tanımları: canlı FOREX_SYMBOLS'ta olmayan test adayları (JPY kross'ları)
REPLAY_SYMBOL_DEFS = {
    "GBPJPY": {"pip_size": 0.01, "digits": 3, "category": "cross"},
    "EURJPY": {"pip_size": 0.01, "digits": 3, "category": "cross"},
    "AUDJPY": {"pip_size": 0.01, "digits": 3, "category": "cross"},
    # 2026-10-07 kapsam-genişletme testi: likit krosçar (kullanıcı: "daha fazla forex çifti")
    "CADJPY": {"pip_size": 0.01, "digits": 3, "category": "cross"},
    "CHFJPY": {"pip_size": 0.01, "digits": 3, "category": "cross"},
    "NZDJPY": {"pip_size": 0.01, "digits": 3, "category": "cross"},
    "EURGBP": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "EURCHF": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "EURAUD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "EURCAD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "EURNZD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "GBPCHF": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "GBPAUD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "GBPCAD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "GBPNZD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "AUDNZD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "AUDCAD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "AUDCHF": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "NZDCAD": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "NZDCHF": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
    "CADCHF": {"pip_size": 0.0001, "digits": 5, "category": "cross"},
}

# Krosçarların Yahoo sembolleri (fetch_all ek olarak çeker; canlı YAHOO_SYMBOL_MAP'e dokunmaz)
REPLAY_EXTRA_YF = {sym: f"{sym}=X" for sym in REPLAY_SYMBOL_DEFS}

# Replay evreni (2026-11-10): `SYMBOLS`/`ALL_SYMBOL_CODES` adları modülden kalkmıştı ve
# **sembol verilmeyen her koşu NameError ile ölüyordu** (`--help` dışında test edilmemiş yol).
# Evren tek yerden türetilir; canlı evren `routers/forex.FOREX_SYMBOLS` ile aynı kaynaktır.
DEFAULT_SYMBOLS = set(forex.YAHOO_SYMBOL_MAP) | set(REPLAY_EXTRA_YF)
ALL_SYMBOL_CODES = {s["symbol"] for s in forex.FOREX_SYMBOLS}

# Kept for standalone replay wrappers that previously installed a static override.
REPLAY_PIP_VAL_OVERRIDE: Dict[str, float] = {}
# Gölge defter tutulan kapılar (yeni özellikler)
SHADOW_GATES = ("DXY", "SAAT", "KORELASYON", "ADX", "SUPERTREND", "EV",
                "SEANS", "VOLATİLİTE", "UZAMA", "REJIM", "VWAP", "ISEANS", "ACILIS",
                "HTF", "IRAD", "YAS", "SERI", "H1TREND", "RELATR", "NEWS_OPPOSE", "QUALITY", "DSS", "CHOP")


def loss_streak_on_close(streak: int, reason: str, pnl_usd: float, limit: int) -> Tuple[int, bool]:
    """Seri-SL sigortası sayacı (saf fonksiyon — replay ve canlı motor aynı kuralı kullanır).

    Kurallar:
      - Net kazançla kapanış seriyi sıfırlar (BE/trailing kazançları da seriyi bozar).
      - Tam-SL kaybı (`SL_HIT`/`SL` + pnl < 0) seriyi 1 artırır; BE/trailing çıkışları
        pnl < 0 üretemez (SL hep giriş+$1 üstünde kilitlenir) — sayılmaz.
      - Sayı `limit`e ulaşınca (0, True) döner: soğuma tetiklenir, sayaç sıfırdan başlar.
      - limit <= 0 → kapalı; pnl==0 veya diğer nedenler sayacı değiştirmez.
    """
    if pnl_usd > 0:
        return 0, False
    if limit <= 0 or pnl_usd >= 0 or reason not in ("SL_HIT", "SL"):
        return streak, False
    streak += 1
    if streak >= limit:
        return 0, True
    return streak, False

# EV kalkanı (canlı motorla aynı; WR 45 = 2026-10-06 30g replay kararı)
EV_WINDOW_SEC = 24 * 3600
EV_MIN_TRADES = 10
EV_MAX_WIN_RATE = 45.0
EV_LOSS_RISK_MULT = 3.0
EV_GUARD = True

# Ayarlanabilir tuning parametreleri (CLI ile override edilir)
TUN_MIN_SCORE = 70.0
TUN_SL_ATR_MULT = 1.5
TUN_TP_ATR_MULT = 1.4
TUN_RR_FLOOR = 1.5
TUN_HEADROOM_FOREX = 3.5
TUN_ADX_MIN = 20.0           # 20.0 = Testere/Choppy kalkanı (ADX < 20'de dinlen)
TUN_CHOP_MAX = 0.0          # 2026-10-17: Choppiness Index kalkanı (>0: CHOP >= bu değerde yatay/testerede giriş yok, örn. 61.8)
TUN_ADX_MIN_SYMS = ""       # Boş = ADX kalkanı TÜM sembollere; "BTCUSD,US30" gibi liste = yalnız bu sembollere (2026-10-10 sinyal kalitesi süpürmesi)
TUN_ADX_HALFLOT = 0.0       # >0: ADX eşiği altındaki adaylar engellenmez, lot bu çarpanla alınır (örn. 0.5 = yarım lot; A/B/C sinyal sınıflandırması)
TUN_CLOSE_CONFIRM = False   # True: aday hemen açılmaz; SONRAKİ taze bar sinyal yönünde kapanırsa teyit barının kapanışından girilir (2026-10-10 kapanış-teyidi testi)
TUN_SCORE_HALF_BELOW = 0.0  # >0: radar skoru bu eşiğin altındaki adaylar engellenmez, lot küçültülür (skor-bazlı A/B/C lite)
TUN_SCORE_HALF_MULT = 0.5   # skor-bazlı yarım lot çarpanı
TUN_ST_FILTER = False       # SuperTrend yön teyidi kapalı/kapalı
# Canlı `forex.py` ST kapısından MUAF tutulan kaynaklar (`_is_eap`/`_is_s3`/`_is_sqzkc`,
# forex.py:6212-6215). Bu kollar KENDİ yön motorunu taşır ya da kanıtları ST filtresi
# KAPALI alınmıştır; canlı varsayılanı `supertrend_filter_enabled=True` olduğu için
# muafiyet olmadan replay canlıyı modellemez. `--st-exempt-arms` ile açılır.
TUN_ST_EXEMPT_ARMS = False
# BTC net-negatif pencere freni (2026-10-10 denetim P0-3): canlı motor `btc_net_negative_*`
# ayarlarının replay karşılığı. Sembolün son N saatteki net'i eşiğin altındaysa ve yeterli
# işlem varsa yeni giriş yok. Ardışık-SL'e bağlı DEĞİL → SL,TP,SL,SL,TP salınımını yakalar.
TUN_BTC_NETNEG_HOURS = 0.0  # 0 = kapalı (canlı varsayılan 6.0)
TUN_BTC_NETNEG_MIN = 6      # pencerede gereken minimum işlem (canlı varsayılan 6)
TUN_BTC_NETNEG_USD = 0.0    # pencere net'i bunun altındaysa BTC dinlenir (0.0 = herhangi bir net zarar)
# 2026-10-06 köprü hizalama simülasyonu: --spec-atr ile spec BE/Trail'i işlem-bazlı giriş ATR'siyle
# hesaplanır (= motorun cmd ile köprüye gönderdiği ATR'li değerler; canlıda artık cmd ile taşınıyor).
# Kapalıyken replay ATR'siz spec kullanır (= köprünün ESKİ davranışı) → A/B bu ayrışmayı ölçer.
TUN_SPEC_ATR = False
# --no-be: BE kilidi tamamen kapalı (2026-10-08 BE-istismarı testi). BE kilidi küçük kârı
# kilitleyip chop'ta BE vuruşu üretiyordu (H48 S3: 63 işlemin 34'ü BE çıkışı). BE'siz modda
# pozisyon gerçek SL/TP'ye (veya mod çıkışına) koşar; trailing BE kilidine bağlı olmadan çalışır.
TUN_NO_BE = False
# BE TETİK FORMÜLÜ (2026-10-12 teşhis): canlı `calculate_breakeven_target` tüm tabanları
# BİRLİKTE ister — max($1+hurdle, 0.4×SL, 0.5×ATR, eff_be). Replay varsayılanı ise
# birleşim kullanır: $1+hurdle VEYA eff_be. Canlı semantiği iki bağımsız pencerede
# WR'yi %76→%64'e, neti +519→+149'a düşürüyor (BE geç kilitlenince kazanacak işlem
# tam-SL'e dönüyor). Bu düğme merdiveni ölçer: union | max | max_r | max_atr | dollar.
TUN_BE_TRIGGER = "union"
TUN_BE_ATR_MULT = 0.5

# 2026-10-06 varyant mekanikleri (30 günlük replay A/B ile test ediliyor)
FX_MAJORS = {"EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD"}
TUN_FX_MIN_SCORE = 0.0      # 0 = majörler için ayrı eşik yok (min_score geçerli)
TUN_GOLD_DXY_SOFT = False   # (Tarihi) XAUUSD DXY yumuşatma — canlı artık tam muaf
TUN_GOLD_DXY_BUMP = 5.0

# 2026-10-06 NAS100/US30 özel mekanizmalar (web araştırması: seans likiditesi + Zarattini-Aziz açılış sürüşü)
INDEX_GATED = {"NAS100", "US30", "USTEC", "DJ30", "US100"}
TUN_INDEX_HOURS = None        # (başlangıç_dk, bitiş_dk) UTC dakika aralığı — endeks girişleri yalnız bu pencerede (None = kapalı)
TUN_INDEX_OPEN_DRIVE = False  # ABD açılışının ilk 5m mumu yönü 13:35-15:00 arası yön teyidi olarak zorunlu (Zarattini-Aziz 2023)

TUN_ABSTAIN_GATE = 0        # 1: "kanıt aralığı break-even'ı kesmiyorsa girme" (P2)
TUN_ABSTAIN_MIN_TRADES = 30 # bu kadar kapanmış işlemden sonra kapı devreye girer
TUN_BREAK_GATE_BARS = 0    # >0: yapı kırılmasından sonra bu kadar bar yeni giriş YOK (P1)
TUN_CHANDLIER = 0.0         # >0: trailing = MFE − chandelier×ATR(giriş) (0 = sabit pip trail)
TUN_CHAND_INDEP = False     # 2026-10-14 Kol C: chandelier kapısını BE kilidinden BAĞIMSIZLAŞTIR
                            # (MFE > mult×giriş ATR'si olur olmaz kur). Kapalıyken davranış birebir eski hâli.
TUN_BE_ATR_GOLD = 0.0       # 2026-10-14: XAUUSD'ye özel BE tetik tabanı (× giriş ATR'si; 0 = kapalı)
TUN_BE_ATR_CRYPTO = 0.0     # 2026-10-14: BTCUSD/ETHUSD'ye özel BE tetik tabanı (× giriş ATR'si; 0 = kapalı)
TUN_MAJOR_HOURS = None      # (başlangıç, biti) UTC saat aralığı — majörler yalnız bu pencerede (None = kapalı)
TUN_MAJOR_MIN_ATR = 0.0     # majörler minimum ATR(pips) — ölü piyasa filtresi (0 = kapalı)
TUN_MAJOR_MAX_EXT = 0.0     # majörlerde fiyatın EMA21'den maks. ATR-katı uzaması — kovalamama (0 = kapalı)
TUN_NO_QUALITY = False      # Varlik sinifi kalite kalkanini (QUALITY) atla
TUN_NO_SESSION = False      # Seans kisitlarini (SEANS/ISEANS) atla
GATED_EXTRAS: set = set()   # --gate-extras: majör kapılarına (seans+minATR) tabi tutulacak ek adaylar

# 2026-10-06 altın/BTC geliştirme testleri
TUN_GOLD_SESSION = False    # altın için de seans penceresi (majör kapısıyla aynı 7-20 UTC)
TUN_BTC_EMA200 = False      # BTC girişlerine EMA200(1h) yapısal rejim kapısı (BUY>EMA, SELL<EMA)
TUN_BTC_VWAP = False        # BTC girişlerine günlük VWAP kapısı (BUY>VWAP, SELL<VWAP; hacim gerektirir)
TUN_CRYPTO_SL_MULT = 0.0    # kripto kategorisi özel SL ATR çarpanı (0 = global sl_mult)
TUN_BTC_MIN_SCORE = 0.0     # BTC özel skor eşiği (0 = global min_score)

# 2026-10-06 "kazananı koştur" testi (kullanıcı sorusu: trailing devreye girince sabit TP kalksa?)
TUN_TP_MODE = "tp"          # "tp" | "no_tp_on_trail" (trailing aktiflenince TP çekilir) | "no_tp" (TP hiç yok)

# 2026-10-09 ADX-rejimli dinamik trailing (kullanıcı hipotez 2: takip mesafesi TREND GÜCÜNE göre).
# Rejim tespiti bar-bazlı ADX(14) ile yapılır (look-ahead yok: i. bar yalnız i ve öncesinden).
# ADX > eşik → güçlü trend → trailing GENİŞ (trend koşusunu taşı); ADX ≤ eşik → chop → NORMAL/sıkı.
# ADX hiçbir zaman çıkış kapısı DEĞİL; yalnız trailing mesafesinin çarpanı (kullanıcı bunu istedi).
TUN_ADX_TRAIL = False       # True: trailing mesafesi ADX rejimine göre ölçeklenir
TUN_ADX_TREND_LEVEL = 25.0  # ADX eşiği (üstü = trend rejimi)
TUN_ADX_TREND_MULT = 2.0    # trend rejiminde trail mesafesi çarpanı (geniş = koştur)
TUN_ADX_CHOP_MULT = 1.0     # chop rejiminde çarpan (1.0 = spec varsayılanı)
TUN_ADX_PERIOD = 14         # ADX periyodu (motorla aynı)

# 2026-10-09 TP-RATCHET (kullanıcı alternatifi): TP hiç silinmez; trailing yükseldikçe TP de
# yukarı ratchet'lenir → hedef asla korunan seviyenin altında kalmaz. Fiyat hedefe GERİ dönerse
# kapanır (yukarı koşarken değil), böylece trend koşusu kesilmez ama kâr da geri verilmez.
TUN_TP_RATCHET = False      # True: TP, trailing tepesini takip ederek yukarı kayar
TUN_TP_RATCHET_GAP_ATR = 0.0  # ratchet hedefi trail seviyesinin bu ATR-katı ÜSTÜNDE tutulur

# 2026-10-06 altın volatilite-adaptif BE/trailing (kullanıcı isteği: BE/SL/TP/trail her işlemde
# o işlemin giriş ATR'ine göre ölçeklensin). SL/TP zaten ATR çıkış motorunda; burada BE tetiği
# (min_be_pips tabanı) ve trailing mesafesi giriş ATR'ine bağlanır (XAUUSD'ye özel).
TUN_GOLD_VOL_EXITS = False
TUN_VOL_BE_MULT = 0.8       # BE tetik tabanı: be_mult × giriş-ATR (pip) — $1 dolar kuralı yine alt sınır
TUN_VOL_TRAIL_MULT = 1.5    # trailing mesafesi: trail_mult × giriş-ATR (pip)
TUN_VOL_TRAIL_FLOOR = 40.0  # trail alt sınırı (pip) — 15 gibi düşük değer oransal-sıkı modu açar

# 2026-10-06 dolar-kuralı BE kilidi düzeltme testleri (XAUUSD'ye özel):
TUN_BE_USD_GOLD = 1.0       # BE dolar tabanı — garantili kilit hedefi ($)
TUN_BE_RATIO_GOLD = 0.60    # altın BE anında kilitlenen kâr oranı (2026-10-06 canlı kararı: 0.40→0.60)
TUN_BE_PIP_FIXED_GOLD = 0.0 # >0: BE tetiği+tabanı lot-bağımsız sabit pip (örn. 10) — hacimden arındırma

# 2026-10-07 erken trend-dönüş/düzeltme çıkışı (kullanıcı: "trend dönüşlerini daha erken algıla,
# cooldown değil"): pozisyon açıkken sembolün kendi 5M göstergesi pozisyona karşı dönünce SL'i
# beklemeden kapat. Canlıda opposite-skor flip'i (min_score 76-78) çok geç tetikleniyor; buradaki
# amaç skorun karşı eşiğe ulaşmasını beklemeden momentum kırılmasında çıkmak.
TUN_ST_FLIP_EXIT = False    # SuperTrend(5M) yönü pozisyona karşı dönünce bar kapanışında kapat
TUN_ST_FLIP_MIN_PNL = 0.0   # >0: MOMFLIP yalnız pnl(pip) >= eşikken (kâr koruma; 0 = zararda da erken kes)
TUN_FLIP_QUOTE = False
TUN_ST_FLIP_MIN_ATR = 0.0   # >0: MOMFLIP yalnız kâr giriş ATR'sinin bu katını aşarken (× entry ATR; 0 = kapalı)
TUN_S3_BTC_BUDGET_PCT = 50.0  # symbol_adaptive: S3 BTCUSD bütçe yüzdesi (canlı s3_btc_budget_pct; 50 = önceki davranış)
TUN_EMA_FLIP_EXIT = False   # EMA9/EMA21 çaprazı pozisyona karşı + kapanış EMA21 ötesinde → kapat
ST_EXIT_PERIOD = 10         # çıkış SuperTrend'i parametreleri (canlı sinyal ST ile aynı 10/3.0)
ST_EXIT_MULT = 3.0
TUN_EXT_GATE_XG = False     # XAU/BTC pyramid girişlerinde de EMA21 uzama kapısı (kovalamayı engelle)
TUN_ST_FLIP_TIGHTEN = 0.0   # >0: ST flip'te kapatmak yerine trailing'i bu pip'e sıkılaştır (kâr > 0 iken)

# 2026-10-07 "trend bitti" dedektörleri (giriş tarafı — kullanıcı: "trendin sona erdiğini erken
# algılayabilir miyiz?"). Çıkış tarafı chandelier ile çözüldü; buradaki hedef ölü trende YENİ
# giriş açılmasını önlemek (kayıp kümeleri tepedeki piramit yığılmalarından geliyordu).
TUN_HTF_ALIGN = False       # 15M SuperTrend yönüyle ters giriş yok (5M sıçraması HTF karşıysa = sayaç-trend giriş)
TUN_DIV_GATE = 0.0          # >0: RSI(14) uyumsuzluk eşiği — fiyat yeni zirve/dip, RSI teyit etmiyorsa giriş yok
TUN_PYR_AGE_MAX = 0         # >0: 5M SuperTrend yaşı bu barı aşınca AYNI yönde piramit (2./3. pozisyon) yok; ilk giriş serbest

# 2026-10-07 seri-SL soğuması (kullanıcı önerisi: "arka arkaya 3 SL ile kapanan işlem zararla
# kapandıysa 5 dk cooldown yapsın, sonra yeniden değerlendirsin — normal cooldown'dan hariç"):
# sembol ardışık tam-SL kayıplarını görünce kısa süreliğine YENİ giriş almaz (açık pozisyon
# yönetimi sürer; süre bitince normal değerlendirme). Kazançla kapanış seriyi sıfırlar.
TUN_LOSS_STREAK = 0         # 0 = kapalı; N = N ardışık tam-SL kaybında tetikle
TUN_LOSS_STREAK_CD = 300.0  # tetiklenince sembolün yeni giriş penceresi (saniye)

# 2026-10-07 giriş-kalibrasyonu projesi: alternatif giriş algoritmaları (--entry-mode).
# Mod kendi tetik şartını üretir; kapılar (EV/spread/korelasyon/seans) ve çıkış motoru
# klasikle BİREBİR aynıdır — adil karşılaştırma. OLD defteri hep klasik kalır (referans).
TUN_ENTRY_MODE = "classic"      # classic | london_breakout | pullback | donchian_adx
# 2026-12-22 piyasa rejimi adaptif yönetimi: ortak `app.market_regime` kuralı.
# Varsayılan KAPALI; --regime-tag yalnızca işlem kaydına rejim ekler,
# --regime-adaptive RADAR/S3 adaylarını rejim politikasına göre süzer.
TUN_REGIME_ADAPTIVE = False
TUN_REGIME_TAG = False
TUN_REGIME_POLICY = "v1"
TUN_REGIME_VOL_RATIO = 0.0  # >0: HIGH_VOL ATR oranı eşiğini geçici olarak ez (0 = modül varsayılanı 1.5)
_REGIME_CACHE: Dict[Tuple[str, int], Dict[str, Any]] = {}


def _regime_info(sym: str, bars: List[Tuple], ci: int) -> Dict[str, Any]:
    """Karar barına (ci-1, son kapanmış bar) kadar olan kapanmış mumlardan rejim.

    `bars[:ci]` son kapanmış barı da içerir; gelecekteki mumlar görünmez.
    Sonuç (sembol, bar) için önbelleklenir; adaptif kapı ve etiketleme aynı
    değeri paylaşır.
    """
    key = (sym, int(ci))
    hit = _REGIME_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from backend.app import market_regime
        closed = bars[max(0, ci - market_regime.LOOKBACK):ci]
        kwargs = {}
        if TUN_REGIME_VOL_RATIO > 0:
            kwargs["vol_ratio_high"] = float(TUN_REGIME_VOL_RATIO)
        info = market_regime.compute_features(closed, **kwargs)
    except Exception:  # noqa: BLE001 - ölçüm eksikliği karar yolunu kesmesin
        info = {"available": False, "regime": "UNKNOWN", "reason": "error"}
    _REGIME_CACHE[key] = info
    return info
# 2026-10-12 ÇOKLU-KOL modu (canlı-parite): canlı motor aynı anda BİRDEN ÇOK kolu işletir
# (S3 SuperTrend+RSI, London Breakout, EMA+ADX pullback, Donchian — bkz. forex.py canlı döngü).
# Replay'in tek-değerli --entry-mode'u bunu temsil edemiyordu → canlı↔replay yürütme farkı.
# --combined: kol başına kendi sembol listesi (--arm-symbols, s3_5m=...;s3_15m=...;...) ile
# her kolu ayrı ayrı üret, adayları klasik adaylarla AYNI kapı zincirinden geçir (dedup+bütçe
# paylaşılır — canlıdaki gibi). Boş --arm-symbols = boş tarif; klasik kol her zaman açık.
TUN_COMBINED = False
TUN_ARM_SYMBOLS: Dict[str, set] = {}
# SIRA CANLI `forex.py` DÖNGÜSÜNÜN BİREBİR AYNASIDIR (2026-10-14): canlıda kollar
# sırayla çalışır ve her kol kendi sembolünün ÖNCEKİ adayını düşürür
# (`candidates = [c for c in candidates if symbol != sym] + [yeni]`) → bir sembolde
# siklus sonunda YALNIZ SON ateşleyen kolun adayı kalır. Bu yüzden burada da donchian
# en başta, squeeze_kc en sonda: `_combined_arm_candidates` çıktısı sırayla emit
# edilir ve son ateşleyen sembolün adayını yerinden eder. Canlıda LB → LS gelir (LS
# harness'ta yok, bilinen ve belgelenmiş boşluk).
ARM_KEYS = ("donchian_adx", "s3_5m", "s3_15m", "fvg_pullback", "ema_adx_pullback", "london_breakout", "squeeze_kc")
TUN_DA_MAX_PER_DAY = 2        # donchian_adx: yön başına günde azami giriş (canlı ayarla aynı)
TUN_LB_BOX_END_H = 7            # Asya kutusu: 00:00 → 07:00 UTC
TUN_LB_ENTRY_END_H = 11         # tetik penceresi: 07:00 → 11:00 UTC
TUN_LB_SL_BOX_FRAC = 0.5        # SL = kutu yüksekliği × bu oran
TUN_LB_TP_R = 1.5               # TP = SL × bu R katı
TUN_LB_MIN_BOX_ATR = 0.0        # kutu yüksekliği < bu×ATR ise gün skip (0 = kapalı)
LB_STATE: Dict[Tuple[str, int, str], bool] = {}  # (sembol, gün, yön) → bugün tetiklendi
# 2026-10-12 london_sign modu durumları: sign penceresi (açılış,kapanış) ve giriş yapıldı bayrağı
LS_SIGN: Dict[Tuple[str, int, str], Tuple[float, float]] = {}
LS_STATE: Dict[Tuple[str, int, str], bool] = {}
# pullback modu (araştırma ADAY 1): HTF trend + ADX rejim + EMA21'e geri çekilme + dönüş mumu
TUN_PB_ADX_MIN = 20.0
TUN_PB_TOUCH_ATR = 0.25
TUN_PB_MAX_PER_DAY = 2

# ema_adx_pullback modu (kullanıcı spesifikasyonu, 2026-10-08):
#   EMA8 > EMA21 > EMA50 -> yalnız LONG ; EMA8 < EMA21 < EMA50 -> yalnız SHORT
#   ADX(14) > 25 ; fiyat EMA21'e geri çekilir ve trend yönünde kapanışla döner (onay barı)
#   SL = 1.5 x ATR(14) ; TP = 2.0 x ATR(14)  (0 -> sabit TP yok, --chandelier ile ATR trailing)
TUN_EAP_ADX_MIN = 25.0
TUN_EAP_TOUCH_ATR = 0.30      # barın EMA21'e "değmiş" sayılma toleransı (x ATR) / bar aralığı kesişimi
TUN_EAP_SL_ATR = 1.5
TUN_EAP_TP_ATR = 2.0
TUN_EAP_MAX_PER_DAY = 0       # 0 = sınırsız (spesifikasyona sadık)
# donchian_adx modu (araştırma ADAY 3+4 hibrit): Donchian-mid çaprazı + ADX + 2×ATR SL / 4×ATR TP
TUN_DA_ADX_MIN = 18.0
TUN_DA_DONCH = 20
TUN_DA_SL_ATR = 2.0
TUN_DA_TP_ATR = 4.0
# 2026-10-08 derinleştirilmiş web-araştırması modları (bkz. docs/ FX strategi araştırması):
#   donchian_pure — saf kanal kırılımı (en yüksek high/low, kapanış bazlı) + ADX; TP=trailing'e bırakılır
#   squeeze       — Bollinger bandwidth sıkışması + band dışı kapanış kırılımı
#   nr7           — Crabel NR7: son N barın en dar aralığı kırılımı
#   orb_ny        — London kutusu (07→13 UTC) → NY overlap (13→16 UTC) seans açılış-kırılımı + OR/ATR filtresi
# Ortak yeni-mod parametreleri: SL × ATR; mode_tp_atr > 0 ise sabit TP, 0 ise TP kapalı (chandelier trailing çıkar)
TUN_MODE_SL_ATR = 2.0
TUN_MODE_TP_ATR = 0.0           # 0 = sabit TP yok → --chandelier ile trail-öncelikli çıkış
TUN_SQUEEZE_BB_PCT = 20.0       # bandwidth bu persentilin altındaysa "sıkışma" sayılır
TUN_SQUEEZE_BB_PERIOD = 20
# Bollinger⊂Keltner sıkışma kırılımı (TTM/Squeeze-Momentum; John Carter)
TUN_SQZ_KC_BB_MULT = 2.0        # Bollinger std-dev çarpanı
TUN_SQZ_KC_MULT = 1.5           # Keltner ATR çarpanı
TUN_SQZ_KC_PERIOD = 20          # BB/Keltner periyodu
TUN_SQZ_KC_MOM_MIN = 0.0        # momentum |.| eşiği (>0 = momentum onayı şart)
TUN_SQZ_KC_TP_R = 2.0           # TP = SL × bu R katı (0 = sabit TP yok → trail)
TUN_NR7_N = 7                   # NR7: son 7 barın en dar aralığı
TUN_NR7_ADX_MIN = 18.0
TUN_ORB_BOX_START_H = 7         # London kutusu başlangıç saati (UTC)
TUN_ORB_BOX_END_H = 13          # London kutusu bitiş saati (UTC)
TUN_ORB_ENTRY_START_H = 13      # tetik penceresi başlangıç (UTC)
TUN_ORB_ENTRY_END_H = 16        # tetik penceresi bitiş (UTC)
TUN_ORB_MIN_ATR = 0.0           # kutu yüksekliği / ATR alt sınırı (0 = kapalı)
TUN_ORB_MAX_ATR = 0.0           # kutu yüksekliği / ATR üst sınırı (0 = kapalı)
TUN_ORB_SL_FRAC = 0.5           # SL = kutu yüksekliği × bu oran
TUN_ORB_TP_R = 1.5              # TP = SL × bu R katı; 0 = sabit TP yok → trail-ride (aşağı bkz.)
# 2026-10-12 ORB TRAIL-RIDE: araştırma kanıtı (Zarattini-Aziz, Seeck) küçük sabit TP'nin
# runner'ı kestiğini, EDGE'in 10R/EoD trail ile geldiğini söyler. Bizim orb modumuz yalnız
# 1.5R sabit TP ile test edilmişti (docs/FX_TREND_SCALPING_TOP5: "en somut test boşluğumuz").
# --orb-tp-r 0 → tp kapalı, chandelier trailing çıkar; --orb-hold-h ile EoD/zaman çıkışı.
TUN_ORB_HOLD_H = 0              # >0: girişten bu saat (UTC) sonra zorla kapat (0 = kapalı)
# 2026-10-12 LONDON SIGN MOMENTUM (yeni mod): Seeck 2026 (SSRN 7008318) — Londra açılışı ilk
# 30-dk sign sinyali FX'te 6 enstrümandan 5'inde p<0.001; maliyet sonrası pozitif kalan TEK
# intraday momentum (USDJPY OOS Sortino 0.748). Kural: 07:00-07:30 UTC aralığının yönü =
# günün yönü; 07:30-08:00'de o yönde gir; EoD'e kadar trail ile taşı.
TUN_LS_SYMS: set = set()        # boş = tüm semboller; dolu = yalnız bu semboller
TUN_LS_SIGN = "07:00-07:30"     # sign penceresi (UTC)
TUN_LS_ENTRY = "07:30-08:00"    # giriş penceresi (UTC)
TUN_LS_HOLD_H = 8               # girişten bu saat sonra zorla kapat (EoD ≈ 07:30+8h=15:30 UTC)
TUN_LS_SL_ATR = 1.5             # SL (× ATR(14)); TP yok → trailing ride
# 2026-10-08 araştırma: MTF trend kapısı (H1 EMA200 durumu, yalnız kapanmış saat barları).
# En çok tekrarlanan risk-ayarlı iyileştirme; PF'i değil drawdown'ı düşürür.
TUN_HTF_EMA200_GATE = False     # True: 5m giriş yalnız H1 EMA200 trend yönüyle uyumluysa
TUN_HTF_EMA200_PCT = 0          # 0 = 5m tüm modalar; >0 = mod seçiliyse yalnız bu moda uygula (kullanılmıyor)
# Göreli-ATR bandı (araştırma: mutlak pip tabanı yerine ATR'nin kendi medyanına göre bandı)
TUN_REL_ATR_BAND = False        # True: 0.8×medyan ≤ ATR ≤ 3.0×medyan değilse giriş yok
TUN_REL_ATR_LO = 0.8
TUN_REL_ATR_HI = 3.0
TUN_REL_ATR_LOOKBACK = 576      # ~2 gün 5m bar (medyan penceresi)
# Süpürme hızlandırması: OLD defterini atla (yalnız NEW koşulur) — teknik göstergeler bar
# başına tek kez hesaplanır, ~2× hız. Referans karşılaştırması gereken koşularda KAPALI tut.
TUN_SKIP_OLD = False
# ---- 2026-10-08 Dalga-2 araştırma adayları (kodlamaya değer 6 aday) ----
#   eurusd_tod   — EURUSD saat-günü sezonsallığı: EUR saatleri short / USD saatleri long (günde 1)
#   orb_filtered — filtreli seans-open ORB: 15m kutu + OR/ADR bandı + gün-trend onayı + time-exit
#   squeeze_exp  — 15m sıkışma-armed genişleme barı (yön HTF trendinden; 5m yürütme)
#   reopen_fade  — günlük reopen gap-fade (broker günü ilk saat; spread-filtreli)
#   tokyo_fix    — Tokyo 09:55 (00:55 UTC) fix tevriti (USDJPY, gotobi/ay-sonu)
TUN_TOD_LONG_HOURS = "12-16"    # EURUSD long (USD saatleri) UTC aralığı
TUN_TOD_SHORT_HOURS = "7-11"    # EURUSD short (EUR saatleri) UTC aralığı
TUN_ORB15_BOX_MIN = 15          # filtreli ORB kutu uzunluğu (dakika)
TUN_ORB15_OR_ADR_LO = 0.05      # OR/ADR alt sınır (Yahoo 5m'de ADR sıkışık: ampirik med ~0.10)
TUN_ORB15_OR_ADR_HI = 0.25      # OR/ADR üst sınır (araştırma 0.25-0.60 24s-ADR içindi; burada kaydırıldı)
TUN_ORB15_MIN_ADR_PIPS = 25.0   # ADR tabanı (pip; ampirik EURUSD ~38, GBPJPY ~102)
TUN_ORB15_SESSIONS = "7,13"     # seans açılış saatleri (UTC): London 07, NY 13
TUN_ORB15_MAX_HOLD_H = 4.0      # time-exit (saat)
TUN_SQX_COMP_PCT = 20.0         # ATR%/BBW sıkışma persentili
TUN_SQX_HTF_TREND = True        # yön: H1 trend yönünde genişleme barı (True), yoksa bar yönü
TUN_REOPEN_LOOKBACK_MIN = 5     # gap ölçümü: önceki kapanış penceresi (dk)
TUN_REOPEN_MIN_GAP_PIPS = 1.0   # fade için min gap (pip)
TUN_REOPEN_SPREAD_MULT = 2.5    # spread bu kat ×ortalamanın üstündeyse girme (rollover koruması)
TUN_TFIX_SYM = "USDJPY"         # Tokyo fix tevrit sembolü
TUN_TFIX_WINDOW_MIN = 5         # fix öncesi/sonrası pencere (dk)
TUN_TFIX_GOTOBI_ONLY = False    # True: yalnız 5/10/15/20/25/ay-sonu günleri
TUN_MODE_FLAT16 = False         # 16:00 UTC'de FX pozisyonlarını zorla kapat (araştırma ADAY 5)
MODE_DAY_STATE: Dict[Tuple[str, int, str], int] = {}  # (sembol, gün, yön) → gün içi giriş sayısı
MODE_SYMBOLS: set = set()       # boş = mod tüm sembollerde; dolu = yalnız bu sembollerde
# goose AI strateji #3 — Supertrend + RSI Pullback (2026-10-08 kural seti):
#   ST(10,3) yönü (kapanmış bar) + EMA200 tarafı + ADX>25 + RSI(14) pullback:
#   LONG: RSI 50 altına sarkıp 40-50 bandına girer, sonra 50 üstüne kapanışla döner → BUY
#   SHORT: RSI 50 üstüne çıkıp 50-60 bandına sarkar, sonra 50 altına kapanışla iner → SELL
#   SL = 1.5×ATR(14); TP = 2.0×ATR(14) veya TP'siz + ST-flip çıkışı (MOMFLIP)
TUN_SRP_RSI_LO = 40.0           # long pullback bandı alt sınırı (RSI bu değerin altına inmezse de 50 altına sarkma geçerli)
TUN_SRP_ADX_MIN = 25.0          # 0 = ADX filtresi kapalı (spec: opsiyonel ama önerilir)
TUN_SRP_EMA200 = True           # EMA200 tarafı filtresi (spec: açık)
TUN_SRP_SL_ATR = 1.5            # SL (× ATR14)
TUN_SRP_TP_ATR = 2.0            # TP (× ATR14); 0 = sabit TP yok (--st-flip-exit ile ST çevirince çık)
TUN_SRP_MAX_PER_DAY = 0         # 0 = sınırsız (duplicate koruması motor tarafında MAX_PER_SYMBOL_DIR ile)
# goose AI strateji #4 — Bollinger "Band Walk" (2026-10-08 kural seti):
#   Walk tespiti: son N barda ≥K kez üst/alt banda değmiş VE kapanışlar SMA20'nin doğru tarafında
#   Squeeze koruması: BBW son 100 barın alt %40'ındaysa giriş yok
#   Re-entry (spec önerilen): band dışına kapanış → band içine geri giriş → tekrar band tarafında kapanış → giriş
#   SL = max(1.5×ATR14, swing low − 0.5×ATR mesafesi); TP = sabit TP yok, orta-bant/karşı-bant çıkışı modda
TUN_BBW_WALK_N = 8              # walk tespit penceresi (bar)
TUN_BBW_WALK_TOUCH = 3          # pencerede min bant temas sayısı
TUN_BBW_ADX_MIN = 25.0          # 0 = ADX kapalı (spec: band walk'ı yataydan ayıran ana filtre)
TUN_BBW_EMA200 = True           # EMA200 tarafı filtresi (spec: açık)
TUN_BBW_SQZ_PCT = 40.0          # BBW bu persentilin altındaysa squeeze → giriş yok (0 = kapalı)
TUN_BBW_SL_ATR = 1.5            # min SL (× ATR14); gerçek SL = max(bu, swing low − 0.5×ATR)
TUN_BBW_TP_ATR = 0.0            # sabit TP (× ATR14); 0 = TP yok (orta-bant/karşı-bant çıkışı VAR)
BBW_STATE: Dict[Tuple[str, int], int] = {}  # (sembol, yön +1/-1) → re-entry durum makinesi
                                # 0:armed-dışı 1:band-dışı-kapanış-geldi 2:band-içine-geri-girdi (tekrar band tarafı kapanış → giriş)
# Giriş-modu çıkış motoru state'i: (sembol, yönde pozisyon çifti değil — pozisyonla taşınmalı;
# manage_book pos bazlı olduğu için orta-bant/karşı-bant çıkışı TUN_BBW_EXIT_MID bayrağıyla
# manage_position sonrası _momflip_exit deseninde işlenir.
TUN_BBW_EXIT_MID = True         # long: kapanış SMA20 altı → çık; short: kapanış SMA20 üstü → çık
TUN_BBW_EXIT_OPP_BAND = True    # karşı banda kapanış dokunuşu → çık
_SR_EMA_CACHE: Dict[str, List[float]] = {}   # sembol → tam EMA200 serisi (supertrend_rsi + bb_bandwalk paylaşır)
_SR_RSI_CACHE: Dict[str, List[Optional[float]]] = {}  # sembol → tam RSI(14) serisi
_SR_ATR_CACHE: Dict[str, List[float]] = {}   # sembol → tam ATR(14) serisi
_SR_ST_CACHE: Dict[str, List[int]] = {}      # sembol → ST(10,3) yön serisi


def _bb_bandwidth_series(closes: List[float], period: int = 20, mult: float = 2.0) -> List[float]:
    """Bollinger bant genişliği serisi: (upper−lower)/mid. Sıkışma (squeeze) tespiti için.

    i. değer yalnız i ve öncesi kapanışlardan türetilir (look-ahead yok). İlk period-1
    barda tanımsız → 0.0 döner. Kayan toplam/kare-toplam ile O(n) — bar başına yeniden
    hesaplama O(n²) olurdu (squeeze modu 16k barlık seride koşuyu dakikalara çıkarıyordu).
    """
    n = len(closes)
    out = [0.0] * n
    if n < period:
        return out
    s = 0.0
    s2 = 0.0
    for j in range(period):
        s += closes[j]
        s2 += closes[j] * closes[j]
    for i in range(period - 1, n):
        if i >= period:
            s += closes[i] - closes[i - period]
            s2 += closes[i] * closes[i] - closes[i - period] * closes[i - period]
        m = s / period
        if m > 0:
            var = max(0.0, s2 / period - m * m)
            out[i] = (2.0 * mult * (var ** 0.5)) / m
    return out


# Squeeze modu bandwidth serisi önbelleği: sembol → tam seri (her barda yeniden hesaplamayı önler)
_BB_BW_CACHE: Dict[str, List[float]] = {}

# Keltner/Squeeze-Momentum serisi önbelleği: sembol → (bb_up, bb_lo, kc_up, kc_lo, kc_mid, mom)
_SQZ_KC_CACHE: Dict[str, Any] = {}


def _wilder_ema_series(vals: List[float], period: int) -> List[float]:
    """Wilder yumuşatmalı EMA — klasik Keltner Kanalı'nda (20,1.5) kullanılan form."""
    if not vals:
        return []
    k = 1.0 / period
    seed = sum(vals[:period]) / min(period, len(vals))
    out = [seed] * min(period, len(vals))
    e = seed
    for v in vals[period:]:
        e += k * (v - e)
        out.append(e)
    return out


def _squeeze_kc_series(bars: List[Tuple], period: int = 20, bb_mult: float = 2.0,
                       kc_mult: float = 1.5) -> Dict[str, List[float]]:
    """Bollinger ⊂ Keltner sıkışma serisi + LazyBear squeeze momentum.

    BB(20,2 SMA) üst/alt, Keltner(20,1.5 Wilder-EMA ± mult×ATR) üst/alt/orta ve
    momentum (close − midRange) doğrusal regresyonu. Sıkışma = bb_up < kc_up VE bb_lo > kc_lo.
    i. değerler yalnız i ve öncesi barlardan türetilir (look-ahead yok).
    """
    n = len(bars)
    closes = [b[4] for b in bars]
    bb_up = [0.0] * n
    bb_lo = [0.0] * n
    # SMA(20) ± 2σ kayan pencere
    s = s2 = 0.0
    for i in range(n):
        s += closes[i]
        s2 += closes[i] * closes[i]
        if i >= period:
            s -= closes[i - period]
            s2 -= closes[i - period] * closes[i - period]
        if i >= period - 1:
            m = s / period
            var = max(0.0, s2 / period - m * m)
            sd = var ** 0.5
            bb_up[i] = m + bb_mult * sd
            bb_lo[i] = m - bb_mult * sd
    # TR → Wilder • ATR serisi
    trs = []
    prev_c = closes[0]
    for b in bars:
        trs.append(max(b[2] - b[3], abs(b[2] - prev_c), abs(b[3] - prev_c)))
        prev_c = b[4]
    if len(trs) >= period:
        seed = sum(trs[:period]) / period
        atr = [seed] * period
        a = seed
        for i in range(period, len(trs)):
            a = (a * (period - 1) + trs[i]) / period
            atr.append(a)
        atr = atr[:n]
    else:
        atr = trs[:]
    kc_mid = _wilder_ema_series(closes, period)
    # Momentum = close − (en yüksek high + en düşük low + SMA)/3 son `period` barda
    mom = [0.0] * n
    for i in range(period - 1, n):
        win = bars[i - period + 1:i + 1]
        hi = max(b[2] for b in win)
        lo = min(b[3] for b in win)
        sma = sum(b[4] for b in win) / period
        mom[i] = closes[i] - (hi + lo + sma) / 3.0
    return {
        "bb_up": bb_up, "bb_lo": bb_lo, "kc_mid": kc_mid,
        "kc_up": [kc_mid[i] + kc_mult * atr[i] for i in range(n)],
        "kc_lo": [kc_mid[i] - kc_mult * atr[i] for i in range(n)],
        "mom": mom,
    }


def _sr_ema200_series(closes: List[float], cache_key: str) -> List[float]:
    """EMA(200) tam serisi (sembol başına önbellekli; look-ahead yok)."""
    cached = _SR_EMA_CACHE.get(cache_key)
    if cached is not None and len(cached) == len(closes):
        return cached
    out = _ema_series(closes, 200)
    _SR_EMA_CACHE[cache_key] = out
    return out


def _sr_rsi14_series(closes: List[float], cache_key: str) -> List[Optional[float]]:
    """Wilder RSI(14) tam serisi (sembol başına önbellekli; look-ahead yok)."""
    cached = _SR_RSI_CACHE.get(cache_key)
    if cached is not None and len(cached) == len(closes):
        return cached
    out = _rsi_wilder(closes, 14)
    _SR_RSI_CACHE[cache_key] = out
    return out


def _sr_atr14_series(bars: List[Tuple], cache_key: str) -> List[float]:
    """ATR(14) tam serisi (mini motor; sembol başına önbellekli)."""
    cached = _SR_ATR_CACHE.get(cache_key)
    if cached is not None and len(cached) == len(bars):
        return cached
    out = _mini_atr_series(bars, 14)
    _SR_ATR_CACHE[cache_key] = out
    return out
# Dalga-2: H1 EMA200 trend durumu önbelleği (squeeze_exp yön filtresi + H1 kapısı paylaşır)
_HTF_EMA_STATE: Dict[str, Dict[int, int]] = {}
# Dalga-2: ADR (avg daily range) serisi önbelleği — sembol → {ts: adr_pips}
_ADR_CACHE: Dict[str, List[float]] = {}


def _parse_hour_span(span: str) -> Tuple[int, int]:
    """'7-11' veya '07:00-07:30' → (7, 11) / (7, 7.5). Geçersizse (0,0) döner.

    Saat cinsinden float döner (dakika hassasiyeti için, ör. 07:30 → 7.5).
    """
    try:
        a, b = span.split("-")
        return _hour_float(a), _hour_float(b)
    except (ValueError, AttributeError):
        return (0, 0)


def _hour_float(tok: str) -> float:
    """'7' → 7.0 ; '07:30' → 7.5."""
    parts = tok.strip().split(":")
    h = float(parts[0])
    if len(parts) > 1:
        h += float(parts[1]) / 60.0
    return h


def _adr_pips(bars: List[Tuple], ci: int, days: int = 14) -> Optional[float]:
    """Son `days` tam günün ortalama gün-içi aralığı (high-low), pip cinsinden fiyat ölçeğiyle.
    Dönüş fiyat cinsindendir (pip değil); çağıran pip_size'a böler."""
    if ci < 30:
        return None
    day_hi: Dict[int, float] = {}
    day_lo: Dict[int, float] = {}
    start = max(0, ci - 12 * 24 * days)
    for b in bars[start:ci]:
        d = int(b[0] // 86400)
        hi = day_hi.get(d)
        if hi is None or b[2] > hi:
            day_hi[d] = b[2]
        lo = day_lo.get(d)
        if lo is None or b[3] < lo:
            day_lo[d] = b[3]
    spans = [day_hi[d] - day_lo[d] for d in day_hi if d in day_lo]
    if len(spans) < 5:
        return None
    return sum(spans) / len(spans)


def _slope_sign(vals: List[float]) -> int:
    """Basit eğim işareti: son değer − ilk değer."""
    if len(vals) < 2:
        return 0
    d = vals[-1] - vals[0]
    if d > 0:
        return 1
    if d < 0:
        return -1
    return 0


def _mode_session_ok(sym: str, hour: int) -> bool:
    """Araştırma ADAY 5 seans penceresi: FX 07:00-16:00 UTC; JPY çiftleri 00:00-16:00."""
    if "JPY" in sym.upper():
        return 0 <= hour < 16
    return 7 <= hour < 16


def _entry_mode_candidate(sym: str, ts: float, bars: List[Tuple], ci: int,
                          tech: Dict[str, Any], pip_size: float) -> Optional[Dict[str, Any]]:
    """Alternatif giriş modu üreticisi (classic dışı modlar). None = aday yok.

    london_breakout: Asya kutusu (00:00→TUN_LB_BOX_END_H UTC) high/low;
    tetik penceresi içinde close kutu dışına taşarsa yönünde tek giriş/gün.
    SL = kutu yüksekliği × frac, TP = SL × R. Kutu-ATR filtresi opsiyonel.
    """
    hour = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).hour

    if TUN_ENTRY_MODE == "london_breakout":
        if hour < TUN_LB_BOX_END_H or hour >= TUN_LB_ENTRY_END_H:
            return None
        day = int(ts // 86400)
        window = bars[max(0, ci - 300):ci]
        box = [b for b in window
               if int(b[0] // 86400) == day and int((b[0] % 86400) // 3600) < TUN_LB_BOX_END_H]
        if len(box) < 10:
            return None
        box_hi = max(b[2] for b in box)
        box_lo = min(b[3] for b in box)
        box_h = box_hi - box_lo
        atr_price = float(tech.get("atr") or 0.0)
        if TUN_LB_MIN_BOX_ATR > 0 and atr_price > 0 and box_h < TUN_LB_MIN_BOX_ATR * atr_price:
            return None
        c = bars[ci - 1][4]
        if c > box_hi:
            action = "BUY"
        elif c < box_lo:
            action = "SELL"
        else:
            return None
        key = (sym, day, action)
        if LB_STATE.get(key):
            return None
        LB_STATE[key] = True
        if box_h <= 0 or pip_size <= 0:
            return None
        sl_pips = (box_h * TUN_LB_SL_BOX_FRAC) / pip_size
        return {"action": action, "exits": {"sl_pips": round(sl_pips, 1), "tp_pips": round(sl_pips * TUN_LB_TP_R, 1)}}

    if TUN_ENTRY_MODE == "pullback":
        if not _mode_session_ok(sym, hour):
            return None
        adx = float(tech.get("adx") or 0.0)
        if adx < TUN_PB_ADX_MIN:
            return None
        htf = str(tech.get("htf_trend") or "")
        atr_price = float(tech.get("atr") or 0.0)
        ema21 = float(tech.get("ema21") or 0.0)
        if atr_price <= 0 or ema21 <= 0:
            return None
        c = bars[ci - 1][4]
        o = bars[ci - 1][1]
        lo8 = min(b[3] for b in bars[max(0, ci - 8):ci])
        hi8 = max(b[2] for b in bars[max(0, ci - 8):ci])
        touch = abs(c - ema21) <= TUN_PB_TOUCH_ATR * atr_price
        if not touch:
            return None
        day = int(ts // 86400)
        if htf == "BULLISH" and c > ema21 and c >= o:
            action = "BUY"
        elif htf == "BEARISH" and c < ema21 and c <= o:
            action = "SELL"
        else:
            return None
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= TUN_PB_MAX_PER_DAY:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        if action == "BUY":
            sl_pips = ((c - lo8) / pip_size) + 0.3 * atr_price / pip_size
        else:
            sl_pips = ((hi8 - c) / pip_size) + 0.3 * atr_price / pip_size
        sl_pips = max(0.8 * atr_price / pip_size, min(2.5 * atr_price / pip_size, sl_pips))
        return {"action": action, "exits": {"sl_pips": round(sl_pips, 1), "tp_pips": round(2.0 * sl_pips, 1)}}

    if TUN_ENTRY_MODE == "ema_adx_pullback":
        # Kullanıcı spesifikasyonu (2026-10-08) — deterministik EMA+ADX geri-çekilme skalpi:
        #   (1) EMA dizilimi: 8>21>50 yalnız LONG, 8<21<50 yalnız SHORT
        #   (2) ADX(14) > 25 (trend rejimi)
        #   (3) geri çekilme: bar EMA21'i keser (low<=e21<=high) veya kapanış EMA21'e 0.30xATR mesafede
        #   (4) onay: kapanış EMA21'in trend tarafında ve bar trend yönünde (BUY: c>o, SELL: c<o)
        # Seans kapısı/spesifikasyon dışı filtre UYGULANMAZ (kural seti birebir).
        adx = float(tech.get("adx") or 0.0)
        if adx < TUN_EAP_ADX_MIN:
            return None
        atr_price = float(tech.get("atr") or 0.0)
        e8 = float(tech.get("ema8") or 0.0)
        e21 = float(tech.get("ema21") or 0.0)
        e50 = float(tech.get("ema50") or 0.0)
        if atr_price <= 0 or e8 <= 0 or e21 <= 0 or e50 <= 0 or pip_size <= 0:
            return None
        c = bars[ci - 1][4]
        o = bars[ci - 1][1]
        h = bars[ci - 1][2]
        l = bars[ci - 1][3]
        touch = (l <= e21 <= h) or (abs(c - e21) <= TUN_EAP_TOUCH_ATR * atr_price)
        if not touch:
            return None
        if e8 > e21 > e50 and c > e21 and c > o:
            action = "BUY"
        elif e8 < e21 < e50 and c < e21 and c < o:
            action = "SELL"
        else:
            return None
        if TUN_EAP_MAX_PER_DAY > 0:
            day = int(ts // 86400)
            key = (sym, day, action)
            if MODE_DAY_STATE.get(key, 0) >= TUN_EAP_MAX_PER_DAY:
                return None
            MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        return {"action": action,
                "exits": {"sl_pips": round(TUN_EAP_SL_ATR * atr_price / pip_size, 1),
                          "tp_pips": round(TUN_EAP_TP_ATR * atr_price / pip_size, 1)}}

    if TUN_ENTRY_MODE == "donchian_adx":
        if not _mode_session_ok(sym, hour):
            return None
        adx = float(tech.get("adx") or 0.0)
        if adx < TUN_DA_ADX_MIN:
            return None
        n = TUN_DA_DONCH
        window = bars[max(0, ci - (n + 1)):ci]
        if len(window) < n:
            return None
        hi_n = max(b[2] for b in window[:-1])
        lo_n = min(b[3] for b in window[:-1])
        mid = (hi_n + lo_n) / 2.0
        c = bars[ci - 1][4]
        prev_c = bars[ci - 2][4]
        prev_mid = (max(b[2] for b in window[:-2]) + min(b[3] for b in window[:-2])) / 2.0 if len(window) > 2 else mid
        atr_price = float(tech.get("atr") or 0.0)
        if atr_price <= 0:
            return None
        if prev_c <= prev_mid and c > mid:
            action = "BUY"
        elif prev_c >= prev_mid and c < mid:
            action = "SELL"
        else:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        # 2026-11-12: sabit 2 -> ayarlanabilir (canlı `donchian_max_per_day` ile aynı varsayılan)
        if TUN_DA_MAX_PER_DAY > 0 and MODE_DAY_STATE.get(key, 0) >= TUN_DA_MAX_PER_DAY:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        sl_pips = TUN_DA_SL_ATR * atr_price / pip_size
        tp_pips = TUN_DA_TP_ATR * atr_price / pip_size
        return {"action": action, "exits": {"sl_pips": round(sl_pips, 1), "tp_pips": round(tp_pips, 1)}}

    # ---- 2026-10-08 derinleştirilmiş web-araştırması adayları ----
    # Ortak gövde: SL/TP modül parametrelerinden; TP=0 ise çıkış chandelier trailing'e bırakılır.
    def _mode_atr_exits() -> Optional[Dict[str, float]]:
        ap = float(tech.get("atr") or 0.0)
        if ap <= 0 or pip_size <= 0:
            return None
        return {"sl_pips": round(TUN_MODE_SL_ATR * ap / pip_size, 1),
                "tp_pips": round(TUN_MODE_TP_ATR * ap / pip_size, 1)}

    if TUN_ENTRY_MODE == "donchian_pure":
        # Saf kanal kırılımı (Turtle formu): kapanış önceki N barın EN YÜKSEK high / en düşük low
        # seviyesini aşarsa. Araştırma: intraday ekstrem yerine KAPANIŞ kullanmak yanlış kırılımı
        # azaltır; orta-hat çaprazından (donchian_adx) farklı davranır ve TP'yi trailing'e bırakmak
        # Donchian'ın trend-günü kenarını kurtarır (sabit 4×ATR TP nadir trendi kesiyordu).
        if not _mode_session_ok(sym, hour):
            return None
        adx = float(tech.get("adx") or 0.0)
        if adx < TUN_DA_ADX_MIN:
            return None
        n = TUN_DA_DONCH
        window = bars[max(0, ci - (n + 1)):ci]
        if len(window) < n:
            return None
        hi_n = max(b[2] for b in window[:-1])
        lo_n = min(b[3] for b in window[:-1])
        c = bars[ci - 1][4]
        if c > hi_n:
            action = "BUY"
        elif c < lo_n:
            action = "SELL"
        else:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= 2:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        ex = _mode_atr_exits()
        if ex is None:
            return None
        return {"action": action, "exits": ex}

    if TUN_ENTRY_MODE == "squeeze":
        # Bollinger bant sıkışması (bandwidth düşük persentil) + band dışı kapanış kırılımı.
        # Sıkışma yön vermez; yön EMA50 tarafıyla (momentum tiebreaker) belirlenir.
        if not _mode_session_ok(sym, hour):
            return None
        period = TUN_SQUEEZE_BB_PERIOD
        if ci < period + 100:
            return None
        bw = _BB_BW_CACHE.get(sym)
        if bw is None or len(bw) < ci:
            bw = _bb_bandwidth_series([b[4] for b in bars], period, 2.0)
            _BB_BW_CACHE[sym] = bw
        recent_bw = [x for x in bw[max(0, ci - 100):ci] if x > 0]
        if len(recent_bw) < 50:
            return None
        cur_bw = bw[ci - 1]
        if cur_bw <= 0:
            return None
        thr = sorted(recent_bw)[max(0, int(len(recent_bw) * TUN_SQUEEZE_BB_PCT / 100.0) - 1)]
        if cur_bw > thr:
            return None
        closes_s = [b[4] for b in bars[:ci]]
        win = closes_s[-period:]
        m = sum(win) / period
        sd = (sum((x - m) ** 2 for x in win) / period) ** 0.5
        up, lo = m + 2.0 * sd, m - 2.0 * sd
        c = bars[ci - 1][4]
        ema50 = float(tech.get("ema50") or 0.0)
        if c > up and c >= ema50:
            action = "BUY"
        elif c < lo and c <= ema50:
            action = "SELL"
        else:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= 2:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        ex = _mode_atr_exits()
        if ex is None:
            return None
        return {"action": action, "exits": ex}

    if TUN_ENTRY_MODE == "squeeze_kc":
        # Bollinger⊂Keltner sıkışma kırılımı (TTM / Squeeze-Momentum; John Carter).
        # Sıkışma: BB üst < Keltner üst VE BB alt > Keltner alt. Kırılım: sıkışma sonrası
        # BB bandının DIŞINDA kapanış (fitil değil gövde). Yön: bandın çıktığı taraf —
        # momentum (close−midRange regresyonu) aynı işaretliyse teyitli.
        period = TUN_SQZ_KC_PERIOD
        if ci < period + 30:
            return None
        ser = _SQZ_KC_CACHE.get(sym)
        if ser is None or len(ser.get("bb_up", [])) != len(bars):
            ser = _squeeze_kc_series(bars, period, TUN_SQZ_KC_BB_MULT, TUN_SQZ_KC_MULT)
            _SQZ_KC_CACHE[sym] = ser
        j = ci - 1
        bb_u, bb_l = ser["bb_up"][j], ser["bb_lo"][j]
        kc_u, kc_l = ser["kc_up"][j], ser["kc_lo"][j]
        if bb_u <= 0 or bb_l <= 0:
            return None
        # Sıkışma bu barda mı bitti? Bir önceki barda sıkışma vardı, şimdi bant dışına çıktı.
        jp = ci - 2
        squeezed_prev = (ser["bb_up"][jp] < ser["kc_up"][jp]) and (ser["bb_lo"][jp] > ser["kc_lo"][jp])
        released = (bb_u >= kc_u) or (bb_l <= kc_l)
        if not (squeezed_prev and released):
            return None
        c = bars[j][4]
        mom = ser["mom"][j]
        if c >= bb_u and mom >= TUN_SQZ_KC_MOM_MIN:
            action = "BUY"
        elif c <= bb_l and mom <= -TUN_SQZ_KC_MOM_MIN:
            action = "SELL"
        else:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= 2:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        # SL: Keltner orta hattının hemen arkası (spec). TP: yok → chandelier/ATR trailing.
        pip = pip_size
        sl_price = abs(c - ser["kc_mid"][j])
        sl_pips = round(sl_price / pip, 1) if pip > 0 else 0.0
        if sl_pips <= 0:
            ex = _mode_atr_exits()
            if ex is None:
                return None
            return {"action": action, "exits": ex}
        tp = TUN_SQZ_KC_TP_R * sl_pips
        return {"action": action, "exits": {"sl_pips": sl_pips, "tp_pips": round(tp, 1)}}

    if TUN_ENTRY_MODE == "nr7":
        # Crabel NR7: son N barın EN DAR aralıklı barı; ardından o barın high/low kırılımı.
        # Sıkışma sonrası genişleme etkisi belgelenmiş; yön kırılım yönünden alınır.
        if not _mode_session_ok(sym, hour):
            return None
        n = TUN_NR7_N
        if ci < n + 2:
            return None
        nr_idx = ci - 2  # bir önceki tamamlanmış bar NR mi?
        rng = [bars[j][2] - bars[j][3] for j in range(ci - n - 1, ci - 1)]
        if not rng:
            return None
        nr_range = bars[nr_idx][2] - bars[nr_idx][3]
        if nr_range <= 0 or nr_range > min(rng) + 1e-12:
            return None
        adx = float(tech.get("adx") or 0.0)
        if TUN_NR7_ADX_MIN > 0 and adx < TUN_NR7_ADX_MIN:
            return None
        nr_hi = bars[nr_idx][2]
        nr_lo = bars[nr_idx][3]
        c = bars[ci - 1][4]
        if c > nr_hi:
            action = "BUY"
        elif c < nr_lo:
            action = "SELL"
        else:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= 2:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        ex = _mode_atr_exits()
        if ex is None:
            return None
        return {"action": action, "exits": ex}

    if TUN_ENTRY_MODE == "orb_ny":
        # London kutusu (07→13 UTC) → NY overlap (13→16 UTC) açılış-kırılımı. Araştırma:
        # overlap en geniş saatlik aralık + en dar spread → seans kırılımının tek net-pozitif
        # penceresi; OR/ATR genişlik filtresi (çok dar = gürültü, çok geniş = tükenmiş) şart.
        if hour < TUN_ORB_ENTRY_START_H or hour >= TUN_ORB_ENTRY_END_H:
            return None
        day = int(ts // 86400)
        window = bars[max(0, ci - 400):ci]
        box = [b for b in window
               if int(b[0] // 86400) == day
               and TUN_ORB_BOX_START_H <= int((b[0] % 86400) // 3600) < TUN_ORB_BOX_END_H]
        if len(box) < 20:
            return None
        box_hi = max(b[2] for b in box)
        box_lo = min(b[3] for b in box)
        box_h = box_hi - box_lo
        atr_price = float(tech.get("atr") or 0.0)
        if atr_price <= 0 or box_h <= 0:
            return None
        if TUN_ORB_MIN_ATR > 0 and box_h < TUN_ORB_MIN_ATR * atr_price:
            return None
        if TUN_ORB_MAX_ATR > 0 and box_h > TUN_ORB_MAX_ATR * atr_price:
            return None
        c = bars[ci - 1][4]
        if c > box_hi:
            action = "BUY"
        elif c < box_lo:
            action = "SELL"
        else:
            return None
        key = (sym, day, action)
        if LB_STATE.get(key):
            return None
        LB_STATE[key] = True
        if pip_size <= 0:
            return None
        sl_pips = (box_h * TUN_ORB_SL_FRAC) / pip_size
        # TUN_ORB_TP_R = 0 → sabit TP yok → çıkış chandelier trailing'e bırakılır (trail-ride).
        # TUN_ORB_HOLD_H > 0 → girişten bu saat sonra zorla kapat (EoD çıkışı).
        _orb_out = {"action": action, "exits": {"sl_pips": round(sl_pips, 1),
                                                "tp_pips": round(sl_pips * TUN_ORB_TP_R, 1)}}
        if TUN_ORB_HOLD_H > 0:
            _orb_out["time_stop_bars"] = int(TUN_ORB_HOLD_H * 12)   # 5m bar → saat
        return _orb_out

    if TUN_ENTRY_MODE == "london_sign":
        # Seeck 2026 Londra-açılışı sign-momentum (FX'te maliyet sonrası pozitif kalan tek
        # intraday momentum). Sign penceresi yönü belirler; giriş penceresinde o yönde gir;
        # EoD'e (girişten TUN_LS_HOLD_H saat) kadar trail ile taşınır.
        if TUN_LS_SYMS and sym.upper() not in TUN_LS_SYMS:
            return None
        sign_lo, sign_hi = _parse_hour_span(TUN_LS_SIGN)
        ent_lo, ent_hi = _parse_hour_span(TUN_LS_ENTRY)
        sec_of_day = ts % 86400
        day = int(ts // 86400)
        key = (sym, day, "sign")
        if sign_lo * 3600 <= sec_of_day < sign_hi * 3600:
            # Sign oluşuyor: pencerenin ilk ve son kapanışını sakla (kendi bar dilimimizden).
            window = bars[max(0, ci - 40):ci]
            sb = [b for b in window if int(b[0] // 86400) == day
                  and sign_lo * 3600 <= int(b[0] % 86400) < sign_hi * 3600]
            if sb:
                LS_SIGN[key] = (sb[0][1], sb[-1][4])   # (açılış, kapanış)
            return None
        if ent_lo * 3600 <= sec_of_day < ent_hi * 3600:
            if LS_STATE.get((sym, day, "entered")):
                return None
            sig = LS_SIGN.get(key)
            if not sig or sig[1] <= 0 or sig[0] <= 0:
                return None
            up = sig[1] > sig[0]
            key2 = (sym, day, "BUY" if up else "SELL")
            if LB_STATE.get(key2):
                return None
            LB_STATE[key2] = True
            LS_STATE[(sym, day, "entered")] = True
            ap = float(tech.get("atr") or 0.0)
            if ap <= 0 or pip_size <= 0:
                return None
            return {"action": "BUY" if up else "SELL",
                    "exits": {"sl_pips": round(TUN_LS_SL_ATR * ap / pip_size, 1), "tp_pips": 0.0},
                    "time_stop_bars": int(TUN_LS_HOLD_H * 12)}
        return None

    # ==== 2026-10-08 Dalga-2 adayları ====

    if TUN_ENTRY_MODE == "eurusd_tod":
        # EURUSD saat-günü sezonsallığı (Breedon-Ranaldo): para birimi KENDİ seansında değer
        # kaybeder → EUR saatlerinde (07-11 UTC) SHORT, USD saatlerinde (12-16 UTC) LONG.
        # Günde 1 yön; kanıtlanmış TEK net-pozitif intraday FX ailesi. Yalnız EURUSD.
        if sym != "EURUSD":
            return None
        lh = _parse_hour_span(TUN_TOD_LONG_HOURS)
        sh = _parse_hour_span(TUN_TOD_SHORT_HOURS)
        day = int(ts // 86400)
        if lh[0] <= hour < lh[1]:
            action, key_h = "BUY", lh[0]
        elif sh[0] <= hour < sh[1]:
            action, key_h = "SELL", sh[0]
        else:
            return None
        key = (sym, day, key_h)
        if LB_STATE.get(key):
            return None
        LB_STATE[key] = True
        # SL: giriş saat-penceresinin tipik aralığı ~1.5×ATR; TP trend-penceresi sonuna kadar koşar
        ap = float(tech.get("atr") or 0.0)
        if ap <= 0 or pip_size <= 0:
            return None
        return {"action": action,
                "exits": {"sl_pips": round(1.5 * ap / pip_size, 1),
                          "tp_pips": round(3.0 * ap / pip_size, 1)}}

    if TUN_ENTRY_MODE == "orb_filtered":
        # Filtreli seans-open ORB: seans açılışında (London 07 / NY 13 UTC) ilk 15 dk kutu;
        # OR/ADR(14) ∈ [LO,HI] (dar=gürültü, geniş=tükenmiş) ve ADR tabanı; kırılım tüm-gövde
        # kapanışla; gün-trend onayı (H1 EMA200 yok ise 20-bar kapanış eğimi); tek işlem/seans;
        # time-exit (TUN_ORB15_MAX_HOLD_H) trailing/BE YOK (araştırma: range-expansion'da zararlı).
        ap = float(tech.get("atr") or 0.0)
        if ap <= 0 or pip_size <= 0:
            return None
        day = int(ts // 86400)
        minute_of_day = int(ts % 86400)
        sess_ok = False
        box = []
        for s_h in [int(x) for x in TUN_ORB15_SESSIONS.split(",") if x.strip()]:
            box_start = s_h * 3600
            box_end = box_start + TUN_ORB15_BOX_MIN * 60
            if box_start <= minute_of_day < box_end:
                sess_ok = True                       # kutu oluşuyor: bu barda giriş yok
            elif box_end <= minute_of_day < box_start + 4 * 3600:
                pass                                 # tetik penceresi adayı
        if sess_ok:
            return None
        # Kutu barlarını topla (aktif seans açılışlarından biri)
        for s_h in [int(x) for x in TUN_ORB15_SESSIONS.split(",") if x.strip()]:
            box_start = s_h * 3600
            box_end = box_start + TUN_ORB15_BOX_MIN * 60
            if box_end <= minute_of_day < box_start + 4 * 3600:
                seg = [b for b in bars[max(0, ci - 60):ci]
                       if int(b[0] // 86400) == day and box_start <= int(b[0] % 86400) < box_end]
                if len(seg) >= 2:
                    box = seg
                    break
        if not box:
            return None
        box_hi = max(b[2] for b in box)
        box_lo = min(b[3] for b in box)
        box_h = box_hi - box_lo
        if box_h <= 0:
            return None
        # ADR(14) = son 14 günün ortalama gün-içi aralığı (fiyat cinsinden)
        adr = _adr_pips(bars, ci, 14)
        if adr is None or adr / pip_size < TUN_ORB15_MIN_ADR_PIPS:
            return None
        or_frac = box_h / adr
        if or_frac < TUN_ORB15_OR_ADR_LO or or_frac > TUN_ORB15_OR_ADR_HI:
            return None
        c = bars[ci - 1][4]
        o = bars[ci - 1][1]
        body_ok_up = c > box_hi and c > o
        body_ok_dn = c < box_lo and c < o
        # gün-trend onayı: 20-bar kapanış eğimi
        trend = _slope_sign([b[4] for b in bars[max(0, ci - 20):ci]])
        if body_ok_up and trend >= 0:
            action = "BUY"
        elif body_ok_dn and trend <= 0:
            action = "SELL"
        else:
            return None
        key = (sym, day, int(minute_of_day // 3600))
        if LB_STATE.get(key):
            return None
        LB_STATE[key] = True
        sl_pips = box_h / pip_size
        return {"action": action,
                "exits": {"sl_pips": round(sl_pips, 1), "tp_pips": round(1.5 * sl_pips, 1)},
                "time_stop_bars": int(TUN_ORB15_MAX_HOLD_H * 12)}

    if TUN_ENTRY_MODE == "squeeze_exp":
        # 15m sıkışma-armed genişleme barı: kutu 15m'de sıkışma (ATR% ve BBW alt persentil),
        # 5m'de genişleme barı (önceki bar aralığının dışına kapanış + gövde üst/alt 1/3'te),
        # yön HTF trendinden (varsa) yoksa bar yönünden. Asla sıkışmadan yön tahmin edilmez.
        if ci < 60:
            return None
        ap = float(tech.get("atr") or 0.0)
        if ap <= 0 or pip_size <= 0:
            return None
        atr_s = _mini_atr_series(bars, 14)
        cur_atr = atr_s[ci - 1]
        seg_atr = [x for x in atr_s[max(0, ci - 200):ci] if x > 0]
        if len(seg_atr) < 50 or cur_atr <= 0:
            return None
        atr_pct_rank = 100.0 * sum(1 for x in seg_atr if x <= cur_atr) / len(seg_atr)
        if atr_pct_rank > TUN_SQX_COMP_PCT:
            return None
        bw = _BB_BW_CACHE.get(sym)
        if bw is None or len(bw) < ci:
            bw = _bb_bandwidth_series([b[4] for b in bars], 20, 2.0)
            _BB_BW_CACHE[sym] = bw
        seg_bw = [x for x in bw[max(0, ci - 125):ci] if x > 0]
        if len(seg_bw) < 50:
            return None
        cur_bw = bw[ci - 1]
        if cur_bw <= 0:
            return None
        bw_rank = 100.0 * sum(1 for x in seg_bw if x <= cur_bw) / len(seg_bw)
        if bw_rank > TUN_SQX_COMP_PCT:
            return None
        pb = bars[ci - 2]
        c = bars[ci - 1][4]
        o = bars[ci - 1][1]
        h = bars[ci - 1][2]
        l = bars[ci - 1][3]
        rng = h - l
        if rng <= 0:
            return None
        if TUN_SQX_HTF_TREND:
            h1s = _HTF_EMA_STATE.get(sym, {}).get(int(ts // 3600), 0)
        else:
            h1s = 0
        up = c > pb[2] and (c - l) / rng >= 0.66 and (h1s >= 0 or h1s == 0)
        dn = c < pb[3] and (h - c) / rng >= 0.66 and (h1s <= 0 or h1s == 0)
        if up:
            action = "BUY"
        elif dn:
            action = "SELL"
        else:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= 2:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        return {"action": action,
                "exits": {"sl_pips": round(1.5 * ap / pip_size, 1),
                          "tp_pips": round(3.0 * ap / pip_size, 1)}}

    if TUN_ENTRY_MODE == "reopen_fade":
        # Günlük reopen gap-fade (Tolusic): broker günü ilk saatinde fiyat önceki kapanıştan
        # ort. ~4.8 pip açılır; ≥min gap ise fade; 1 saat tut. Spread filtreli (rollover cezası).
        # Yalnız broker-günü ilk saatinde (00:00 UTC civarı) ve yalnız spread normal iken.
        day = int(ts // 86400)
        minute_of_day = int(ts % 86400)
        if minute_of_day >= TUN_REOPEN_LOOKBACK_MIN * 60:
            return None
        prev = bars[max(0, ci - 30):ci - 1]
        if len(prev) < 3:
            return None
        prior_close = prev[-1][4]
        c = bars[ci - 1][4]
        gap_pips = (c - prior_close) / pip_size
        if abs(gap_pips) < TUN_REOPEN_MIN_GAP_PIPS:
            return None
        spreads = [CATEGORY_SPREAD_PIPS.get("major", 1.2)]
        if sym in SPREAD_PROFILE:
            spreads = [SPREAD_PROFILE[sym]]
        if spreads[0] > TUN_REOPEN_SPREAD_MULT * 1.2:
            return None
        key = (sym, day, 0)
        if LB_STATE.get(key):
            return None
        LB_STATE[key] = True
        ap = float(tech.get("atr") or 0.0)
        if ap <= 0:
            return None
        action = "SELL" if gap_pips > 0 else "BUY"
        return {"action": action,
                "exits": {"sl_pips": round(1.2 * ap / pip_size, 1),
                          "tp_pips": round(1.2 * ap / pip_size, 1)},
                "time_stop_bars": 12}

    if TUN_ENTRY_MODE == "tokyo_fix":
        # Tokyo 09:55 JST fix (00:55 UTC): USDJPY'de düzenli USD-alım dengesizliği → fix öncesi
        # short, sonrası long (long-then-short, ~1.8 bp). Yalnız USDJPY; gotobi/ay-sonu opsiyonel.
        if sym != TUN_TFIX_SYM:
            return None
        day = int(ts // 86400)
        minute_of_day = int(ts % 86400)
        fix_min = 55  # 00:55 UTC
        pre_lo, pre_hi = (fix_min - TUN_TFIX_WINDOW_MIN) * 60, fix_min * 60
        post_lo, post_hi = fix_min * 60, (fix_min + TUN_TFIX_WINDOW_MIN) * 60
        if TUN_TFIX_GOTOBI_ONLY:
            dom = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).day
            if dom % 5 != 0 and dom < 27:
                return None
        ap = float(tech.get("atr") or 0.0)
        if ap <= 0 or pip_size <= 0:
            return None
        if pre_lo <= minute_of_day < pre_hi:
            action, phase = "SELL", "pre"
        elif post_lo <= minute_of_day < post_hi:
            action, phase = "BUY", "post"
        else:
            return None
        key = (sym, day, phase)
        if LB_STATE.get(key):
            return None
        LB_STATE[key] = True
        return {"action": action,
                "exits": {"sl_pips": round(1.0 * ap / pip_size, 1),
                          "tp_pips": round(1.5 * ap / pip_size, 1)},
                "time_stop_bars": TUN_TFIX_WINDOW_MIN}

    if TUN_ENTRY_MODE == "supertrend_rsi":
        # goose AI strateji #3 (2026-10-08 kural seti, birebir):
        #   1) Yön: ST(10,3) kapanmış barda up/down  2) EMA200 tarafı  3) ADX>25 (önerilen)
        #   4) LONG: RSI 50 altına sarkıp 40-50 bandına girdikten sonra 50 üstüne kapanışla döner
        #      SHORT ayna: RSI 50 üstüne çıkıp 50-60 bandına sarkar, 50 altına kapanışla iner
        #   5) SL = 1.5×ATR(14); TP = 2.0×ATR(14) (0 = TP'siz + --st-flip-exit ST çevirince çık)
        if ci < 210:
            return None
        closes_s = [b[4] for b in bars[:ci]]
        st_dirs = _SR_ST_CACHE.get(sym)
        if st_dirs is None or len(st_dirs) < ci + 1:
            st_dirs = _st_dir_series(bars, 10, 3.0)
            _SR_ST_CACHE[sym] = st_dirs
        st_now = st_dirs[ci - 1]
        if st_now == 0:
            return None
        rsi_s = _sr_rsi14_series(closes_s, sym)
        r_now = rsi_s[ci - 1]
        r_prev = rsi_s[ci - 2] if ci >= 2 and rsi_s[ci - 2] is not None else None
        if r_now is None:
            return None
        atr_s = _sr_atr14_series(bars, sym)
        ap = atr_s[ci - 1]
        if ap <= 0 or pip_size <= 0:
            return None
        ema200_s = _sr_ema200_series(closes_s, sym)
        e200 = ema200_s[ci - 1]
        c = bars[ci - 1][4]
        if TUN_SRP_EMA200 and e200 > 0:
            if st_now > 0 and c <= e200:
                return None
            if st_now < 0 and c >= e200:
                return None
        if TUN_SRP_ADX_MIN > 0:
            adx = float(tech.get("adx") or 0.0)
            if adx < TUN_SRP_ADX_MIN:
                return None
        # Pullback durumu: son 6 bar içinde RSI trend-yönü bandına sarkmış olmalı
        # (LONG: 40-50; SHORT: 50-60) ve bu barda 50'yi trend yönünde kapanışla geçmeli.
        lookback = rsi_s[max(0, ci - 6):ci - 1]
        past_vals = [x for x in lookback if x is not None]
        if st_now > 0:
            if not any(x < 50.0 for x in past_vals):
                return None
            if TUN_SRP_RSI_LO > 0 and past_vals and all(x < TUN_SRP_RSI_LO for x in past_vals):
                return None  # 40 bandını tamamen kırdı → trend bozulmuş sayılır
            if r_prev is not None and r_prev >= 50.0:
                return None  # zaten 50 üstündeydi → yeni dönüş yok
            if r_now <= 50.0:
                return None  # 50 üstüne kapanış onayı yok
            action = "BUY"
        else:
            if not any(x > 50.0 for x in past_vals):
                return None
            if past_vals and all(x > 100.0 - TUN_SRP_RSI_LO for x in past_vals):
                return None
            if r_prev is not None and r_prev <= 50.0:
                return None
            if r_now >= 50.0:
                return None
            action = "SELL"
        if TUN_SRP_MAX_PER_DAY > 0:
            day = int(ts // 86400)
            key = (sym, day, action)
            if MODE_DAY_STATE.get(key, 0) >= TUN_SRP_MAX_PER_DAY:
                return None
            MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        return {"action": action,
                "exits": {"sl_pips": round(TUN_SRP_SL_ATR * ap / pip_size, 1),
                          "tp_pips": round(TUN_SRP_TP_ATR * ap / pip_size, 1)}}

    if TUN_ENTRY_MODE == "bb_bandwalk":
        # goose AI strateji #4 (2026-10-08 kural seti, re-entry versiyonu):
        #   Walk tespiti: son N barda ≥K kez bant teması VE kapanışlar SMA20'nin trend tarafında
        #   ADX>25 + EMA200 tarafı; BBW son 100 barın alt %40'ı = squeeze → giriş yok
        #   Re-entry: band dışına kapanış (1) → band içine geri giriş (2) → tekrar band
        #   tarafında kapanış → giriş. Spike-eleme şartı spec'in %60 sahte kırılım filtresi.
        #   SL = max(1.5×ATR, swing low − 0.5×ATR); TP yok → çıkış: orta-bant altı kapanış
        #   veya karşı banda dokunuş (manage_book'ta TUN_BBW_EXIT_* bayraklarıyla).
        period = 20
        if ci < max(period + 5, 210):
            return None
        closes_s = [b[4] for b in bars[:ci]]
        bw = _BB_BW_CACHE.get(sym)
        if bw is None or len(bw) < ci:
            bw = _bb_bandwidth_series(closes_s, period, 2.0)
            _BB_BW_CACHE[sym] = bw
        cur_bw = bw[ci - 1]
        if cur_bw <= 0:
            return None
        if TUN_BBW_SQZ_PCT > 0:
            seg_bw = [x for x in bw[max(0, ci - 100):ci] if x > 0]
            if len(seg_bw) < 50:
                return None
            # Sıkışma: state makinesini de sıfırla (squeeze'da kırılım sayılmaz — spec)
            if 100.0 * sum(1 for x in seg_bw if x <= cur_bw) / len(seg_bw) < TUN_BBW_SQZ_PCT:
                BBW_STATE[(sym, 1)] = 0
                BBW_STATE[(sym, -1)] = 0
                return None
        # BB(20, 2.0) seviyeleri — kayan pencere (yalnız son bar; cache'li seriden değil)
        win = closes_s[-period:]
        m = sum(win) / period
        sd = (sum((x - m) ** 2 for x in win) / period) ** 0.5
        up = m + 2.0 * sd
        lo = m - 2.0 * sd
        c = bars[ci - 1][4]
        # Re-entry durum makinesi: walk şartından BAĞIMSIZ ilerler (band-dışı kapanış walk
        # penceresi bozulsa bile kaydedilir — yalnız SON onay barda walk hâlâ istenir).
        last_n = bars[max(0, ci - TUN_BBW_WALK_N):ci]
        up_touches = sum(1 for b in last_n if b[2] >= up)
        dn_touches = sum(1 for b in last_n if b[3] <= lo)
        walk_up = up_touches >= TUN_BBW_WALK_TOUCH and all(b[4] > m for b in last_n)
        walk_dn = dn_touches >= TUN_BBW_WALK_TOUCH and all(b[4] < m for b in last_n)
        chosen = None
        for d in (1, -1):
            state = BBW_STATE.get((sym, d), 0)
            if d == 1:
                out_close = c > up
                back_in = c <= up
                re_touch = c > m
                walk_now = walk_up
            else:
                out_close = c < lo
                back_in = c >= lo
                re_touch = c < m
                walk_now = walk_dn
            if state == 0:
                if out_close:
                    BBW_STATE[(sym, d)] = 1   # band dışına kapanış kaydedildi
            elif state == 1:
                if out_close:
                    pass                       # hâlâ dışarıda — bekle (state 1 kalır)
                elif back_in:
                    BBW_STATE[(sym, d)] = 2    # band içine geri giriş (spike eleme)
            elif state == 2:
                if out_close:
                    BBW_STATE[(sym, d)] = 1    # tekrar dışarı çıktı — zincir başa dönmez, state 1
                elif re_touch and walk_now:
                    chosen = d                 # tekrar bant tarafında kapanış + walk aktif → giriş
                    BBW_STATE[(sym, d)] = 0
            if chosen is not None:
                break
        if chosen is None:
            return None
        action = "BUY" if chosen == 1 else "SELL"
        if TUN_BBW_ADX_MIN > 0:
            adx = float(tech.get("adx") or 0.0)
            if adx < TUN_BBW_ADX_MIN:
                return None
        ema200_s = _sr_ema200_series(closes_s, sym)
        e200 = ema200_s[ci - 1]
        if TUN_BBW_EMA200 and e200 > 0:
            if action == "BUY" and c <= e200:
                return None
            if action == "SELL" and c >= e200:
                return None
        atr_s = _sr_atr14_series(bars, sym)
        ap = atr_s[ci - 1]
        if ap <= 0 or pip_size <= 0:
            return None
        day = int(ts // 86400)
        key = (sym, day, action)
        if MODE_DAY_STATE.get(key, 0) >= 2:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
        # SL: swing low − 0.5×ATR, min 1.5×ATR mesafe (spec)
        swing_low = min(b[3] for b in bars[max(0, ci - 10):ci])
        swing_high = max(b[2] for b in bars[max(0, ci - 10):ci])
        if action == "BUY":
            sl_dist = max(TUN_BBW_SL_ATR * ap, c - (swing_low - 0.5 * ap))
        else:
            sl_dist = max(TUN_BBW_SL_ATR * ap, (swing_high + 0.5 * ap) - c)
        return {"action": action,
                "exits": {"sl_pips": round(sl_dist / pip_size, 1),
                          "tp_pips": round(TUN_BBW_TP_ATR * ap / pip_size, 1)}}

    return None


# ---------------------------------------------------------------------------
# 2026-10-12 ÇOKLU-KOL (canlı-parite) yardımcıları
# ---------------------------------------------------------------------------
# Canlı motor her sembolde birden çok bağımsız kolu işletir; her kol kendi saf giriş
# fonksiyonuyla (forex.py: s3_pullback_entry / ema_adx_pullback_entry /
# london_breakout_entry / donchian_adx_entry) aday üretir. Replay tek-değerli
# --entry-mode ile bunu temsil edemiyordu. Aşağıdaki fonksiyonlar aynı kuralları
# replay'in bar dilimleri üzerinde birebir uygular ve AYNI aday sözlüğü biçimini döner.
_ARM_ST_CACHE: Dict[str, list] = {}
_ARM_S3_DAY: Dict[tuple, int] = {}
_ARM_LB_BOX: Dict[tuple, tuple] = {}      # (sym, day) -> (box_hi, box_lo)


def _arm_s3_candidate(sym, ts, bars, ci, tech, pip_size, tf) -> Optional[Dict[str, Any]]:
    """S3 (Supertrend+RSI pullback) kolu — canlı `s3_pullback_entry` ile birebir.

    Canlıda 5m ve 15m ayrı kaynak olarak koşar; replay çözünürlüğü tek TF olduğu için
    tf parametresi yalnız çıkış setini (5m=TP'siz, 15m=TP var) belirler.
    """
    atr_price = float(tech.get("atr") or 0.0)
    if ci < 210 or atr_price <= 0 or pip_size <= 0:
        return None
    st_dirs = _ARM_ST_CACHE.get(sym)
    if st_dirs is None or len(st_dirs) < ci + 1:
        st_dirs = _st_dir_series(bars, 10, 3.0)
        _ARM_ST_CACHE[sym] = st_dirs
    st_now = st_dirs[ci - 1]
    if st_now == 0:
        return None
    rsi_s = _sr_rsi14_series([b[4] for b in bars[:ci]], sym)
    r_now = rsi_s[ci - 1]
    r_prev = rsi_s[ci - 2] if ci >= 2 and rsi_s[ci - 2] is not None else None
    if r_now is None:
        return None
    e200 = _sr_ema200_series([b[4] for b in bars[:ci]], sym)[ci - 1]
    c = bars[ci - 1][4]
    if TUN_SRP_EMA200 and e200 > 0:
        if st_now > 0 and c <= e200:
            return None
        if st_now < 0 and c >= e200:
            return None
    if TUN_SRP_ADX_MIN > 0 and float(tech.get("adx") or 0.0) < TUN_SRP_ADX_MIN:
        return None
    past_vals = [x for x in rsi_s[max(0, ci - 6):ci - 1] if x is not None]
    if st_now > 0:
        if not any(x < 50.0 for x in past_vals):
            return None
        if TUN_SRP_RSI_LO > 0 and past_vals and all(x < TUN_SRP_RSI_LO for x in past_vals):
            return None
        if r_prev is not None and r_prev >= 50.0:
            return None
        if r_now <= 50.0:
            return None
        action = "BUY"
    else:
        if not any(x > 50.0 for x in past_vals):
            return None
        if past_vals and all(x > 100.0 - TUN_SRP_RSI_LO for x in past_vals):
            return None
        if r_prev is not None and r_prev <= 50.0:
            return None
        if r_now >= 50.0:
            return None
        action = "SELL"
    if TUN_SRP_MAX_PER_DAY > 0:
        key = (sym, tf, int(ts // 86400), action)
        if _ARM_S3_DAY.get(key, 0) >= TUN_SRP_MAX_PER_DAY:
            return None
        _ARM_S3_DAY[key] = _ARM_S3_DAY.get(key, 0) + 1
    return {"action": action, "entry_source": f"s3_{tf}", "arm": f"s3_{tf}",
            "exits": {"sl_pips": round(TUN_SRP_SL_ATR * atr_price / pip_size, 1),
                      "tp_pips": round(TUN_SRP_TP_ATR * atr_price / pip_size, 1)}}


def _arm_eap_candidate(sym, ts, bars, ci, tech, pip_size) -> Optional[Dict[str, Any]]:
    """EMA+ADX geri-çekilme (M5) kolu — canlı `ema_adx_pullback_entry` ile birebir."""
    atr_price = float(tech.get("atr") or 0.0)
    e8, e21, e50 = (float(tech.get(k) or 0.0) for k in ("ema8", "ema21", "ema50"))
    if atr_price <= 0 or e8 <= 0 or e21 <= 0 or e50 <= 0 or pip_size <= 0:
        return None
    if float(tech.get("adx") or 0.0) < TUN_EAP_ADX_MIN:
        return None
    b = bars[ci - 1]
    o, h, l, c = b[1], b[2], b[3], b[4]
    if not ((l <= e21 <= h) or (abs(c - e21) <= TUN_EAP_TOUCH_ATR * atr_price)):
        return None
    if e8 > e21 > e50 and c > e21 and c > o:
        action = "BUY"
    elif e8 < e21 < e50 and c < e21 and c < o:
        action = "SELL"
    else:
        return None
    if sym in ("NAS100", "US30", "USTEC"):
        if float(tech.get("adx") or 0.0) < 28.0:
            return None
        hma_vals = _HMA_CACHE.get(sym)
        if hma_vals and ci - 1 < len(hma_vals) and ci - 2 >= 0:
            hma_now = hma_vals[ci - 1]
            hma_prev = hma_vals[ci - 2]
            hma_slope = hma_now - hma_prev
            if action == "BUY" and (c < hma_now or hma_slope < 0):
                return None
            if action == "SELL" and (c > hma_now or hma_slope > 0):
                return None
    key = (sym, int(ts // 86400), action)
    if TUN_EAP_MAX_PER_DAY > 0:
        if MODE_DAY_STATE.get(key, 0) >= TUN_EAP_MAX_PER_DAY:
            return None
        MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
    return {"action": action, "entry_source": "ema_adx_pullback", "arm": "ema_adx_pullback",
            "exits": {"sl_pips": round(TUN_EAP_SL_ATR * atr_price / pip_size, 1),
                      "tp_pips": round(TUN_EAP_TP_ATR * atr_price / pip_size, 1)}}


def _arm_lb_candidate(sym, ts, bars, ci, tech, pip_size) -> Optional[Dict[str, Any]]:
    """London Breakout kolu — canlı `london_breakout_entry` ile birebir (Asya kutusu)."""
    hour = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).hour
    if hour < TUN_LB_BOX_END_H or hour >= TUN_LB_ENTRY_END_H:
        return None
    day = int(ts // 86400)
    window = bars[max(0, ci - 300):ci]
    box = [b for b in window if int(b[0] // 86400) == day
           and int((b[0] % 86400) // 3600) < TUN_LB_BOX_END_H]
    if len(box) < 6:
        return None
    box_hi = max(b[2] for b in box)
    box_lo = min(b[3] for b in box)
    atr_price = float(tech.get("atr") or 0.0)
    if TUN_LB_MIN_BOX_ATR > 0 and atr_price > 0 and (box_hi - box_lo) < TUN_LB_MIN_BOX_ATR * atr_price:
        return None
    c = bars[ci - 1][4]
    box_h = box_hi - box_lo
    if box_h <= 0 or pip_size <= 0:
        return None
    if c > box_hi:
        action = "BUY"
    elif c < box_lo:
        action = "SELL"
    else:
        return None
    key = (sym, day, action)
    if LB_STATE.get(key):
        return None
    LB_STATE[key] = True
    sl_pips = round((box_h * TUN_LB_SL_BOX_FRAC) / pip_size, 1)
    return {"action": action, "entry_source": "london_breakout", "arm": "london_breakout",
            "exits": {"sl_pips": sl_pips, "tp_pips": round(sl_pips * TUN_LB_TP_R, 1)}}


def _arm_donchian_candidate(sym, ts, bars, ci, tech, pip_size) -> Optional[Dict[str, Any]]:
    """Donchian(20) orta-hat çaprazı + ADX kolu — canlı `donchian_adx_entry` ile birebir."""
    hour = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).hour
    is_jpy = "JPY" in sym.upper()
    if not ((0 <= hour < 16) if is_jpy else (7 <= hour < 16)):
        return None
    adx = float(tech.get("adx") or 0.0)
    if adx < TUN_DA_ADX_MIN:
        return None
    atr_price = float(tech.get("atr") or 0.0)
    if atr_price <= 0 or pip_size <= 0:
        return None
    n = TUN_DA_DONCH
    window = bars[max(0, ci - (n + 1)):ci]
    if len(window) < n:
        return None
    hi_n = max(b[2] for b in window[:-1])
    lo_n = min(b[3] for b in window[:-1])
    mid = (hi_n + lo_n) / 2.0
    c = bars[ci - 1][4]
    prev_c = bars[ci - 2][4]
    prev_mid = ((max(b[2] for b in window[:-2]) + min(b[3] for b in window[:-2])) / 2.0
                if len(window) > 2 else mid)
    if prev_c <= prev_mid and c > mid:
        action = "BUY"
    elif prev_c >= prev_mid and c < mid:
        action = "SELL"
    else:
        return None
    if is_jpy:
        aroon_vals = _AROON_CACHE.get(sym)
        if aroon_vals and ci - 1 < len(aroon_vals):
            aroon_osc = aroon_vals[ci - 1]
            if action == "BUY" and aroon_osc < 20.0:
                return None
            if action == "SELL" and aroon_osc > -20.0:
                return None
    key = (sym, int(ts // 86400), action)
    if TUN_DA_MAX_PER_DAY > 0 and MODE_DAY_STATE.get(key, 0) >= TUN_DA_MAX_PER_DAY:
        return None
    MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
    return {"action": action, "entry_source": "donchian", "arm": "donchian_adx",
            "exits": {"sl_pips": round(TUN_DA_SL_ATR * atr_price / pip_size, 1),
                      "tp_pips": round(TUN_DA_TP_ATR * atr_price / pip_size, 1)}}


def _arm_squeeze_kc_candidate(sym, ts, bars, ci, tech, pip_size) -> Optional[Dict[str, Any]]:
    """Keltner/TTM squeeze kırılım kolu (John Carter) — `squeeze_kc` giriş modunun aynası.

    Canlıya ALINMADI; "--combined ile mevcut defteri düşürüyor mu" testi için kol olarak
    koşar. Mantık `TUN_ENTRY_MODE == "squeeze_kc"` dalıyla BİREBİR aynıdır (BB⊂KC sıkışma
    bırakışı + bant-dışı kapanış + momentum teyidi; SL = |kapanış − KC orta|, TP = R×SL).
    """
    period = TUN_SQZ_KC_PERIOD
    if ci < period + 30:
        return None
    ser = _SQZ_KC_CACHE.get(sym)
    if ser is None or len(ser.get("bb_up", [])) != len(bars):
        ser = _squeeze_kc_series(bars, period, TUN_SQZ_KC_BB_MULT, TUN_SQZ_KC_MULT)
        _SQZ_KC_CACHE[sym] = ser
    j = ci - 1
    bb_u, bb_l = ser["bb_up"][j], ser["bb_lo"][j]
    kc_u, kc_l = ser["kc_up"][j], ser["kc_lo"][j]
    if bb_u <= 0 or bb_l <= 0:
        return None
    jp = ci - 2
    squeezed_prev = (ser["bb_up"][jp] < ser["kc_up"][jp]) and (ser["bb_lo"][jp] > ser["kc_lo"][jp])
    released = (bb_u >= kc_u) or (bb_l <= kc_l)
    if not (squeezed_prev and released):
        return None
    c = bars[j][4]
    mom = ser["mom"][j]
    if c >= bb_u and mom >= TUN_SQZ_KC_MOM_MIN:
        action = "BUY"
    elif c <= bb_l and mom <= -TUN_SQZ_KC_MOM_MIN:
        action = "SELL"
    else:
        return None
    key = (sym, int(ts // 86400), action)
    if TUN_DA_MAX_PER_DAY > 0 and MODE_DAY_STATE.get(key, 0) >= TUN_DA_MAX_PER_DAY:
        return None
    MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
    sl_pips = round(abs(c - ser["kc_mid"][j]) / pip_size, 1) if pip_size > 0 else 0.0
    if sl_pips <= 0:
        ex = _mode_atr_exits()
        if ex is None:
            return None
        return {"action": action, "entry_source": "squeeze_kc", "arm": "squeeze_kc", "exits": ex}
    return {"action": action, "entry_source": "squeeze_kc", "arm": "squeeze_kc",
            "exits": {"sl_pips": sl_pips, "tp_pips": round(TUN_SQZ_KC_TP_R * sl_pips, 1)}}


def _arm_fvg_candidate(sym, ts, bars, ci, tech, pip_size) -> Optional[Dict[str, Any]]:
    """FVG Imbalance Pullback kolu — canlı `fvg_pullback_entry` ile birebir."""
    if ci < 12 or pip_size <= 0:
        return None
    window = bars[max(0, ci - 20):ci]
    if len(window) < 10:
        return None
    dict_bars = [{"time": int(b[0]), "open": b[1], "high": b[2], "low": b[3], "close": b[4]} for b in window]
    last_b = dict_bars[-1]
    dec = forex.fvg_pullback_entry(
        bars=dict_bars,
        current_price=float(last_b["close"]),
        current_low=float(last_b["low"]),
        current_high=float(last_b["high"]),
        lookback_bars=8,
    )
    if not dec:
        return None
    action = dec["action"]
    # HTF 15M ve SuperTrend yönüyle uyum kontrolü (boğa tuzağı / ters yön FVG engeli)
    st_dir = int(tech.get("supertrend_dir", 0))
    htf_trend = str(tech.get("htf_trend", "NEUTRAL"))
    if action == "BUY" and (st_dir < 0 or htf_trend == "BEARISH"):
        return None
    if action == "SELL" and (st_dir > 0 or htf_trend == "BULLISH"):
        return None
    if "JPY" in sym.upper():
        aroon_vals = _AROON_CACHE.get(sym)
        if aroon_vals and ci - 1 < len(aroon_vals):
            aroon_osc = aroon_vals[ci - 1]
            if action == "BUY" and aroon_osc < 20.0:
                return None
            if action == "SELL" and aroon_osc > -20.0:
                return None
    key = (sym, "fvg", int(ts // 86400), action)
    if MODE_DAY_STATE.get(key, 0) >= 3:
        return None
    MODE_DAY_STATE[key] = MODE_DAY_STATE.get(key, 0) + 1
    atr_pips = float(tech.get("atr", 0.0)) / pip_size if pip_size > 0 else 15.0
    spec = forex.get_symbol_trading_specs(sym, atr_pips=atr_pips)
    sl_pips = round(max(float(spec["sl_pips"]), atr_pips * 1.5), 1)
    tp_pips = round(sl_pips * 1.8, 1)
    return {"action": action, "entry_source": "fvg_pullback", "arm": "fvg_pullback",
            "exits": {"sl_pips": sl_pips, "tp_pips": tp_pips}}


def _combined_arm_candidates(sym, ts, bars, ci, tech, pip_size) -> List[Dict[str, Any]]:
    """`--combined`: bu sembol+bar için TÜM aktif kolların adaylarını üretir.

    Yalnız canlı AYARLARINDA (--arm-symbols) tanımlı sembollerde koşar; klasik radar
    kolu dışarıda/her zaman açık kalır. Döner: aday sözlükleri listesi (boş olabilir).
    """
    if not TUN_ARM_SYMBOLS:
        return []
    u = sym.upper()
    out: List[Dict[str, Any]] = []
    # SIRA = canlı forex.py döngüsü (bkz. ARM_KEYS notu): donchian → s3_5m → s3_15m →
    # fvg_pullback → ema_adx_pullback → london_breakout → squeeze_kc. Sonra gelen kol, aynı sembolde
    # öncekinin adayını yerinden eder (canlı `candidates = [...] + [yeni]` paritesi).
    if u in TUN_ARM_SYMBOLS.get("donchian_adx", set()):
        cd = _arm_donchian_candidate(sym, ts, bars, ci, tech, pip_size)
        if cd:
            out.append(cd)
    if u in TUN_ARM_SYMBOLS.get("s3_5m", set()):
        cd = _arm_s3_candidate(sym, ts, bars, ci, tech, pip_size, "5m")
        if cd:
            out.append(cd)
    if u in TUN_ARM_SYMBOLS.get("s3_15m", set()):
        cd = _arm_s3_candidate(sym, ts, bars, ci, tech, pip_size, "15m")
        if cd:
            out.append(cd)
    if u in TUN_ARM_SYMBOLS.get("fvg_pullback", set()):
        cd = _arm_fvg_candidate(sym, ts, bars, ci, tech, pip_size)
        if cd:
            out.append(cd)
    if u in TUN_ARM_SYMBOLS.get("ema_adx_pullback", set()):
        cd = _arm_eap_candidate(sym, ts, bars, ci, tech, pip_size)
        if cd:
            out.append(cd)
    if u in TUN_ARM_SYMBOLS.get("london_breakout", set()):
        cd = _arm_lb_candidate(sym, ts, bars, ci, tech, pip_size)
        if cd:
            out.append(cd)
    if u in TUN_ARM_SYMBOLS.get("squeeze_kc", set()):
        cd = _arm_squeeze_kc_candidate(sym, ts, bars, ci, tech, pip_size)
        if cd:
            out.append(cd)
    # Sıra garantisi: ARM_KEYS ile birebir aynı olmalı (tek doğruluk kaynağı).
    assert [c["arm"] for c in out] == sorted([c["arm"] for c in out],
                                             key=lambda a: ARM_KEYS.index(a)), \
        f"kol sırası canlıdan saptı: {[c['arm'] for c in out]}"
    return out


# 2026-10-06 kademeli alım + sepet kapatma (DCA) — kullanıcı önerisi:
# Zarardaki işlemde fiyat, giriş-SL mesafesinin TUN_DCA_DIST_FRAC oranına gelince
# TUN_DCA_LOT_MULT× lot katman açılır (ops. S/R+Fibo seviye onayıyla). Katman sonrası
# bireysel TP silahsızlaşır; sepet bar-kapanış toplam P/L'siyle yönetilir:
#   ≥ TP_USD → BASKET_TP (hepsi kapanır) | ≤ -SL_USD → BASKET_SL (hepsi kapanır)
#   ≥ BUFFER_USD → sepet BE kilidi; armed iken ≤ 0.2×BUFFER → BASKET_BE (zararsız çıkış)
TUN_DCA = False
TUN_DCA_DIST_FRAC = 0.5     # katman tetiği: giriş-SL mesafesinin bu oranında (0.5 = yarı)
TUN_DCA_LOT_MULT = 2.0      # katman lotu = ilk pozisyon lotu × bu çarpan
TUN_DCA_TP_USD = 4.0        # sepet TP hedefi ($)
TUN_DCA_SL_USD = 10.0       # sepet SL limiti ($)
TUN_DCA_BUFFER_USD = 1.0    # sepet BE kilidi tamponu ($)
TUN_DCA_LEVEL_CHECK = False # katman tetiğinde S/R+Fibo seviye onayı
TUN_DCA_LEVEL_TOL_ATR = 0.25  # seviye onayı toleransı (× ATR, fiyat cinsi)
TUN_DCA_MAX_LAYERS = 1      # pozisyon başına en fazla katman sayısı (lead hariç)
TUN_DCA_DIST_STEP = 0.0     # her katmanda tetiğin derinleşmesi (× sl0; tetikler frac, frac+step, frac+2×step...)


# ---------------------------------------------------------------------------
# Veri çekme
# ---------------------------------------------------------------------------
FETCH_INTERVAL = "5m"       # main() --interval ile override edilir (5m / 15m zaman-dilimi merdiveni)


def fetch_candles(yf_sym: str, days: int) -> Optional[List[Tuple]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?interval={FETCH_INTERVAL}&range={days}d"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            result = data["chart"]["result"][0]
            quote = result["indicators"]["quote"][0]
            ts = result.get("timestamp", [])
            o, h, l, c = quote.get("open", []), quote.get("high", []), quote.get("low", []), quote.get("close", [])
            bars = []
            for i in range(min(len(ts), len(c))):
                if None in (o[i], h[i], l[i], c[i]):
                    continue
                bars.append((float(ts[i]), float(o[i]), float(h[i]), float(l[i]), float(c[i])))
            return bars
    except Exception as exc:
        print(f"[VERI HATASI] {yf_sym}: {exc}")
        return None


# ---------------------------------------------------------------------------
# PostgreSQL kaynağı (2026-10-14) — MT5 köprüsünden gelen mumlar
# ---------------------------------------------------------------------------
# Kullanıcı talebi: "testlerde cache yazmaya uğraşma; MT5 köprüsünden local
# Postgres'e çek, oradan test et". JSON önbelleği (`forex_replay_data_*.json`)
# elle tazelenmesi gereken ve pencere dışıysa SESSİZCE 0 işlem dönen bir dosyaydı.
# `historical_candles` tablosu ise köprüden sürekli beslenir (source:
# `mt5_icmarkets_tick` / `*_5m_downsampled`) ve 5m/15m/30m/1h tutar.
def _db_url() -> str:
    """DATABASE_URL: ortam değişkeni → backend/.env → boş."""
    u = (os.environ.get("DATABASE_URL") or "").strip()
    if u:
        return u
    envp = os.path.join(ROOT, "backend", ".env")
    try:
        with open(envp, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("DATABASE_URL="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def fetch_candles_from_db(interval: str = "5m", symbols: Optional[set] = None) -> Dict[str, List[Tuple]]:
    """`historical_candles`'tan mumları okur; JSON önbelleğiyle AYNI biçim döner.

    Dönüş: {symbol: [(ts_sn, o, h, l, c), ...]} — ts SANİYE (JSON önbelleğiyle aynı),
    DB'de open_time MİLİSANİYE olduğu için 1000'e bölünür.
    `symbols` verilirse yalnız o semboller okunur (2026-10-28: 1m tabloda 42M kripto
    satırı var; tüm tabloyu yüklemek sembol başına test için imkânsız).
    """
    url = _db_url()
    if not url:
        print("[VERI] DATABASE_URL yok (ortam + backend/.env) — DB kaynağı atlandı")
        return {}
    try:
        import psycopg
    except ImportError:
        print("[VERI] psycopg kurulu değil — DB kaynağı atlandı")
        return {}
    q = ("SELECT symbol, open_time, open, high, low, close FROM historical_candles "
         "WHERE timeframe = %s ORDER BY symbol, open_time")
    params: tuple = (interval,)
    if symbols:
        q = ("SELECT symbol, open_time, open, high, low, close FROM historical_candles "
             "WHERE timeframe = %s AND symbol = ANY(%s) ORDER BY symbol, open_time")
        params = (interval, sorted({str(s).upper() for s in symbols}))
    out: Dict[str, List[Tuple]] = {}
    try:
        with psycopg.connect(url, connect_timeout=10) as conn:
            for sym, ot, o, h, l, c in conn.execute(q, params).fetchall():
                if None in (o, h, l, c):
                    continue
                out.setdefault(sym, []).append(
                    (float(ot) / 1000.0, float(o), float(h), float(l), float(c)))
    except Exception as exc:
        print(f"[VERI HATASI] PostgreSQL ({interval}): {exc}")
        return {}
    if out:
        n = sum(len(v) for v in out.values())
        span = (min(v[0][0] for v in out.values()), max(v[-1][0] for v in out.values()))
        fmt = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")
        print(f"[VERI] PostgreSQL historical_candles: {len(out)} sembol | {n} bar | "
              f"span ~{(span[1] - span[0]) / 86400.0:.1f} gün ({fmt(span[0])} → {fmt(span[1])}) | "
              f"timeframe={interval} | kaynak: MT5 köprüsü")
    return out


def fetch_all(days: int) -> Dict[str, List[Tuple]]:
    data: Dict[str, List[Tuple]] = {}
    jobs = dict(forex.YAHOO_SYMBOL_MAP)
    jobs.update(REPLAY_EXTRA_YF)  # krosçarlar (replay-only)
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        futs = {ex.submit(fetch_candles, yf, days): fx for fx, yf in jobs.items()}
        for fut in concurrent.futures.as_completed(futs, timeout=180):
            fx = futs[fut]
            try:
                bars = fut.result()
                if bars and len(bars) >= 300:
                    data[fx] = bars
                else:
                    print(f"[UYARI] {fx}: yetersiz bar ({len(bars) if bars else 0}) — atlandı")
            except Exception:
                pass
    return data


def _compute_pip_val_overrides(data: Dict[str, List[Tuple]]) -> Dict[str, float]:
    """Compatibility for older wrappers. Replay engines now value each entry."""
    return {}


def _entry_pip_value(data, symbol, bar_ts, pip_size, default):
    """Convert a standard lot using the latest FX close known at bar open."""
    quote = symbol[3:]
    if symbol[:3] not in {"USD", "JPY", "CHF", "CAD", "EUR", "GBP", "AUD", "NZD"} or quote not in {
        "USD", "JPY", "CHF", "CAD", "EUR", "GBP", "AUD", "NZD",
    } or quote == "USD":
        return default
    interval_seconds = int(FETCH_INTERVAL[:-1]) * {"m": 60, "h": 3600, "d": 86400}[FETCH_INTERVAL[-1]]
    latest = None
    for ref, inverse in ((f"{quote}USD", False), (f"USD{quote}", True)):
        bars = data.get(ref, [])
        idx = _bar_index_at_or_before(bars, bar_ts - interval_seconds)
        while idx is not None and idx >= 0:
            ts, _, _, _, close = bars[idx][:5]
            if math.isfinite(close) and close > 0:
                if latest is None or ts > latest[0]:
                    latest = (ts, 1 / close if inverse else close)
                break
            idx -= 1
    return 100_000 * pip_size * latest[1] if latest else None


def _utc_bar_source(bars, source, offset_hours, option):
    if offset_hours is None:
        raise SystemExit(f"[VERI] {source}: kaynak saat farkını {option} ile belirtin (UTC için 0).")
    if not math.isfinite(offset_hours) or abs(offset_hours) >= 24:
        raise SystemExit(f"[VERI] {source}: geçersiz saat farkı: {offset_hours}")
    shift = offset_hours * 3600
    return [(float(bar[0]) - shift, *bar[1:]) for bar in bars]


# ---------------------------------------------------------------------------
# Simülasyon pozisyonu ve çıkış motoru
# ---------------------------------------------------------------------------
@dataclass
class SimPos:
    symbol: str
    direction: str
    lots: float
    entry_price: float
    sl_price: float
    tp_price: float
    pip_size: float
    pip_val: float
    digits: int
    opened_bar: int
    fill_adjust: float = 0.0
    be_locked: bool = False
    partial_taken: bool = False
    partial_target_pips: float = 0.0
    partial_realized_usd: float = 0.0
    trail_active: bool = False
    entry_atr_pips: float = 0.0
    s3_signal_atr_pips: float = 0.0
    mfe_pips: float = 0.0
    sl0_pips: float = 0.0        # girişteki SL genişliği (pip) — BE R-tabanı için
    slip_pips: float = 0.0       # --slip-pips: her bacakta aleyhe kayma (pip) — maliyet stresi
    layer: int = 0              # 0 = ilk pozisyon, 1.. = DCA katmanı
    dca_group: bool = False     # sepet yönetimi altında (TP/BE/trail bireysel çalışmaz)
    basket_armed: bool = False  # lead'te: sepet P/L tamponu geçti (BE kilidi arm)
    no_fixed_tp: bool = False   # sabit TP yok (tp_pips<=0) — çıkış chandelier trailing'e bırakılır
    time_stop_bars: int = 0     # >0: bu bar sayısı dolunca zorla kapat (Dalga-2 ORB/reopen/fix)
    cost_pips: float = 0.0      # maliyet duyarlı çıkış motoru için spread+komisyon
    entry_source: str = "classic"
    entry_ts: float = 0.0
    regime: str = ""


class Book:
    def __init__(self, name: str):
        self.name = name
        self.balance = BALANCE
        self.realized = 0.0
        self.positions: List[SimPos] = []
        self.closed: List[Dict] = []
        self.per_symbol: Dict[str, Dict[str, float]] = {}


def be_headroom_pips(symbol: str) -> float:
    s = symbol.upper()
    if "XAU" in s or "GOLD" in s:
        return 4.0
    if "BTC" in s:
        return 25.0
    return TUN_HEADROOM_FOREX


def size_lots(symbol: str, sl_pips: float, pip_val: float) -> float:
    risk_pct = forex.get_symbol_risk_pct(symbol)
    risk_usd = BALANCE * (risk_pct / 100.0)
    s = symbol.upper()
    is_fx = len(s) == 6 and s[:3].isalpha() and s[3:].isalpha()
    is_cross = is_fx and ("USD" not in s)
    if is_cross:
        # Cross FX (EURAUD, EURCAD, GBPAUD vb.) - risk bütçesi $20 ile sınırlandırılır
        risk_usd = min(risk_usd, 20.0)
    raw = risk_usd / (sl_pips * pip_val) if sl_pips > 0 else 0.01
    if "NAS" in s or "USTEC" in s or "US30" in s or "SPX" in s:
        return round(max(0.10, min(round(raw * 10) / 10, 2.0)), 2)
    if "OIL" in s or "WTI" in s:
        return round(max(0.50, min(raw, 2.0)), 2)
    if "XAU" in s or "GOLD" in s:
        return round(max(0.01, min(raw, 5.0)), 2)
    if "BTC" in s or "ETH" in s:
        return round(max(0.01, min(raw, 2.0)), 2)
    return round(max(0.01, min(raw, 5.0)), 2)


def compute_cost_aware_levels(cand: Dict, base_sl: float, base_tp: float) -> Tuple[float, float, float]:
    sym = cand["symbol"]
    is_fx = len(sym) == 6 and sym[:3].isalpha() and sym[3:].isalpha()
    pip_val = cand.get("pip_val", 10.0)
    comm_p = (7.0 / pip_val) if (is_fx and pip_val > 0) else 0.0
    tot_cost = cand.get("spread_pips", 2.0) + comm_p
    atr_p = cand.get("atr_pips") or base_sl
    mult = TUN_CRYPTO_SL_MULT if (TUN_CRYPTO_SL_MULT > 0 and ("BTC" in sym or "ETH" in sym)) else 1.8
    cost_floor = tot_cost * 4.0
    vol_floor = atr_p * mult
    sl_p = round(max(base_sl, vol_floor, cost_floor), 1)
    tp_p = round(sl_p * 1.8, 1)
    part_p = round(sl_p * 1.0, 1)  # TP1 tam 1.0R (Kısmi kâr / nefes alanı garantisi)
    return sl_p, tp_p, part_p


_BREAK_CACHE: Dict[tuple, Dict[str, int]] = {}


def _break_gate_state(sym: str, bars: List[tuple], ci: int, *,
                      window: int = 300, recompute: int = 12) -> Optional[int]:
    """Son yapı kırılmasının MUTLAK bar indeksi (yalnız `ci`'ye kadarki veri).

    LOOK-AHEAD YOK: kesit `bars[:ci+1]` ile sınırlıdır; PELT her 12 barda bir
    yeniden koşar (her barda koşmak O(n²) olurdu). Bar sayısı yetmezse ``None``.
    `ruptures` yoksa sessizce ``None`` → kapı devre dışı (fail-open).
    """
    if ci is None or ci < 60 or not bars:
        return None
    try:
        from app import regime_break
    except Exception:  # noqa: BLE001
        return None
    bucket = int(ci) // max(1, int(recompute))
    key = (sym, bucket)
    hit = _BREAK_CACHE.get(key)
    if hit is not None:
        return hit.get("last")
    closes = []
    for b in bars[: int(ci) + 1]:
        try:
            closes.append(float(b[4]))
        except (IndexError, TypeError, ValueError):
            continue
    if len(closes) < 60:
        _BREAK_CACHE[key] = {"last": -1}
        return None
    seg = closes[-int(window):]
    offset = len(closes) - len(seg)
    breaks = regime_break.detect_breaks(seg)
    last = (offset + breaks[-1]) if breaks else -1
    _BREAK_CACHE[key] = {"last": int(last)}
    return int(last) if last >= 0 else None


def open_position(cand: Dict, sl_pips: float, tp_pips: float, partial_pips: float, idx: int) -> Optional[SimPos]:
    sym = cand["symbol"]
    half_spread = cand["spread_pips"] * cand["pip_size"] / 2.0
    mid = cand["price"]
    no_fixed_tp = tp_pips <= 0
    # tp_pips<=0: sabit TP yok — çıkış motorda chandelier trailing'e bırakılır. tp_price'a
    # ulaşılamayacak uzak bir seviye yazılır (manage_position TP silahını no_fixed_tp ile kapatır).
    tp_eff = tp_pips if not no_fixed_tp else 100000.0
    if cand["action"] == "BUY":
        entry = round(mid + half_spread, cand["digits"])
        sl = round(entry - sl_pips * cand["pip_size"], cand["digits"])
        tp = round(entry + tp_eff * cand["pip_size"], cand["digits"])
    else:
        entry = round(mid - half_spread, cand["digits"])
        sl = round(entry + sl_pips * cand["pip_size"], cand["digits"])
        tp = round(entry - tp_eff * cand["pip_size"], cand["digits"])
    # Maliyet stresi (--slip-pips): giriş bacağı da aleyhe kayar. SL/TP girişe göre
    # hesaplandığı için seviyeler korunur; yalnız gerçekleşen PnL 2×slip kadar erir.
    if TUN_SLIP_PIPS > 0:
        entry = (round(entry + TUN_SLIP_PIPS * cand["pip_size"], cand["digits"]) if cand["action"] == "BUY"
                 else round(entry - TUN_SLIP_PIPS * cand["pip_size"], cand["digits"]))
    risk_mult = float(cand.get("risk_mult", 1.0) or 1.0)
    risk_usd = BALANCE * (forex.get_symbol_risk_pct(sym) / 100.0) * risk_mult
    if cand.get("max_risk_usd") is not None and float(cand["max_risk_usd"]) > 0:
        risk_usd = min(risk_usd, float(cand["max_risk_usd"]))
    btc_cap = sym == "BTCUSD" and cand.get("btc_budget_factor") is not None
    if btc_cap:
        risk_usd *= cand["btc_budget_factor"]
    lots = size_lots(sym, sl_pips, cand["pip_val"])
    if risk_mult != 1.0 or cand.get("max_risk_usd") is not None:
        raw_capped = risk_usd / (sl_pips * cand["pip_val"]) if (sl_pips > 0 and cand["pip_val"] > 0) else 0.01
        lots = min(lots, round(max(0.01, raw_capped), 2))
    # Canlı motorla aynı risk normalizasyonu (tek kaynak: forex.apply_risk_normalization)
    lots, risk_skip = forex.apply_risk_normalization(sym, lots, sl_pips, cand["pip_val"], risk_usd)
    if risk_skip:
        return None
    if cand.get("adx_halflot") and TUN_ADX_HALFLOT > 0:
        lots = max(0.01, round(lots * TUN_ADX_HALFLOT, 2))  # düşük kalite sinyal → küçültülmüş lot (A/B/C lite)
    if cand.get("score_halflot"):
        lots = max(0.01, round(lots * TUN_SCORE_HALF_MULT, 2))  # düşük radar skorlu sinyal → küçültülmüş lot (skor-bazlı A/B/C lite)
    is_fx = len(sym) == 6 and sym[:3].isalpha() and sym[3:].isalpha()
    if btc_cap:
        from backend.app.market_regime import cap_btc_lots
        lots = cap_btc_lots(lots, sl_pips, cand["pip_val"], risk_usd)
        if lots <= 0:
            return None
    comm_p = (7.0 / cand["pip_val"]) if (is_fx and cand["pip_val"] > 0) else 0.0
    cost_p = cand["spread_pips"] + comm_p
    return SimPos(
        symbol=sym, direction=cand["action"], lots=lots,
        entry_price=entry, sl_price=sl, tp_price=tp, pip_size=cand["pip_size"],
        pip_val=cand["pip_val"], digits=cand["digits"], opened_bar=idx,
        partial_target_pips=partial_pips, fill_adjust=half_spread,
        slip_pips=TUN_SLIP_PIPS, cost_pips=cost_p,
        entry_atr_pips=cand.get("atr_pips", 0.0), no_fixed_tp=no_fixed_tp,
        s3_signal_atr_pips=cand.get("s3_signal_atr_pips", 0.0),
        sl0_pips=float(sl_pips),
        time_stop_bars=int(cand.get("time_stop_bars", 0) or 0),
        entry_source=str(cand.get("entry_source") or "classic"),
        entry_ts=float(cand.get("entry_ts") or 0.0),
        regime=str(cand.get("regime") or ""),
    )


def _apply_tp_ratchet(pos: SimPos, close_px: float, eff_trail_pips: float, trail_mult: float) -> None:
    """TP-RATCHET (look-ahead YOK): bar KAPANIŞINA göre TP'yi yukarı kaydır.

    TP silinmez; trailing yükseldikçe hedef de yükselir → kâr geri verilmez ama trend
    koşusu da kesilmez (fiyat hedefe GERİ dönerse kapanır). Değer bu barın kapanışından
    türetilir; etkisi SONRAKİ bardaki TP tetiklemesinde görülür (trailing ile aynı model;
    aynı barın high/low'una karşı uygulanmaz → look-ahead yok).
    """
    if not TUN_TP_RATCHET or pos.dca_group or pos.no_fixed_tp or pos.tp_price >= 90000.0:
        return
    if not (pos.be_locked and pos.trail_active):
        return
    dist = eff_trail_pips * trail_mult * pos.pip_size
    if TUN_TP_RATCHET_GAP_ATR > 0 and pos.entry_atr_pips > 0:
        dist += TUN_TP_RATCHET_GAP_ATR * pos.entry_atr_pips * pos.pip_size
    if pos.direction == "BUY":
        cand = round(close_px + dist, pos.digits)
        if cand > pos.tp_price:
            pos.tp_price = cand
    else:
        cand = round(close_px - dist, pos.digits)
        if cand < pos.tp_price:
            pos.tp_price = cand


def manage_position(pos: SimPos, bar: Tuple, eff_trail_pips: float, eff_be_pips: float,
                    chandelier_mult: float = 0.0, tp_mode: str = "tp",
                    min_be_pips: float = 0.0, dca_mode: bool = False,
                    adx_now: float = 0.0, trail_mult: float = 1.0) -> Optional[Tuple[str, float, float]]:
    """Bir bar'da pozisyonu yönetir. Dönüş: (reason, exit_price, partial_realized) veya None.

    Sıra (muhafazakâr): SL önce → BE kilidi → kısmi kâr → trailing → TP.
    Kısmi kâr gerçekleşmesi pozisyona yazılır; balance'a close_position'da eklenir.
    tp_mode: "no_tp_on_trail" → trailing aktiflenince TP emri çekilir (kazananı koştur);
             "no_tp" → TP hiç yok. Aktifleşen barın kendisinde TP hâlâ geçerlidir
             (canlıda TP broker tarafında bekleyen emirdir; MODIFY_SLTP ancak sonraki
             tick'te etkili olur — muhafazakâr model: bar-başı trail bayrağına bakılır).
    min_be_pips: BE kilidinin EN ERKEN tetiklenme tabanı (pip) — volatilite-adaptif BE
             için kullanılır (0 = kapalı; $1 dolar kuralı yine kendi eşikte çalışır).
    dca_mode: pozisyon DCA sepet yönetiminde (manage_dca_groups) — bireysel BE/kısmi/
             trail/TP atlanır, yalnız SL çalışır; sepet eşikleri grup yöneticisinde.
    adx_now: bu barın ADX(14) değeri (0 = veri yok; ADX-rejimli trailing bu durumda nötr).
    trail_mult: ADX rejiminden türeyen trailing mesafe çarpanı (1.0 = nötr/spec).
    (TP-ratchet bu fonksiyonda DEĞİL, manage_book'ta bar kapanışında uygulanır — look-ahead yok.)
    """
    ts, o, h, l, c = bar
    pip = pos.pip_size
    direction = pos.direction
    entry = pos.entry_price
    trail_pre = pos.trail_active  # bar-başı değer — TP silahı bu bar için buna bakar

    # (1) SL önce (muhafazakâr) — çıkışta spread maliyeti uygulanır
    if direction == "BUY" and l <= pos.sl_price:
        reason = "BE" if (pos.be_locked and pos.sl_price >= entry) else "SL"
        return (reason, round(pos.sl_price - pos.fill_adjust, pos.digits), 0.0)
    if direction == "SELL" and h >= pos.sl_price:
        reason = "BE" if (pos.be_locked and pos.sl_price <= entry) else "SL"
        return (reason, round(pos.sl_price + pos.fill_adjust, pos.digits), 0.0)

    ext = h if direction == "BUY" else l
    pnl_extreme_pips = (ext - entry) / pip if direction == "BUY" else (entry - ext) / pip
    pips_for_1usd = max(0.5, round(1.0 / max(0.0001, pos.lots * pos.pip_val), 1))
    headroom = be_headroom_pips(pos.symbol)

    # Dolar-kuralı BE parametreleri (XAUUSD özel testleri; diğer semboller canlıyla aynı)
    is_gold_pos = "XAU" in pos.symbol.upper() or "GOLD" in pos.symbol.upper()
    if is_gold_pos and TUN_BE_PIP_FIXED_GOLD > 0:
        pips_be = TUN_BE_PIP_FIXED_GOLD          # lot-bağımsız sabit pip tetiği
    elif is_gold_pos:
        pips_be = max(0.5, round(TUN_BE_USD_GOLD / max(0.0001, pos.lots * pos.pip_val), 1))
    else:
        pips_be = pips_for_1usd
    # Tetik esigi (kilit tabanindan AYRI): FX'te canli varsayilan $1 + headroom.
    # --be-usd-fx 0 verilirse dolar-kurali BE tamamen kapanir (yalniz pip-kurali/trailing).
    if is_gold_pos:
        be_trigger_pips = pips_be
    elif TUN_BE_USD_FX > 0:
        be_trigger_pips = max(0.5, round(TUN_BE_USD_FX / max(0.0001, pos.lots * pos.pip_val), 1))
    else:
        be_trigger_pips = float("inf")
    lock_ratio = TUN_BE_RATIO_GOLD if is_gold_pos else 0.40

    # MFE takibi (girişten beri en iyi fiyat, pip) — chandelier trailing için
    if pos.mfe_pips < pnl_extreme_pips:
        pos.mfe_pips = pnl_extreme_pips

    # (2) BE kilidi (Erken BE Tuzağı Engellendi: en az 1.0R / 1.2x ATR nefes alanı) — sepet üyesinde atlanır
    if TUN_COST_AWARE_EXITS and not TUN_NO_BE and not pos.be_locked and not dca_mode:
        be_r = TUN_COST_BE_R if TUN_COST_BE_R > 0 else 1.0
        min_be_trigger = max(pos.cost_pips * 3.0, pos.sl0_pips * be_r, pos.entry_atr_pips * 1.2, 5.0)
        if pnl_extreme_pips >= min_be_trigger:
            lock_p = pos.cost_pips + 1.0
            if direction == "BUY":
                cand_sl = round(entry + lock_p * pip, pos.digits)
                if cand_sl > pos.sl_price and cand_sl < ext:
                    pos.sl_price = cand_sl
                    pos.be_locked = True
            else:
                cand_sl = round(entry - lock_p * pip, pos.digits)
                if (pos.sl_price == 0 or cand_sl < pos.sl_price) and cand_sl > ext:
                    pos.sl_price = cand_sl
                    pos.be_locked = True
    elif not TUN_NO_BE and not pos.be_locked and not dca_mode:
        is_dollar_be = pnl_extreme_pips >= (be_trigger_pips + headroom)
        is_pip_be = eff_be_pips > 0 and pnl_extreme_pips >= eff_be_pips
        # 2026-10-14: AİLE-ÖZEL ATR TABANI — canlı `be_trigger_atr_mult_gold/crypto` ile aynı.
        # Tetik `fired` olsa bile bu tabanın ALTINDA kilitlenmez ("BTC ve XAU'da erken tetiklenmesin").
        _fam_mult = (
            TUN_BE_ATR_GOLD if is_gold_pos
            else (TUN_BE_ATR_CRYPTO if ("BTC" in pos.symbol.upper() or "ETH" in pos.symbol.upper()) else 0.0)
        )
        _fam_floor = (_fam_mult * pos.entry_atr_pips) if (_fam_mult > 0 and pos.entry_atr_pips > 0) else 0.0
        if TUN_BE_TRIGGER == "union":
            fired = is_dollar_be or is_pip_be
        else:
            # Bileşen tabanlar (canlı calculate_breakeven_target ile birebir):
            dollar_t = be_trigger_pips + headroom if be_trigger_pips < float("inf") else 0.0
            r_trig = pos.sl0_pips * 0.40 if pos.sl0_pips > 0 else 0.0
            atr_trig = pos.entry_atr_pips * TUN_BE_ATR_MULT if pos.entry_atr_pips > 0 else 0.0
            pip_t = eff_be_pips if eff_be_pips > 0 else 0.0
            if TUN_BE_TRIGGER == "max_r_atr":       # canlı tam formül
                min_trigger = max(dollar_t, r_trig, atr_trig, pip_t)
            elif TUN_BE_TRIGGER == "max_r":         # yalnız R tabanı eklenir
                min_trigger = max(dollar_t, r_trig, pip_t)
            elif TUN_BE_TRIGGER == "max_atr":       # yalnız ATR tabanı eklenir
                min_trigger = max(dollar_t, atr_trig, pip_t)
            elif TUN_BE_TRIGGER == "min_r_atr":     # EN İYİSİ: tabanlar ılımlı tutulur (0.4→0.25R, 0.5→0.35ATR)
                min_trigger = max(dollar_t, pos.sl0_pips * 0.25, pos.entry_atr_pips * 0.35, pip_t)
            elif TUN_BE_TRIGGER == "usd":           # YALNIZ $1 kuralı (R/ATR/eff_be tabanları zorunlu DEĞİL)
                min_trigger = dollar_t
            else:                                   # "dollar" — $1+hurdle VE eff_be (max)
                min_trigger = max(dollar_t, pip_t)
            fired = pnl_extreme_pips >= min_trigger
        if fired and _fam_floor > 0 and pnl_extreme_pips < _fam_floor:
            fired = False
        if fired and pnl_extreme_pips >= min_be_pips:
            locked = max(pips_be, round(pnl_extreme_pips * lock_ratio, 1))
            if direction == "BUY":
                cand = round(entry + locked * pip, pos.digits)
                if cand > pos.sl_price and cand < ext:
                    pos.sl_price = cand
                    pos.be_locked = True
            else:
                cand = round(entry - locked * pip, pos.digits)
                if (pos.sl_price == 0 or cand < pos.sl_price) and cand > ext:
                    pos.sl_price = cand
                    pos.be_locked = True

    # (3) Kısmi kâr (yalnızca NEW ve BE açıkken — TUN_NO_BE aktifken pozisyon bölünmez ve BE çekilmez, tam lot TP/Trailing'e koşar)
    if not TUN_NO_BE and pos.partial_target_pips > 0 and not pos.partial_taken and not dca_mode and pnl_extreme_pips >= pos.partial_target_pips:
        pos.partial_taken = True
        close_lots = round(pos.lots / 2.0, 2)
        if 0.01 <= close_lots < pos.lots:
            partial_realized = round(pos.partial_target_pips * close_lots * pos.pip_val, 2)
            pos.lots = round(pos.lots - close_lots, 2)
            pos.partial_realized_usd = round(pos.partial_realized_usd + partial_realized, 2)
            remaining_dpp = max(0.0001, pos.lots * pos.pip_val)
            lock_pips = (pos.cost_pips + 1.0) if TUN_COST_AWARE_EXITS else max(0.5, round(1.0 / remaining_dpp, 1))
            if direction == "BUY":
                lock_sl = round(entry + lock_pips * pip, pos.digits)
                if lock_sl > pos.sl_price:
                    pos.sl_price = lock_sl
            else:
                lock_sl = round(entry - lock_pips * pip, pos.digits)
                if lock_sl < pos.sl_price:
                    pos.sl_price = lock_sl
            pos.be_locked = True

    # (4) Trailing (BE sonrası veya BE kapalıyken otonom): chandelier veya R-adaptif MFE trail — sepet üyesinde atlanır
    _chand_indep_armed = (
        (TUN_CHAND_INDEP or TUN_NO_BE) and chandelier_mult > 0 and pos.entry_atr_pips > 0
        and pos.mfe_pips > chandelier_mult * pos.entry_atr_pips
    )
    _trail_no_be_armed = (TUN_NO_BE and eff_trail_pips > 0 and pos.mfe_pips > eff_trail_pips)
    if (pos.be_locked or _chand_indep_armed or _trail_no_be_armed) and not dca_mode:
        pips_1usd_now = max(0.5, round(1.0 / max(0.0001, pos.lots * pos.pip_val), 1))
        cost_lock_pips = (pos.cost_pips + 1.0) if TUN_COST_AWARE_EXITS else pips_1usd_now
        if chandelier_mult > 0 and pos.entry_atr_pips > 0:
            # Volatilite-adaptif: kâr tepesinden volatilite nefes payı kadar geri ver
            giveback = chandelier_mult * pos.entry_atr_pips
            cand_pips = pos.mfe_pips - giveback
            if direction == "BUY":
                cand = round(entry + cand_pips * pip, pos.digits)
                min_safe = round(entry + cost_lock_pips * pip, pos.digits)
                cand = max(cand, min_safe)
                if cand > pos.sl_price:
                    pos.sl_price = cand
                    pos.trail_active = True
            else:
                cand = round(entry - cand_pips * pip, pos.digits)
                min_safe = round(entry - cost_lock_pips * pip, pos.digits)
                cand = min(cand, min_safe)
                if pos.sl_price == 0 or cand < pos.sl_price:
                    pos.sl_price = cand
                    pos.trail_active = True
        elif eff_trail_pips > 0:
            trail_dist = eff_trail_pips * trail_mult * pip
            if direction == "BUY":
                cand = round(c - trail_dist, pos.digits)
                min_safe = round(entry + cost_lock_pips * pip, pos.digits)
                cand = max(cand, min_safe)
                if cand > pos.sl_price and cand > entry:
                    pos.sl_price = cand
                    pos.trail_active = True
            else:
                cand = round(c + trail_dist, pos.digits)
                min_safe = round(entry - cost_lock_pips * pip, pos.digits)
                cand = min(cand, min_safe)
                if (pos.sl_price == 0 or cand < pos.sl_price) and cand < entry:
                    pos.sl_price = cand
                    pos.trail_active = True

    # (5) TP — tp_mode'a göre silahlanır (bkz. docstring); sepet üyesinde TP manage_dca_groups'a aittir
    if dca_mode or pos.no_fixed_tp:
        tp_armed = False
    elif tp_mode == "no_tp" or (tp_mode == "no_tp_crypto" and ("BTC" in pos.symbol.upper() or "ETH" in pos.symbol.upper())):
        tp_armed = False
    elif tp_mode == "no_tp_on_trail":
        tp_armed = not trail_pre          # muhafazakâr: aktifleşen barda TP hâlâ geçerli
    elif tp_mode == "no_tp_on_trail_live":
        tp_armed = not pos.trail_active   # canlıya yakın: aktifleşen barda da TP çekilir
    else:
        tp_armed = True
    if tp_armed:
        if direction == "BUY" and h >= pos.tp_price:
            return ("TP", round(pos.tp_price - pos.fill_adjust, pos.digits), 0.0)
        if direction == "SELL" and l <= pos.tp_price:
            return ("TP", round(pos.tp_price + pos.fill_adjust, pos.digits), 0.0)
    return None


def _abstain_blocks(book: Book, sym: str) -> bool:
    """P2 KARAR ARALIĞI: sembolün kapanmış işlemlerinde isabet oranının %90 alt
    sınırı break-even'ın ALTINDA kalıyorsa yeni giriş YOK.

    NEDEN: tek sayı ("isabet %34") karar vermez; belirsizlik gerekir. Wilson alt
    sınırı break-even'ı aşmıyorsa "bu sembolde kenar KANITLANMADI" demektir.
    Veri `book.per_symbol` (her kapanışta güncellenir) → LOOK-AHEAD YOK.
    Isınma: `TUN_ABSTAIN_MIN_TRADES` altında kapı AÇIK bırakılır (yoksa hiç
    işlem açılmaz ve kanıt hiç birikmez).
    """
    st = (book.per_symbol or {}).get(sym)
    if not st:
        return False
    n = int(st.get("n", 0) or 0)
    if n < int(TUN_ABSTAIN_MIN_TRADES):
        return False
    wins = int(st.get("wins", 0) or 0)
    gw = float(st.get("gw", 0.0) or 0.0)
    gl = float(st.get("gl", 0.0) or 0.0)
    if gw + gl <= 0:
        return False
    break_even = gl / (gw + gl)
    try:
        from app.ml_probability import hit_rate_interval_wilson
        iv = hit_rate_interval_wilson([1] * wins + [0] * (n - wins), alpha=0.10)
    except Exception:  # noqa: BLE001 - ölçüm yoksa kapı devre dışı (fail-open)
        return False
    if iv is None:
        return False
    return bool(iv["lo"] < break_even)


def close_position(book: Book, pos: SimPos, reason: str, exit_price: float, closed_ts: float = 0.0) -> float:
    # Maliyet stresi (--slip-pips): HER BACAKTA aleyhe kayma. Giriş zaten kaymış girişte
    # uygulandı (bkz. open_position); burada yalnız ÇIKIŞ bacağı düşülür → gidiş-dönüş 2×.
    # Amaç: BE kârlarının (+$1-2) yürütme maliyetiyle ne zaman negatife döndüğünü ölçmek.
    if pos.slip_pips > 0:
        exit_price = (exit_price - pos.slip_pips * pos.pip_size if pos.direction == "BUY"
                      else exit_price + pos.slip_pips * pos.pip_size)
    if pos.direction == "BUY":
        pnl_pips = (exit_price - pos.entry_price) / pos.pip_size
    else:
        pnl_pips = (pos.entry_price - exit_price) / pos.pip_size
    pnl_usd = round(pnl_pips * pos.lots * pos.pip_val, 2)
    total = round(pnl_usd + pos.partial_realized_usd, 2)
    book.balance = round(book.balance + total, 2)
    book.realized = round(book.realized + total, 2)
    st = book.per_symbol.setdefault(pos.symbol, {"n": 0, "wins": 0, "pnl": 0.0, "gw": 0.0, "gl": 0.0})
    st["n"] = int(st["n"]) + 1
    st["pnl"] = round(st["pnl"] + total, 2)
    if total >= 0:
        st["wins"] = int(st["wins"]) + 1
        st["gw"] = round(float(st.get("gw", 0.0)) + total, 2)
    else:
        st["gl"] = round(float(st.get("gl", 0.0)) + abs(total), 2)
    book.closed.append({
        "symbol": pos.symbol, "direction": pos.direction, "lots": pos.lots,
        "pnl_usd": total, "reason": reason, "trail": pos.trail_active,
        "closed_ts": closed_ts, "opened_bar": pos.opened_bar,
        "entry_source": pos.entry_source,
        "entry_ts": pos.entry_ts, "regime": pos.regime,
    })
    return total


def float_pnl(pos: SimPos, mark: float) -> float:
    if pos.direction == "BUY":
        pnl_pips = (mark - pos.entry_price) / pos.pip_size
    else:
        pnl_pips = (pos.entry_price - mark) / pos.pip_size
    return pnl_pips * pos.lots * pos.pip_val


def _dca_level_ok(window: List[Tuple], trigger: float, atr_price: float, direction: str) -> bool:
    """Seviye onayı (kullanıcı önerisi): katman tetiğinin TUN_DCA_LEVEL_TOL_ATR×ATR komşuluğunda
    swing low/high veya Fibo 38.2/50/61.8 retrace seviyesi var mı? (son 96 bar ~8 saat pencere)"""
    tol = TUN_DCA_LEVEL_TOL_ATR * atr_price
    highs = [b[2] for b in window]
    lows = [b[3] for b in window]
    hi, lo = max(highs), min(lows)
    levels: List[float] = []
    if direction == "BUY":
        levels = [lo] + [lo + (hi - lo) * f for f in (0.382, 0.5, 0.618)]
        for i in range(2, len(window) - 2):
            if lows[i] <= min(lows[i - 2], lows[i - 1], lows[i + 1], lows[i + 2]):
                levels.append(lows[i])
    else:
        levels = [hi] + [hi - (hi - lo) * f for f in (0.382, 0.5, 0.618)]
        for i in range(2, len(window) - 2):
            if highs[i] >= max(highs[i - 2], highs[i - 1], highs[i + 1], highs[i + 2]):
                levels.append(highs[i])
    return min(abs(trigger - lv) for lv in levels) <= tol


def manage_dca_groups(book: Book, by_ts: Dict[str, Dict[float, Tuple]], ts: float,
                      data: Dict[str, List[Tuple]], cursors: Dict[str, int], idx: int) -> None:
    """Kademeli alım + sepet kapatma (DCA) — yalnız TUN_DCA açıkken NEW kitabında çalışır.

    Kullanıcı önerisi (2026-10-06): zarardaki işlemde fiyat, giriş-SL mesafesinin
    TUN_DCA_DIST_FRAC oranına gelince TUN_DCA_LOT_MULT× lot katman açılır; katman sonrası
    bireysel TP silahsızlaşır ve sepet bar-kapanış toplam P/L'siyle yönetilir:
      tot ≥ TP_USD        → BASKET_TP (tüm üyeler kapanır)
      tot ≤ -SL_USD       → BASKET_SL (tüm üyeler kapanır)
      tot ≥ BUFFER_USD    → sepet BE kilidi arm edilir
      armed iken tot ≤ 0.2×BUFFER → BASKET_BE (zararsız çıkış — BE kilidinin sepet karşılığı)
    Katman tetiği intra-bar (low/high), sepet eşikleri bar kapanışı — muhafazakâr model.
    """
    groups: Dict[Tuple[str, str], List[SimPos]] = {}
    for pos in book.positions:
        groups.setdefault((pos.symbol, pos.direction), []).append(pos)
    for (sym, direction), members in groups.items():
        lead = next((p for p in members if p.layer == 0), None)
        if lead is None:
            continue
        bar = by_ts[sym].get(ts)
        if bar is None:
            continue
        c = bar[4]
        mark = c

        def _exit_price(p: SimPos) -> float:
            return (mark - p.fill_adjust) if p.direction == "BUY" else (mark + p.fill_adjust)

        if len(members) > 1:
            tot_pnl = sum(float_pnl(p, _exit_price(p)) for p in members)
            closed = False
            if tot_pnl >= TUN_DCA_TP_USD:
                reason = "BASKET_TP"
            elif tot_pnl <= -TUN_DCA_SL_USD:
                reason = "BASKET_SL"
            elif not lead.basket_armed and tot_pnl >= TUN_DCA_BUFFER_USD:
                lead.basket_armed = True
                reason = None
            elif lead.basket_armed and tot_pnl <= 0.2 * TUN_DCA_BUFFER_USD:
                reason = "BASKET_BE"
            else:
                reason = None
            if reason:
                dead = {id(p) for p in members}
                for p in members:
                    close_position(book, p, reason, _exit_price(p), closed_ts=ts)
                book.positions = [p for p in book.positions if id(p) not in dead]
                closed = True
            if closed:
                continue

        # --- katman tetiği: BE kilitlenmemiş lead, katman hakkı kaldıysa ---
        # Tetik mesafesi katman sırasıyla derinleşir: frac, frac+step, frac+2×step...
        # (0.5/0.2 → %50, %70, %90 — hepsi SL'in içinde; SL ~1.0'da)
        layers_open = sum(1 for p in members if p.layer > 0)
        if layers_open >= TUN_DCA_MAX_LAYERS or lead.be_locked:
            continue
        sl0 = abs(lead.entry_price - lead.sl_price)
        if sl0 <= 0:
            continue
        dist_n = TUN_DCA_DIST_FRAC + layers_open * TUN_DCA_DIST_STEP
        if direction == "BUY":
            trigger = lead.entry_price - dist_n * sl0
            hit = bar[3] <= trigger
        else:
            trigger = lead.entry_price + dist_n * sl0
            hit = bar[2] >= trigger
        if not hit:
            continue
        if TUN_DCA_LEVEL_CHECK:
            window = data[sym][max(0, cursors[sym] - 96):cursors[sym]]
            atr_price = lead.entry_atr_pips * lead.pip_size
            if len(window) < 30 or atr_price <= 0 or not _dca_level_ok(window, trigger, atr_price, direction):
                continue
        lots = round(lead.lots * TUN_DCA_LOT_MULT, 2)
        if lots <= 0:
            continue
        entry = round(c + lead.fill_adjust, lead.digits) if direction == "BUY" else round(c - lead.fill_adjust, lead.digits)
        sl = lead.sl_price  # ortak SL: fiyat lead'in SL'ine değince tüm grup aynı barda birlikte kapanır
        pip_val = _entry_pip_value(data, sym, ts, lead.pip_size, lead.pip_val)
        if pip_val is None:
            continue
        book.positions.append(SimPos(
            symbol=sym, direction=direction, lots=lots, entry_price=entry, sl_price=sl,
            tp_price=0.0, pip_size=lead.pip_size, pip_val=pip_val, digits=lead.digits,
            opened_bar=idx, fill_adjust=lead.fill_adjust, entry_atr_pips=lead.entry_atr_pips,
            layer=layers_open + 1, dca_group=True,
        ))
        lead.dca_group = True


def manage_book(book: Book, by_ts: Dict[str, Dict[float, Tuple]], ts: float, chandelier_mult: float = 0.0,
                tp_mode: str = "tp", exit_maps: Optional[Dict[str, Any]] = None):
    still = []
    for pos in book.positions:
        bar = by_ts[pos.symbol].get(ts)
        if bar is None:
            still.append(pos)
            continue
        spec = forex.get_symbol_trading_specs(
            pos.symbol, base_be=BASE_BE_PIPS, base_trail=BASE_TRAIL_PIPS,
            atr_pips=(pos.entry_atr_pips if (TUN_SPEC_ATR and pos.entry_atr_pips > 0) else None))
        eff_trail = spec["trail_pips"]
        min_be = 0.0
        if TUN_GOLD_VOL_EXITS and ("XAU" in pos.symbol.upper() or "GOLD" in pos.symbol.upper()) and pos.entry_atr_pips > 0:
            # Volatilite-adaptif (giriş ATR'ine göre, işlem başına sabit):
            # trailing mesafesi ve BE tetik tabanı o işlemin volatilitesine ölçeklenir.
            eff_trail = max(TUN_VOL_TRAIL_FLOOR, TUN_VOL_TRAIL_MULT * pos.entry_atr_pips)
            min_be = TUN_VOL_BE_MULT * pos.entry_atr_pips
        # Zaman-dilimi merdiveni: bar boyu buyudukce ATR olcegi buyur; 5m icin kalibre edilmis
        # sabit BE/trail 15m'de ORANSAL olarak cok dar kalir. CLI ile ezilebilir.
        eff_be = TUN_BE_PIPS_OVERRIDE if TUN_BE_PIPS_OVERRIDE > 0 else spec["be_pips"]
        if TUN_TRAIL_PIPS_OVERRIDE > 0:
            eff_trail = TUN_TRAIL_PIPS_OVERRIDE
        # ADX-rejimli dinamik trailing (2026-10-09): rejim bar-bazlı ADX(14) ile; look-ahead YOK
        # (bar[0] anında bilinen ADX). ADX yoksa/0 ise çarpan nötr (1.0) → spec davranışı aynı.
        adx_now = 0.0
        trail_mult = 1.0
        if TUN_ADX_TRAIL and exit_maps:
            adx_series = exit_maps.get("adx", {}).get(pos.symbol)
            ts_idx = exit_maps["ts_idx"].get(pos.symbol, {})
            if adx_series is not None and bar[0] in ts_idx:
                adx_now = adx_series[ts_idx[bar[0]]]
                if adx_now > 0:
                    trail_mult = TUN_ADX_TREND_MULT if adx_now > TUN_ADX_TREND_LEVEL else TUN_ADX_CHOP_MULT
        res = manage_position(pos, bar, eff_trail, eff_be, chandelier_mult, tp_mode, min_be,
                              dca_mode=pos.dca_group, adx_now=adx_now, trail_mult=trail_mult)
        if res and res[0] in ("SL", "BE", "TP"):
            close_position(book, pos, res[0], res[1], closed_ts=ts)
            continue
        # TP-RATCHET (bar kapanışında uygulanır; look-ahead yok — bir sonraki barın TP'sini kaydırır)
        if TUN_TP_RATCHET:
            _apply_tp_ratchet(pos, bar[4], eff_trail, trail_mult)
        # Time-stop (Dalga-2): ORB/reopen/tokyo_fix modları — bar sayısı dolunca bar kapanışıyla kapat.
        # Araştırma: range-expansion'da zaman-çıkışı sabit-R/trailing'den iyi.
        if pos.time_stop_bars > 0:
            i = exit_maps["ts_idx"].get(pos.symbol, {}).get(bar[0]) if exit_maps else None
            if i is not None and i - pos.opened_bar >= pos.time_stop_bars:
                ex = (round(bar[4] - pos.fill_adjust, pos.digits) if pos.direction == "BUY"
                      else round(bar[4] + pos.fill_adjust, pos.digits))
                close_position(book, pos, "TIME", ex, closed_ts=ts)
                continue
        # (6) Erken momentum-dönüş tepkisi — SL/BE/trail/TP bu barda tetiklenmediyse:
        #     a) TUN_ST_FLIP_TIGHTEN > 0: kapatma, kâr varsa stopu bu pip mesafeye sıkılaştır
        #     b) aksi halde TUN_ST_FLIP_EXIT / TUN_EMA_FLIP_EXIT: bar kapanışında kapat (MOMFLIP)
        if TUN_ST_FLIP_TIGHTEN > 0 and _st_ema_against(pos, bar, exit_maps):
            c = bar[4]
            pnl_now = ((c - pos.entry_price) / pos.pip_size if pos.direction == "BUY"
                       else (pos.entry_price - c) / pos.pip_size)
            if pnl_now > 0:
                if pos.direction == "BUY":
                    cand = round(c - TUN_ST_FLIP_TIGHTEN * pos.pip_size, pos.digits)
                    if cand > pos.sl_price and cand > pos.entry_price:
                        pos.sl_price = cand
                        pos.trail_active = True
                else:
                    cand = round(c + TUN_ST_FLIP_TIGHTEN * pos.pip_size, pos.digits)
                    if (pos.sl_price == 0 or cand < pos.sl_price) and cand < pos.entry_price:
                        pos.sl_price = cand
                        pos.trail_active = True
            still.append(pos)
            continue
        flip = _momflip_exit(pos, bar, exit_maps)
        bw_exit = None
        if flip is None and TUN_ENTRY_MODE == "bb_bandwalk" and book.name == "NEW":
            # Strateji #4 çıkışları: güvenli çıkış = orta-bant altı/üstü kapanış (trend bozuldu);
            # karşı banda kapanış dokunuşu da çıkıştır. BB(20) seviyeleri bar kapanış penceresi
            # günceldir (bar zaten kapandı — look-ahead yok). ts_idx serisi üzerinden pencere.
            i_now = exit_maps["ts_idx"].get(pos.symbol, {}).get(bar[0]) if exit_maps else None
            closes_s = exit_maps.get("bb_closes", {}).get(pos.symbol) if exit_maps else None
            if i_now is not None and closes_s is not None and i_now >= 19:
                w = closes_s[i_now - 19:i_now + 1]
                if len(w) == 20:
                    m = sum(w) / 20.0
                    sd = (sum((x - m) ** 2 for x in w) / 20.0) ** 0.5
                    c = bar[4]
                    if pos.direction == "BUY":
                        if TUN_BBW_EXIT_MID and c < m:
                            bw_exit = ("BWMID", c)
                        elif TUN_BBW_EXIT_OPP_BAND and c <= m - 2.0 * sd:
                            bw_exit = ("BWOPP", c)
                    else:
                        if TUN_BBW_EXIT_MID and c > m:
                            bw_exit = ("BWMID", c)
                        elif TUN_BBW_EXIT_OPP_BAND and c >= m + 2.0 * sd:
                            bw_exit = ("BWOPP", c)
        if flip is not None:
            close_position(
                book, pos, flip[0], flip[1],
                closed_ts=ts + 300 if _s3_completion_exit(getattr(pos, "entry_source", None), getattr(pos, "symbol", "")) else ts,
            )
        elif bw_exit is not None:
            ex_px = (round(bw_exit[1] - pos.fill_adjust, pos.digits) if pos.direction == "BUY"
                     else round(bw_exit[1] + pos.fill_adjust, pos.digits))
            close_position(book, pos, bw_exit[0], ex_px, closed_ts=ts)
        elif (TUN_MODE_FLAT16 and TUN_ENTRY_MODE != "classic"
              and "XAU" not in pos.symbol.upper() and "BTC" not in pos.symbol.upper()
              and datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).hour == 16):
            # Araştırma ADAY 5: NY öğleden sonrası negatif → giriş-modu koşumlarında 16:00 UTC flat
            c = bar[4]
            exit_px = (round(c - pos.fill_adjust, pos.digits) if pos.direction == "BUY"
                       else round(c + pos.fill_adjust, pos.digits))
            close_position(book, pos, "SEANS16", exit_px, closed_ts=ts)
        else:
            still.append(pos)
    book.positions = still


# ---------------------------------------------------------------------------
# NASDAQ mini-motorları (ortalamaya dönüş felsefesi — ana motordan TAMAMEN bağımsız)
# ---------------------------------------------------------------------------
# RSI2  : Connors RSI(2) 5m uyarlaması — EMA200(5m) trend filtresiyle dipten alım / tepeden satım,
#         çıkış RSI(2)'nin eşik dönmesi + sert ATR stopu + gün sonu zorunlu kapanış.
# FADE  : seans-çapa fade (VWAP'ın hacimsiz kuzeni) — fiyat seans ortalamasından k×ATR sapınca
#         çapaya doğru ters işlem; hedef çapa (giriş anındaki çapa snapshotı), gün sonu kapanış.
MR_SYMBOLS = ("NAS100", "US30")
RSI2_ENABLED = False
RSI2_ENTRY = 10.0             # long tetiği RSI(2) ≤ bu (short için 100−eşik)
RSI2_EXIT = 65.0              # long çıkışı RSI(2) ≥ bu (short için 100−eşik)
RSI2_SL_ATR = 1.5             # sert stop: giriş ± 1.5×ATR(14, 5m)
FADE_ENABLED = False
FADE_K_ATR = 2.0              # seans ortalamasından k×ATR sapma → fade
FADE_SL_ATR = 1.5             # fade sert stopu
FADE_EARLY_ONLY = False       # yalnız ilk 2 saat (13:30-15:30 UTC) girişleri


_HMA_CACHE: Dict[str, List[float]] = {}
_AROON_CACHE: Dict[str, List[float]] = {}
_CHOP_CACHE: Dict[str, List[float]] = {}


def _compute_wma_series(arr: np.ndarray, period: int) -> np.ndarray:
    weights = np.arange(1, period + 1)
    denom = float(weights.sum())
    out = np.zeros(len(arr))
    for i in range(period - 1, len(arr)):
        out[i] = float(np.dot(arr[i - period + 1:i + 1], weights)) / denom
    return out


def _hma_series(closes: List[float], period: int = 21) -> List[float]:
    c = np.array(closes, dtype=float)
    p_half = max(2, int(period / 2))
    p_sqrt = max(2, int(np.sqrt(period)))
    wma_half = _compute_wma_series(c, p_half)
    wma_full = _compute_wma_series(c, period)
    diff = 2.0 * wma_half - wma_full
    return list(_compute_wma_series(diff, p_sqrt))


def _aroon_osc_series(bars: List[Tuple], period: int = 14) -> List[float]:
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    n = len(bars)
    out = [0.0] * n
    for i in range(period, n):
        h_seg = highs[i - period:i]
        l_seg = lows[i - period:i]
        up = (h_seg.index(max(h_seg)) + 1) / period * 100.0
        dn = (l_seg.index(min(l_seg)) + 1) / period * 100.0
        out[i] = round(up - dn, 1)
    return out


def _chop_series(bars: List[Tuple], period: int = 14) -> List[float]:
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    closes = [b[4] for b in bars]
    n = len(bars)
    if n < period + 1:
        return [50.0] * n
    tr = [highs[0] - lows[0]]
    for i in range(1, n):
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    chop = [50.0] * n
    log_p = np.log10(period)
    for i in range(period, n):
        sum_tr = sum(tr[i - period + 1:i + 1])
        max_h = max(highs[i - period + 1:i + 1])
        min_l = min(lows[i - period + 1:i + 1])
        range_hl = max_h - min_l
        if range_hl > 0 and sum_tr > 0:
            c_val = 100.0 * (np.log10(sum_tr / range_hl) / log_p)
            chop[i] = round(float(c_val), 1)
    return chop


def _ema_series(vals: List[float], period: int) -> List[float]:
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
    e = vals[0]
    for v in vals[1:]:
        e += k * (v - e)
        out.append(e)
    return out


def _wilder_series_local(values: List[float], period: int) -> List[float]:
    """Wilder smoothing (motorun technical_analysis._wilder_series'iyle birebir)."""
    if len(values) < period:
        return []
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append((out[-1] * (period - 1) + v) / period)
    return out


def _adx_series(bars: List[Tuple], period: int = 14) -> List[float]:
    """Bar-bazlı ADX(14) serisi (motorun technical_analysis._adx ile BİREBİR matematik).

    Look-ahead YOK: out[i] yalnız bars[0..i]'den türetilir (o barın kapanışında bilinen ADX).
    İlk 2·period−1 bar için ADX tanımsızdır (0.0 döner → ADX-rejimli trailing nötr kalır).
    """
    n = len(bars)
    out = [0.0] * n
    if n < period * 2 + 1:
        return out
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    closes = [b[4] for b in bars]
    tr, plus, minus = [], [], []
    for i in range(1, n):
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
        up, down = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    tr_w = _wilder_series_local(tr, period)
    plus_w = _wilder_series_local(plus, period)
    minus_w = _wilder_series_local(minus, period)
    if not tr_w:
        return out
    dx: List[float] = []
    for a, p, m in zip(tr_w, plus_w, minus_w):
        pdi = 100 * p / a if a else 0.0
        mdi = 100 * m / a if a else 0.0
        dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0)
    adx_w = _wilder_series_local(dx, period)
    # Hizalama: adx_w[k], (2·period−1+k). barın kapanışında bilinir → out[i] nokta-zaman ADX'i.
    offset = 2 * period - 1
    for k, val in enumerate(adx_w):
        bi = offset + k
        if bi < n:
            out[bi] = float(val)
    return out


def _st_dir_series(bars: List[Tuple], period: int = 10, mult: float = 3.0) -> List[int]:
    """forex._compute_supertrend ile BİREBİR ratchet matematiği, tüm seri yönleri.

    Look-ahead yok: i. barın yönü yalnız i ve öncesi barlardan türetilir.
    İlk `period` bar için yön tanımsızdır (0 döner — çıkış sinyali üretmez).
    """
    n = len(bars)
    out = [0] * n
    if n < period + 2:
        return out
    h = [b[2] for b in bars]
    l = [b[3] for b in bars]
    c = [b[4] for b in bars]
    tr = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, n)]
    atr_series = []
    atr_val = sum(tr[:period]) / period
    atr_series.append(atr_val)
    for i in range(period, len(tr)):
        atr_val = (atr_val * (period - 1) + tr[i]) / period
        atr_series.append(atr_val)
    hl2 = [(h[i] + l[i]) / 2.0 for i in range(n)]
    direction = 0
    final_upper = 0.0
    final_lower = 0.0
    for i in range(period, n):
        atr_i = atr_series[i - period] if (i - period) < len(atr_series) else atr_series[-1]
        upper = hl2[i] + mult * atr_i
        lower = hl2[i] - mult * atr_i
        prev_close = c[i - 1]
        if i == period:
            final_upper, final_lower = upper, lower
            direction = 1 if c[i] >= hl2[i] else -1
        else:
            final_upper = upper if (upper < final_upper or prev_close > final_upper) else final_upper
            final_lower = lower if (lower > final_lower or prev_close < final_lower) else final_lower
            if c[i] > final_upper:
                direction = 1
            elif c[i] < final_lower:
                direction = -1
        out[i] = direction
    return out


def _htf_st_map(bars: List[Tuple], period: int = 10, mult: float = 3.0) -> Dict[int, int]:
    """15M kova (ts//900) SuperTrend yönü → her 15M kova anahtarı için son TAMAMLANMIŞ
    kovanın yönü (look-ahead yok: kova k'nin içindeyken k henüz tamamlanmamıştır;
    yanıt = k'dan küçük en büyük anahtarlı kovanın yönü)."""
    by_bucket: Dict[int, List[float]] = {}
    for b in bars:
        k = int(b[0] // 900)
        bk = by_bucket.get(k)
        if bk is None:
            by_bucket[k] = [b[1], b[2], b[3], b[4]]
        else:
            bk[1] = max(bk[1], b[2])
            bk[2] = min(bk[2], b[3])
            bk[3] = b[4]
    keys = sorted(by_bucket)
    st_bars = [(k * 900.0, by_bucket[k][0], by_bucket[k][1], by_bucket[k][2], by_bucket[k][3]) for k in keys]
    dirs = _st_dir_series(st_bars, period, mult)
    out: Dict[int, int] = {}
    last_dir = 0
    for i, k in enumerate(keys):
        out[k] = last_dir
        last_dir = dirs[i]
    return out


def _htf_ema200_map(bars: List[Tuple], tf_sec: int = 3600, period: int = 200) -> Dict[int, int]:
    """Yüksek-zaman-dilimi EMA200 trend durumu: ts//tf_sec anahtarı → o an yürürlükte olan
    yön (+1 fiyat EMA üstü & EMA yükseliyor / -1 altı & düşüyor / 0 nötr).

    Look-ahead YOK: kova k'nin içindeyken yalnız k'dan küçük TAMAMLANMIŞ kovalar kullanılır.
    Araştırma (2026-10-08): MTF trend kapısı en çok tekrarlanan iyileştirme — PF'i değil
    ama drawdown'ı belirgin düşürür; 5m→H1 (12×) ideal orandır.
    """
    by_bucket: Dict[int, float] = {}
    for b in bars:
        by_bucket[int(b[0] // tf_sec)] = b[4]  # kova içi son kapanış = kova kapanışı
    keys = sorted(by_bucket)
    ema = None
    k_alpha = 2.0 / (period + 1.0)
    state_by_key: Dict[int, int] = {}
    prev_ema = None
    for k in keys:
        c = by_bucket[k]
        prev_ema = ema
        ema = c if ema is None else ema + k_alpha * (c - ema)
        if prev_ema is None:
            state_by_key[k] = 0
        elif c > ema and ema >= prev_ema:
            state_by_key[k] = 1
        elif c < ema and ema <= prev_ema:
            state_by_key[k] = -1
        else:
            state_by_key[k] = 0
    out: Dict[int, int] = {}
    last = 0
    for k in keys:
        out[k] = last          # bu kovaya girerken önceki TAMAMLANMIŞ durum geçerli
        last = state_by_key[k]
    return out


def _st_age_map(bars: List[Tuple], period: int = 10, mult: float = 3.0) -> Dict[float, Tuple[int, int]]:
    """5M SuperTrend yönü ve yaşı (flip'ten beri geçen bar) — ts → (yön, yaş)."""
    dirs = _st_dir_series(bars, period, mult)
    out: Dict[float, Tuple[int, int]] = {}
    age = 0
    prev = 0
    for i, d in enumerate(dirs):
        if d == 0:
            age = 0
        elif d != prev:
            age, prev = 1, d
        else:
            age += 1
        out[bars[i][0]] = (d, age)
    return out


def _rsi_div_map(bars: List[Tuple], lookback: int = 12, thresh: float = 5.0) -> Dict[float, int]:
    """RSI(14) uyumsuzluk haritası: fiyat lookback penceresinin zirvesini YENİLERKEN RSI
    teyit etmiyorsa +1 (boğa tükenmesi → BUY'a karşı), dibi yenilerken −1 (ayı tükenmesi →
    SELL'e karşı). Tükenmemiş barlar haritada yer almaz."""
    closes = [b[4] for b in bars]
    rsi = _rsi_wilder(closes, 14)
    out: Dict[float, int] = {}
    n = len(bars)
    for i in range(lookback + 1, n):
        r_now = rsi[i]
        if r_now is None:
            continue
        w = closes[i - lookback:i]
        j_hi = i - lookback + max(range(lookback), key=lambda t: w[t])
        if closes[i] > closes[j_hi] and rsi[j_hi] is not None and (rsi[j_hi] - r_now) >= thresh:
            out[bars[i][0]] = 1
            continue
        j_lo = i - lookback + min(range(lookback), key=lambda t: w[t])
        if closes[i] < closes[j_lo] and rsi[j_lo] is not None and (r_now - rsi[j_lo]) >= thresh:
            out[bars[i][0]] = -1
    return out


def _st_ema_against(pos, bar: Tuple, exit_maps: Optional[Dict[str, Any]]) -> bool:
    """Pozisyona karşı momentum döndü mü? (SuperTrend yönü veya EMA9/21 çaprazı)"""
    if not exit_maps:
        return False
    i = exit_maps["ts_idx"].get(pos.symbol, {}).get(bar[0])
    if i is None:
        return False
    c = bar[4]
    if TUN_ST_FLIP_EXIT or TUN_ST_FLIP_TIGHTEN > 0:
        dirs = exit_maps["st_dirs"].get(pos.symbol, [])
        d = dirs[i] if i < len(dirs) else 0
        if (pos.direction == "BUY" and d < 0) or (pos.direction == "SELL" and d > 0):
            return True
    if TUN_EMA_FLIP_EXIT:
        e9s = exit_maps["ema9"].get(pos.symbol)
        e21s = exit_maps["ema21"].get(pos.symbol)
        if e9s and e21s and i < len(e9s) and i < len(e21s):
            e9, e21 = e9s[i], e21s[i]
            if ((pos.direction == "BUY" and c < e21 and e9 < e21)
                    or (pos.direction == "SELL" and c > e21 and e9 > e21)):
                return True
    return False


def _s3_completion_exit(entry_source: Optional[str], symbol: str) -> bool:
    return (
        FETCH_INTERVAL == "5m"
        and TUN_ST_FLIP_EXIT
        and TUN_FLIP_QUOTE
        and TUN_ST_FLIP_MIN_ATR > 0
        and (
            entry_source == "s3_5m"
            or (entry_source in (None, "classic")
                and TUN_ENTRY_MODE == "supertrend_rsi"
                and (not MODE_SYMBOLS or symbol in MODE_SYMBOLS))
        )
    )


def _momflip_exit(pos, bar: Tuple, exit_maps: Optional[Dict[str, Any]]) -> Optional[Tuple[str, float]]:
    """Erken momentum-dönüş çıkışı (MOMFLIP): pozisyon açıkken sembolün 5M SuperTrend yönü
    (veya EMA9/21 çaprazı) pozisyona karşı döndüyse bar kapanışında kapat.

    Canlıdaki REVERSAL_FLIP ancak karşı yönde tam sinyal (skor ≥ 76-78) gelince tetiklenir —
    bu da hareketin çoğu bittikten sonra olur. MOMFLIP karşı skorun eşiğe ulaşmasını beklemez.
    Çıkış fiyatı bar kapanışı ± yarım spread (SL çıkışıyla aynı muhafazakâr konvansiyon).
    """
    if not exit_maps:
        return None
    if _s3_completion_exit(getattr(pos, "entry_source", None), getattr(pos, "symbol", "")):
        i = exit_maps["ts_idx"].get(pos.symbol, {}).get(bar[0])
        dirs = exit_maps.get("s3_st_dirs", {}).get(pos.symbol, ())
        if i is None or i >= len(dirs) or not (0 < pos.entry_ts < bar[0] + 300):
            return None
        if not ((pos.direction == "BUY" and dirs[i] < 0)
                or (pos.direction == "SELL" and dirs[i] > 0)):
            return None
        quote = round(
            bar[4] - pos.fill_adjust if pos.direction == "BUY" else bar[4] + pos.fill_adjust,
            pos.digits,
        )
        pnl = (quote - pos.entry_price) / pos.pip_size
        if pos.direction == "SELL":
            pnl = -pnl
        if TUN_ST_FLIP_MIN_PNL > 0 and pnl < TUN_ST_FLIP_MIN_PNL:
            return None
        return ("MOMFLIP", quote) if forex.s3_confirmed_atr_gate(
            pnl, pos.s3_signal_atr_pips, TUN_ST_FLIP_MIN_ATR,
        ) else None
    if not _st_ema_against(pos, bar, exit_maps):
        return None
    c = bar[4]
    if TUN_ST_FLIP_MIN_PNL > 0 or (TUN_ST_FLIP_MIN_ATR > 0 and pos.entry_atr_pips > 0):
        pnl_pips = ((c - pos.entry_price) / pos.pip_size if pos.direction == "BUY"
                    else (pos.entry_price - c) / pos.pip_size)
        if TUN_ST_FLIP_MIN_PNL > 0 and pnl_pips < TUN_ST_FLIP_MIN_PNL:
            return None
        # Optional spread-adjusted threshold. Keep legacy mid-price tests reproducible.
        if TUN_FLIP_QUOTE:
            pnl_pips -= pos.fill_adjust / pos.pip_size
        if TUN_ST_FLIP_MIN_ATR > 0 and pos.entry_atr_pips > 0 and pnl_pips < TUN_ST_FLIP_MIN_ATR * pos.entry_atr_pips:
            return None
    if pos.direction == "BUY":
        return ("MOMFLIP", round(c - pos.fill_adjust, pos.digits))
    return ("MOMFLIP", round(c + pos.fill_adjust, pos.digits))


def _rsi_wilder(closes: List[float], period: int = 2) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) < period + 1:
        return out
    deltas = [closes[i + 1] - closes[i] for i in range(period)]
    avg_g = sum(max(d, 0.0) for d in deltas) / period
    avg_l = sum(max(-d, 0.0) for d in deltas) / period
    for i in range(period, len(closes)):
        if i > period:
            d = closes[i] - closes[i - 1]
            avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
            avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
        out[i] = 100.0 if avg_l <= 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def _mini_atr_series(bars: List[Tuple], period: int = 14) -> List[float]:
    trs: List[float] = []
    prev_c = bars[0][4]
    for b in bars:
        trs.append(max(b[2] - b[3], abs(b[2] - prev_c), abs(b[3] - prev_c)))
        prev_c = b[4]
    a = sum(trs[:period]) / period
    out = [a] * period
    for i in range(period, len(trs)):
        a = (a * (period - 1) + trs[i]) / period
        out.append(a)
    return out


def _mini_stats(book: Book, balance_start: float = BALANCE) -> Dict[str, Any]:
    wins = sum(1 for t in book.closed if t["pnl_usd"] >= 0)
    n = len(book.closed)
    per_symbol: Dict[str, Dict[str, float]] = {}
    by_reason: Dict[str, Dict[str, float]] = {}
    bal, peak, max_dd = balance_start, balance_start, 0.0
    for t in book.closed:
        bal = round(bal + t["pnl_usd"], 2)
        peak = max(peak, bal)
        max_dd = max(max_dd, peak - bal)
        st = per_symbol.setdefault(t["symbol"], {"n": 0, "wins": 0, "pnl": 0.0})
        st["n"] = int(st["n"]) + 1
        st["pnl"] = round(st["pnl"] + t["pnl_usd"], 2)
        if t["pnl_usd"] >= 0:
            st["wins"] = int(st["wins"]) + 1
        r = by_reason.setdefault(t["reason"], {"n": 0, "pnl_usd": 0.0})
        r["n"] = int(r["n"]) + 1
        r["pnl_usd"] = round(r["pnl_usd"] + t["pnl_usd"], 2)
    return {
        "trades": n,
        "win_rate": round(100 * wins / n, 1) if n else 0.0,
        "net_pnl_usd": round(book.realized, 2),
        "avg_pnl_usd": round(book.realized / n, 3) if n else 0.0,
        "balance": book.balance,
        "per_symbol": per_symbol,
        "exit_reasons": by_reason,
        "max_drawdown_usd": round(max_dd, 2),
    }


def _mini_close(book: Book, sym: str, direction: str, lots: float, entry: float, exit_price: float,
                reason: str, pip_size: float, pip_val: float, digits: int, ts: float) -> None:
    pnl_pips = (exit_price - entry) / pip_size if direction == "BUY" else (entry - exit_price) / pip_size
    pnl_usd = round(pnl_pips * lots * pip_val, 2)
    st = book.per_symbol.setdefault(sym, {"n": 0, "wins": 0, "pnl": 0.0})
    st["n"] = int(st["n"]) + 1
    st["pnl"] = round(st["pnl"] + pnl_usd, 2)
    if pnl_usd >= 0:
        st["wins"] = int(st["wins"]) + 1
    book.realized = round(book.realized + pnl_usd, 2)
    book.balance = round(book.balance + pnl_usd, 2)
    book.closed.append({"symbol": sym, "direction": direction, "lots": lots, "pnl_usd": pnl_usd,
                        "reason": reason, "trail": False, "closed_ts": ts})


def run_rsi2_engine(data: Dict[str, List[Tuple]], entry_start_ts: Optional[float],
                    entry_end_ts: Optional[float]) -> Dict[str, Any]:
    """Connors RSI(2) mini-motoru (5m): EMA200(5m) trend filtresi + RSI(2) aşırılık girişi,
    RSI(2) eşik dönüşü çıkışı, sert ATR stopu, gün sonu zorunlu kapanış."""
    book = Book("RSI2")
    for sym in MR_SYMBOLS:
        bars = data.get(sym) or []
        if len(bars) < 300:
            continue
        closes = [b[4] for b in bars]
        ema = _ema_series(closes, 200)
        rsi = _rsi_wilder(closes, 2)
        atr = _mini_atr_series(bars)
        item = next((i for i in forex.FOREX_SYMBOLS if i["symbol"] == sym), None)
        pip_size = item["pip_size"] if item else 1.0
        spec = forex.get_symbol_trading_specs(sym)
        digits = spec["digits"]
        half_spread = CATEGORY_SPREAD_PIPS.get("index", 3.0) * pip_size / 2.0
        pos = None
        cooldown_until = -1
        for i, b in enumerate(bars):
            ts, o, h, l, c = b[0], b[1], b[2], b[3], b[4]
            in_win = (entry_start_ts is None or ts >= entry_start_ts) and (entry_end_ts is None or ts < entry_end_ts)
            day_mod = int(ts % 86400)
            nxt = bars[i + 1] if i + 1 < len(bars) else None
            day_end = nxt is None or int(nxt[0] % 86400) < day_mod
            if pos is not None:
                d = pos["dir"]
                exit_reason = exit_price = None
                if d == "BUY":
                    if l <= pos["sl"]:
                        exit_reason, exit_price = "SL", round(pos["sl"] - half_spread, digits)
                    elif rsi[i] is not None and rsi[i] >= RSI2_EXIT:
                        exit_reason, exit_price = "RSI", round(c - half_spread, digits)
                    elif day_end:
                        exit_reason, exit_price = "GUNSONU", round(c - half_spread, digits)
                else:
                    if h >= pos["sl"]:
                        exit_reason, exit_price = "SL", round(pos["sl"] + half_spread, digits)
                    elif rsi[i] is not None and rsi[i] <= 100.0 - RSI2_EXIT:
                        exit_reason, exit_price = "RSI", round(c + half_spread, digits)
                    elif day_end:
                        exit_reason, exit_price = "GUNSONU", round(c + half_spread, digits)
                if exit_reason:
                    _mini_close(book, sym, d, pos["lots"], pos["entry"], exit_price, exit_reason,
                                pip_size, pos["pip_val"], digits, ts)
                    pos = None
                    cooldown_until = i + 5
                continue
            if not in_win or i < 210 or i < cooldown_until or rsi[i] is None or atr[i] <= 0:
                continue
            long_sig = c > ema[i] and rsi[i] <= RSI2_ENTRY
            short_sig = c < ema[i] and rsi[i] >= 100.0 - RSI2_ENTRY
            if not (long_sig or short_sig):
                continue
            d = "BUY" if long_sig else "SELL"
            entry = round(c + half_spread, digits) if d == "BUY" else round(c - half_spread, digits)
            sl_dist = RSI2_SL_ATR * atr[i]
            sl = round(entry - sl_dist, digits) if d == "BUY" else round(entry + sl_dist, digits)
            pip_val = _entry_pip_value(data, sym, ts, pip_size, spec["pip_val"])
            if pip_val is None:
                continue
            lots = size_lots(sym, sl_dist / pip_size, pip_val)
            if lots <= 0:
                continue
            pos = {"dir": d, "entry": entry, "sl": sl, "lots": lots, "pip_val": pip_val}
    return _mini_stats(book)


def run_fade_engine(data: Dict[str, List[Tuple]], entry_start_ts: Optional[float],
                    entry_end_ts: Optional[float]) -> Dict[str, Any]:
    """Seans-çapa fade mini-motoru: fiyat seans ortalamasından k×ATR uzaklaşınca çapaya ters işlem.
    Hedef: giriş anındaki çapa (limit). Gün sonu zorunlu kapanış."""
    book = Book("FADE")
    for sym in MR_SYMBOLS:
        bars = data.get(sym) or []
        if len(bars) < 300:
            continue
        atr = _mini_atr_series(bars)
        item = next((i for i in forex.FOREX_SYMBOLS if i["symbol"] == sym), None)
        pip_size = item["pip_size"] if item else 1.0
        spec = forex.get_symbol_trading_specs(sym)
        digits = spec["digits"]
        half_spread = CATEGORY_SPREAD_PIPS.get("index", 3.0) * pip_size / 2.0
        pos = None
        cooldown_until = -1
        anchor_sum, anchor_n = 0.0, 0
        cur_day = -1
        for i, b in enumerate(bars):
            ts, o, h, l, c = b[0], b[1], b[2], b[3], b[4]
            day = int(ts // 86400)
            day_mod = int(ts % 86400)
            if day != cur_day:
                cur_day = day
                anchor_sum, anchor_n = 0.0, 0
            anchor_sum += c
            anchor_n += 1
            anchor = anchor_sum / anchor_n
            in_win = (entry_start_ts is None or ts >= entry_start_ts) and (entry_end_ts is None or ts < entry_end_ts)
            nxt = bars[i + 1] if i + 1 < len(bars) else None
            day_end = nxt is None or int(nxt[0] % 86400) < day_mod
            if pos is not None:
                d = pos["dir"]
                exit_reason = exit_price = None
                if d == "SELL":
                    if h >= pos["sl"]:
                        exit_reason, exit_price = "SL", round(pos["sl"] + half_spread, digits)
                    elif l <= pos["tp"]:
                        exit_reason, exit_price = "CAPA", round(pos["tp"] + half_spread, digits)
                    elif day_end:
                        exit_reason, exit_price = "GUNSONU", round(c + half_spread, digits)
                else:
                    if l <= pos["sl"]:
                        exit_reason, exit_price = "SL", round(pos["sl"] - half_spread, digits)
                    elif h >= pos["tp"]:
                        exit_reason, exit_price = "CAPA", round(pos["tp"] - half_spread, digits)
                    elif day_end:
                        exit_reason, exit_price = "GUNSONU", round(c - half_spread, digits)
                if exit_reason:
                    _mini_close(book, sym, d, pos["lots"], pos["entry"], exit_price, exit_reason,
                                pip_size, pos["pip_val"], digits, ts)
                    pos = None
                    cooldown_until = i + 5
                continue
            if not in_win or i < 210 or i < cooldown_until or atr[i] <= 0:
                continue
            if FADE_EARLY_ONLY and not (48600 <= day_mod < 55800):  # 13:30-15:30 UTC
                continue
            dev = c - anchor
            if dev >= FADE_K_ATR * atr[i]:
                d = "SELL"
            elif dev <= -FADE_K_ATR * atr[i]:
                d = "BUY"
            else:
                continue
            entry = round(c + half_spread, digits) if d == "BUY" else round(c - half_spread, digits)
            sl_dist = FADE_SL_ATR * atr[i]
            sl = round(entry - sl_dist, digits) if d == "BUY" else round(entry + sl_dist, digits)
            tp = round(anchor, digits)
            pip_val = _entry_pip_value(data, sym, ts, pip_size, spec["pip_val"])
            if pip_val is None:
                continue
            lots = size_lots(sym, sl_dist / pip_size, pip_val)
            if lots <= 0:
                continue
            pos = {"dir": d, "entry": entry, "sl": sl, "tp": tp, "lots": lots, "pip_val": pip_val}
    return _mini_stats(book)


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------
def run_replay(data: Dict[str, List[Tuple]], days: int, entry_start_ts: Optional[float] = None,
               entry_end_ts: Optional[float] = None, symbol_filter: Optional[set] = None,
               add_symbols: Optional[set] = None,
               exclude_symbols: Optional[set] = None,
               all_symbols: bool = False) -> Dict[str, Any]:
    # Ek metrikler: NEW defteri için bar-bazlı özkaynak örnekleme (maks. düşüş için)
    eq_ts: List[float] = []
    eq_new: List[float] = []
    last_close: Dict[str, float] = {}
    # Yalnızca canlı motorun izin listesindeki semboller (SPX500/XAGUSD/USOIL işlem yapmaz);
    # --add-symbols ile test adayları eklenebilir (canlı allowed_symbols'a dokunmaz)
    if all_symbols:
        allowed = {s.upper() for s in data if s != "DXY"}
    else:
        allowed = set(forex.ForexAutoPaperSettings().allowed_symbols)
    if symbol_filter:
        allowed &= {s.upper() for s in symbol_filter}
    if add_symbols:
        allowed |= {s.upper() for s in add_symbols}
    if exclude_symbols:
        allowed -= {s.upper() for s in exclude_symbols}
    symbols = [s for s in data if s != "DXY" and s in allowed]
    by_ts = {s: {b[0]: b for b in data[s]} for s in symbols}
    # Birleşim zaman ekseni: her sembol kendi seansında bar üretir; kesişim örneklemi kısaltır
    all_ts = set()
    for s in symbols:
        all_ts.update(b[0] for b in data[s])
    common_ts = sorted(all_ts)
    span_days = (common_ts[-1] - common_ts[0]) / 86400.0 if common_ts else 0.0
    print(f"[REPLAY] {len(symbols)} sembol | {len(common_ts)} birleşik 5M bar | span ~{span_days:.1f} gün")
    warmup = INDICATOR_WINDOW

    books = {"OLD": Book("OLD"), "NEW": Book("NEW")}
    if TUN_SKIP_OLD:
        # Süpürme hızlandırması: OLD defteri yalnız referanstır — atlanınca teknik göstergeler
        # bar başına TEK kez hesaplanır (yaklaşık 2× hız).
        books.pop("OLD", None)
    shadow_book: Dict[str, Dict[str, Any]] = {}
    corr = FXCorrelationMonitor()
    closes_cache: Dict[str, List[float]] = {}
    last_entry_bar: Dict[Tuple[str, str], int] = {}
    pending_confirm: Dict[str, List[Dict]] = {"NEW": []} if TUN_SKIP_OLD else {"OLD": [], "NEW": []}
    cursors: Dict[str, int] = {s: 0 for s in symbols}

    # Açılış sürüşü önyargısı: her UTC gününün 13:30 ilk 5m mumunun yönü (Zarattini-Aziz 2023,
    # QQQ ilk-mum devamı). 48600 sn = 13:30 UTC; mum eksikse (tatil/yarım gün) o gün teyit yok.
    open_drive_dir: Dict[Tuple[str, int], int] = {}
    if TUN_INDEX_OPEN_DRIVE:
        for s in symbols:
            if s in INDEX_GATED:
                for b in data[s]:
                    if b[0] % 86400 == 48600:
                        open_drive_dir[(s, int(b[0] // 86400))] = 1 if b[4] > b[1] else -1

    orig_dxy = forex._TECHNICAL_CACHE.get("DXY")
    dxy_list = data.get("DXY") or []

    # BTC EMA200(1h) rejim serisi: 5m barlar saatlik kapanışlara indirgenir, EMA200 saat
    # kapanışları üzerinden hesaplanır; 5m bar SAATİN İÇİNDEYKEN bir önceki TAMAMLANMIŞ
    # saatin EMA'sı kullanılır (look-ahead yok).
    btc_ema200_by_hour: Dict[int, float] = {}
    if TUN_BTC_EMA200 and "BTCUSD" in data:
        hourly: Dict[int, float] = {}
        for b in data["BTCUSD"]:
            hourly[int(b[0] // 3600)] = b[4]
        ema = None
        for hk in sorted(hourly):
            c_h = hourly[hk]
            ema = c_h if ema is None else ema + (2.0 / 201.0) * (c_h - ema)
            btc_ema200_by_hour[hk] = ema

    # BTC günlük VWAP: UTC günü başından itibaren kümülatif Σ(tp×v)/Σv (tp=(h+l+c)/3)
    btc_vwap_by_ts: Dict[float, float] = {}
    if TUN_BTC_VWAP and "BTCUSD" in data:
        vols = _load_btc_volume_map()
        cum_qv = cum_v = 0.0
        cur_day: Optional[int] = None
        for b in data["BTCUSD"]:
            day = int(b[0] // 86400)
            if day != cur_day:
                cur_day, cum_qv, cum_v = day, 0.0, 0.0
            tp = (b[2] + b[3] + b[4]) / 3.0
            v = float(vols.get(b[0], 0.0) or 0.0)
            cum_qv += tp * v
            cum_v += v
            if cum_v > 0:
                btc_vwap_by_ts[b[0]] = cum_qv / cum_v

    # Erken momentum-dönüş çıkışı (MOMFLIP) serileri: sembol başına tüm seri bir kez hesaplanır,
    # ts→index haritasıyla bar bazında okunur (look-ahead yok: i. değer yalnız i ve öncesi barlardan).
    exit_maps: Optional[Dict[str, Any]] = None
    _time_stop_mode = TUN_ENTRY_MODE in ("orb_filtered", "reopen_fade", "tokyo_fix", "london_sign", "orb_ny")
    if (TUN_ST_FLIP_EXIT or TUN_EMA_FLIP_EXIT or TUN_ST_FLIP_TIGHTEN > 0 or _time_stop_mode
            or TUN_ENTRY_MODE == "bb_bandwalk" or TUN_ADX_TRAIL):
        exit_maps = {"ts_idx": {}, "st_dirs": {}, "ema9": {}, "ema21": {}, "bb_closes": {}, "adx": {}}
        for s in symbols:
            bars_s = data[s]
            exit_maps["ts_idx"][s] = {b[0]: i for i, b in enumerate(bars_s)}
            if TUN_ST_FLIP_EXIT or TUN_ST_FLIP_TIGHTEN > 0:
                exit_maps["st_dirs"][s] = _st_dir_series(bars_s, ST_EXIT_PERIOD, ST_EXIT_MULT)
            if (FETCH_INTERVAL == "5m" and TUN_ST_FLIP_EXIT and TUN_FLIP_QUOTE
                    and TUN_ST_FLIP_MIN_ATR > 0
                    and (TUN_ENTRY_MODE == "supertrend_rsi" or TUN_ARM_SYMBOLS.get("s3_5m"))):
                exit_maps.setdefault("s3_st_dirs", {})[s] = [
                    _st_dir_series(bars_s[max(0, i - 259):i + 1], 10, 3.0)[-1]
                    if i >= 214 else 0
                    for i in range(len(bars_s))
                ]
            if TUN_EMA_FLIP_EXIT:
                closes_s = [b[4] for b in bars_s]
                exit_maps["ema9"][s] = _ema_series(closes_s, 9)
                exit_maps["ema21"][s] = _ema_series(closes_s, 21)
            if TUN_ENTRY_MODE == "bb_bandwalk":
                exit_maps["bb_closes"][s] = [b[4] for b in bars_s]
            if TUN_ADX_TRAIL:
                exit_maps["adx"][s] = _adx_series(bars_s, TUN_ADX_PERIOD)

    # "Trend bitti" dedektör haritaları (giriş kapıları): HTF 15M ST yönü, 5M ST yaşı, RSI uyumsuzluk
    htf_maps: Dict[str, Dict[int, int]] = {}
    st_age_maps: Dict[str, Dict[float, Tuple[int, int]]] = {}
    div_maps: Dict[str, Dict[float, int]] = {}
    if TUN_HTF_ALIGN:
        for s in symbols:
            htf_maps[s] = _htf_st_map(data[s], ST_EXIT_PERIOD, ST_EXIT_MULT)
    if TUN_PYR_AGE_MAX > 0:
        for s in symbols:
            st_age_maps[s] = _st_age_map(data[s], ST_EXIT_PERIOD, ST_EXIT_MULT)
    if TUN_DIV_GATE > 0:
        for s in symbols:
            div_maps[s] = _rsi_div_map(data[s], 12, TUN_DIV_GATE)

    # H1 EMA200 MTF trend kapısı (2026-10-08 araştırma): sembol başına bir kez hesaplanır
    h1_ema_maps: Dict[str, Dict[int, int]] = {}
    if TUN_HTF_EMA200_GATE:
        for s in symbols:
            h1_ema_maps[s] = _htf_ema200_map(data[s], 3600, 200)
    # squeeze_exp yön filtresi için H1 trend durumu (kapıdan bağımsız; yalnız o modda hesaplanır)
    if TUN_ENTRY_MODE == "squeeze_exp":
        for s in symbols:
            _HTF_EMA_STATE[s] = _htf_ema200_map(data[s], 3600, 200)
    # Göreli-ATR bandı: sembol başına ATR(14) medyan serisi. Medyan saatlik (12 bar)
    # çözünürlükte yenilenir — her barda tam pencere sıralaması O(n²) olurdu.
    rel_atr_lookup: Dict[str, Dict[float, float]] = {}
    if TUN_REL_ATR_BAND:
        for s in symbols:
            bars_s = data[s]
            atr_s = _mini_atr_series(bars_s, 14)
            med_by_ts: Dict[float, float] = {}
            cur_med = 0.0
            for i, b in enumerate(bars_s):
                if i % 12 == 0:
                    lo = max(0, i - TUN_REL_ATR_LOOKBACK)
                    seg = sorted(x for x in atr_s[lo:i + 1] if x > 0)
                    if len(seg) >= 30:
                        cur_med = seg[len(seg) // 2]
                    else:
                        cur_med = 0.0
                med_by_ts[b[0]] = cur_med
            rel_atr_lookup[s] = med_by_ts

    # 2026-10-17: GOSTERGELER.HTML HMA ve Aroon Önbelleği (O(1) hızlı erişim)
    _HMA_CACHE.clear()
    _AROON_CACHE.clear()
    _CHOP_CACHE.clear()
    for s in symbols:
        if any(idx_name in s for idx_name in ("NAS100", "US30", "USTEC")):
            _HMA_CACHE[s] = _hma_series([b[4] for b in data[s]], 21)
        if "JPY" in s.upper():
            _AROON_CACHE[s] = _aroon_osc_series(data[s], 14)

    # Seri-SL sigortası durumu: kapanış tüketimi + sembol soğuma penceresi
    loss_streak: Dict[str, int] = {}
    loss_cd_until: Dict[str, float] = {}
    streak_seen = {"NEW": 0}

    # 2026-10-17: Ekonomik Takvim Yön Motoru Önbelleği
    news_bias_lookup: Dict[Tuple[str, int], int] = {}
    if TUN_NEWS_BIAS:
        try:
            if os.path.exists(TUN_NEWS_CALENDAR_PATH):
                with open(TUN_NEWS_CALENDAR_PATH, "r", encoding="utf-8") as _nbf:
                    _cal_items = json.load(_nbf)
                _raw_bias: Dict[Tuple[str, int], int] = {}
                for ev in _cal_items:
                    ev_ts = forex_news_bias._iso_to_ts(ev.get("date_iso"))
                    if ev_ts is None:
                        continue
                    outcome = ev.get("outcome") or {}
                    side = outcome.get("side")
                    if not side:
                        continue
                    is_bullish = (side == "bullish")
                    cur = str(ev.get("currency") or ev.get("country") or "").upper().strip()
                    syms = ev.get("affected_symbols") or forex_news.map_symbols_for_event(cur, str(ev.get("title") or ""))
                    start_bar = int(ev_ts // 300) * 300
                    end_bar = int((ev_ts + TUN_NEWS_WINDOW_SEC) // 300) * 300
                    for s in syms:
                        s_u = s.upper()
                        d = forex_news_bias.symbol_direction(cur, is_bullish, s_u)
                        if d == 0:
                            continue
                        cur_ts = start_bar
                        while cur_ts <= end_bar:
                            _raw_bias[(s_u, cur_ts)] = _raw_bias.get((s_u, cur_ts), 0) + d
                            cur_ts += 300
                for k, v in _raw_bias.items():
                    news_bias_lookup[k] = 1 if v > 0 else (-1 if v < 0 else 0)
                print(f"[REPLAY] Ekonomik Takvim Yön Motoru Devrede: {len(news_bias_lookup)} bar-sembol yuvası aktif (pencere: {TUN_NEWS_WINDOW_SEC/60:.0f} dk)")
            else:
                print(f"[UYARI] Ekonomik Takvim dosyası bulunamadı: {TUN_NEWS_CALENDAR_PATH}")
        except Exception as _nb_err:
            print(f"[UYARI] Ekonomik Takvim yüklenirken hata: {_nb_err}")

    day_realized_pnl: Dict[int, float] = {}
    day_peak_pnl: Dict[int, float] = {}
    day_green_locked: Dict[int, bool] = {}
    day_halted: Dict[int, bool] = {}
    sym_day_pnl: Dict[Tuple[str, int], float] = {}
    sym_day_sl: Dict[Tuple[str, int], int] = {}
    day_sl_count: Dict[int, int] = {}
    daily_seen_idx: int = 0

    for idx, ts in enumerate(common_ts):
        # Pencere sonu: o haftanın kapanışıyla dur; kalan pozisyonlar aşağıda
        # pencere içi son fiyatla kapatılır (hafta-sonu ötesine taşmaz).
        if entry_end_ts is not None and ts >= entry_end_ts:
            break
        # Sembol imleçlerini ilerlet: bars[:cursor] bu adımda kullanılabilir veri
        fresh = {}
        for s in symbols:
            bars = data[s]
            ci = cursors[s]
            while ci < len(bars) and bars[ci][0] <= ts:
                ci += 1
            cursors[s] = ci
            if ci > 0:
                last_close[s] = bars[ci - 1][4]
            fresh[s] = ci > 0 and bars[ci - 1][0] == ts and ci >= 30

        if idx < warmup:
            continue
        dt_utc = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        hour = dt_utc.hour
        minute = dt_utc.minute
        weekday = dt_utc.weekday()
        is_weekend = weekday in (5, 6)
        day_id = int(ts // 86400)
        in_window = (entry_start_ts is None or ts >= entry_start_ts) and (entry_end_ts is None or ts < entry_end_ts)
        if not in_window and not any(b.positions for b in books.values()):
            eq_ts.append(ts)
            eq_new.append(books["NEW"].balance)
            continue

        # DXY rejimi (yalnız NEW): test edilmiş get_dxy_regime'i yeniden kullanmak için
        # geçici olarak _TECHNICAL_CACHE["DXY"] set edilir.
        dxy_regime = None
        if in_window and dxy_list:
            dxy_i = _bar_index_at_or_before(dxy_list, ts)
            if dxy_i is not None and dxy_i >= 15:
                w = dxy_list[max(0, dxy_i - INDICATOR_WINDOW):dxy_i + 1]
                if len(w) >= 15:
                    forex._TECHNICAL_CACHE["DXY"] = forex._compute_technical_indicators(
                        [b[4] for b in w], [b[2] for b in w], [b[3] for b in w], [b[1] for b in w], "DXY")
                    dxy_regime = forex.get_dxy_regime()

        # 1) Açık pozisyonları yönet (her iki defter + gölge defterler)
        # Chandelier yalnız NEW ve gölge defterlerde; OLD tarihi sabit pip trail kullanır
        # DCA kitabı: katman tetiği + sepet eşikleri, bireysel yönetimden ÖNCE (bar kapanışı)
        chand = TUN_CHANDLIER
        for book in books.values():
            if TUN_DCA and book.name == "NEW":
                manage_dca_groups(book, by_ts, ts, data, cursors, idx)
            manage_book(book, by_ts, ts, chandelier_mult=(chand if book.name == "NEW" else 0.0),
                        tp_mode=(TUN_TP_MODE if book.name == "NEW" else "tp"),
                        exit_maps=(exit_maps if book.name == "NEW" else None))
        for sh in shadow_book.values():
            manage_book(sh["book"], by_ts, ts, chandelier_mult=chand, exit_maps=exit_maps)

        # Gün içi taze kapanışları muhasebeleştir (Sembol Gün İçi Devre Kesici & Günlük Kâr Kilidi)
        while daily_seen_idx < len(books["NEW"].closed):
            tc = books["NEW"].closed[daily_seen_idx]
            daily_seen_idx += 1
            c_ts = float(tc.get("closed_ts") or ts)
            c_day = int(c_ts // 86400)
            c_sym = tc["symbol"]
            c_pnl = float(tc.get("pnl_usd", 0.0))
            day_realized_pnl[c_day] = round(day_realized_pnl.get(c_day, 0.0) + c_pnl, 2)
            sym_day_pnl[(c_sym, c_day)] = round(sym_day_pnl.get((c_sym, c_day), 0.0) + c_pnl, 2)
            if tc.get("reason") == "SL" and c_pnl < -2.0:
                sym_day_sl[(c_sym, c_day)] = sym_day_sl.get((c_sym, c_day), 0) + 1
                day_sl_count[c_day] = day_sl_count.get(c_day, 0) + 1
            lock_trig = 5.0 if datetime.datetime.fromtimestamp(c_ts, datetime.timezone.utc).weekday() in (5, 6) else 18.0
            if not books["NEW"].positions and day_realized_pnl[c_day] <= -75.0 and day_sl_count.get(c_day, 0) >= 3:
                day_halted[c_day] = True
            if not books["NEW"].positions and day_realized_pnl[c_day] >= lock_trig:
                day_green_locked[c_day] = True
            if not books["NEW"].positions and day_realized_pnl[c_day] > day_peak_pnl.get(c_day, 0.0):
                day_peak_pnl[c_day] = day_realized_pnl[c_day]

        # 1b) Canlı Gün İçi Kâr Hasadı (Banked Profit Harvest) & Gün Sonu (23:50 UTC) Temiz Defter Kapanışı
        if TUN_COMBINED and "NEW" in books:
            b_new = books["NEW"]
            net_float_now = 0.0
            for p_op in b_new.positions:
                mk_op = last_close.get(p_op.symbol, p_op.entry_price)
                ex_op = round(mk_op - p_op.fill_adjust, p_op.digits) if p_op.direction == "BUY" else round(mk_op + p_op.fill_adjust, p_op.digits)
                net_float_now += round(float_pnl(p_op, ex_op) + p_op.partial_realized_usd, 2)
            cur_day_eq = round(day_realized_pnl.get(day_id, 0.0) + net_float_now, 2)
            lock_trig_now = 5.0 if is_weekend else 18.0
            if not day_green_locked.get(day_id, False) and cur_day_eq >= lock_trig_now:
                for p_open in list(b_new.positions):
                    mk = last_close.get(p_open.symbol, p_open.entry_price)
                    ex_p = round(mk - p_open.fill_adjust, p_open.digits) if p_open.direction == "BUY" else round(mk + p_open.fill_adjust, p_open.digits)
                    close_position(b_new, p_open, "GUN_HEDEF_HASAT", ex_p, closed_ts=ts)
                b_new.positions = []
                day_green_locked[day_id] = True
            if cur_day_eq > day_peak_pnl.get(day_id, 0.0):
                day_peak_pnl[day_id] = cur_day_eq
            if day_green_locked.get(day_id, False) and b_new.positions:
                floor_usd = max(3.0 if is_weekend else 10.0, round(day_peak_pnl.get(day_id, lock_trig_now) * 0.55, 2))
                if cur_day_eq <= floor_usd:
                    for p_open in list(b_new.positions):
                        mk = last_close.get(p_open.symbol, p_open.entry_price)
                        ex_p = round(mk - p_open.fill_adjust, p_open.digits) if p_open.direction == "BUY" else round(mk + p_open.fill_adjust, p_open.digits)
                        close_position(b_new, p_open, "GUN_KAR_KILIDI", ex_p, closed_ts=ts)
                    b_new.positions = []
                    day_halted[day_id] = True

            # 23:50 UTC gün sonu temizliği: ertesi güne gece yarısı (rollover) açık pozisyon ve gap zararı taşınmaz
            if hour == 23 and minute >= 50 and b_new.positions:
                for p_open in list(b_new.positions):
                    mk = last_close.get(p_open.symbol, p_open.entry_price)
                    ex_p = round(mk - p_open.fill_adjust, p_open.digits) if p_open.direction == "BUY" else round(mk + p_open.fill_adjust, p_open.digits)
                    close_position(b_new, p_open, "GUN_SONU", ex_p, closed_ts=ts)
                b_new.positions = []
                day_halted[day_id] = True
            # Kapanan pozisyonları tekrar işle
            while daily_seen_idx < len(b_new.closed):
                tc = b_new.closed[daily_seen_idx]
                daily_seen_idx += 1
                c_ts = float(tc.get("closed_ts") or ts)
                c_day = int(c_ts // 86400)
                c_sym = tc["symbol"]
                c_pnl = float(tc.get("pnl_usd", 0.0))
                day_realized_pnl[c_day] = round(day_realized_pnl.get(c_day, 0.0) + c_pnl, 2)
                sym_day_pnl[(c_sym, c_day)] = round(sym_day_pnl.get((c_sym, c_day), 0.0) + c_pnl, 2)
                if tc.get("reason") == "SL" and c_pnl < -2.0:
                    sym_day_sl[(c_sym, c_day)] = sym_day_sl.get((c_sym, c_day), 0) + 1
                    day_sl_count[c_day] = day_sl_count.get(c_day, 0) + 1
                if not b_new.positions and day_realized_pnl[c_day] <= -75.0 and day_sl_count.get(c_day, 0) >= 3:
                    day_halted[c_day] = True
                if not b_new.positions and day_realized_pnl[c_day] >= (5.0 if datetime.datetime.fromtimestamp(c_ts, datetime.timezone.utc).weekday() in (5, 6) else 18.0):
                    day_green_locked[c_day] = True
                if not b_new.positions and day_realized_pnl[c_day] > day_peak_pnl.get(c_day, 0.0):
                    day_peak_pnl[c_day] = day_realized_pnl[c_day]

        # Seri-SL sayacını taze kapanışlarla güncelle (giriş kapısı aynı barı görür)
        if TUN_LOSS_STREAK > 0:
            while streak_seen["NEW"] < len(books["NEW"].closed):
                t_close = books["NEW"].closed[streak_seen["NEW"]]
                streak_seen["NEW"] += 1
                sym_c = t_close["symbol"]
                new_streak, tripped = loss_streak_on_close(
                    loss_streak.get(sym_c, 0),
                    "SL_HIT" if t_close["reason"] == "SL" else t_close["reason"],
                    float(t_close.get("pnl_usd", 0.0)),
                    TUN_LOSS_STREAK)
                loss_streak[sym_c] = new_streak
                if tripped:
                    loss_cd_until[sym_c] = ts + TUN_LOSS_STREAK_CD

        # Özkaynak örnekleme (NEW): kapanmış kâr + açık pozisyonların işaret fiyatıyla floating PnL
        if idx >= warmup:
            eq_ts.append(ts)
            eq_new.append(books["NEW"].balance + sum(
                float_pnl(p, last_close.get(p.symbol, p.entry_price)) for p in books["NEW"].positions))

        # 2) Korelasyon matrisi (periyodik)
        if idx % CORR_REFRESH_EVERY == 0 or not closes_cache:
            for s in symbols:
                ci = cursors[s]
                closes_cache[s] = [b[4] for b in data[s][max(0, ci - 250):ci]]
            try:
                corr.maybe_refresh(closes_cache, interval_sec=0)
            except Exception:
                pass

        # 3) Aday üretimi + kapılar (her iki varyant) — yalnız taze barı ve işlem penceresi içinde
        candidates: Dict[str, List[Dict]] = {"OLD": [], "NEW": []} if not TUN_SKIP_OLD else {"NEW": []}
        blocked_events: List[Tuple[str, Dict]] = []

        # 3-öncesi) Kapanış-teyidi bekleyenleri işle (yalnız NEW): sinyal barından sonraki taze
        # barın kapanışı sinyal yönündeyse teyit barının kapanışından girilir; ters kapanışta
        # aday düşer (gölge defter TEYIT reddini görür). Zaman aşımı sessizce düşer (kalite reddi değil).
        if TUN_CLOSE_CONFIRM:
            for vname_p in list(pending_confirm.keys()):
                still_pending: List[Dict] = []
                for p in pending_confirm[vname_p]:
                    cd = p["cand"]
                    sym_p = cd["symbol"]
                    if cursors[sym_p] > p["ci_signal"] and p["ci_signal"] < len(data[sym_p]):
                        c_close = float(data[sym_p][p["ci_signal"]][4])
                        if (c_close > cd["price"]) if cd["action"] == "BUY" else (c_close < cd["price"]):
                            pip_val = _entry_pip_value(data, sym_p, ts, cd["pip_size"], cd["pip_val"])
                            if pip_val is None:
                                continue
                            cd2 = dict(cd, price=c_close, gate="TEYIT", pip_val=pip_val)
                            book_p = books[vname_p]
                            same_dir_p = [pp for pp in book_p.positions
                                          if pp.symbol == sym_p and pp.direction == cd2["action"]]
                            if len(book_p.positions) < MAX_OPEN_POSITIONS and len(same_dir_p) < MAX_PER_SYMBOL_DIR:
                                spec_p = forex.get_symbol_trading_specs(sym_p, atr_pips=cd2["atr_pips"])
                                if TUN_COST_AWARE_EXITS:
                                    sl_p, tp_p, part_p = compute_cost_aware_levels(cd2, spec_p["sl_pips"], spec_p["tp_pips"])
                                else:
                                    mx_p = cd2.get("exits")
                                    if mx_p:
                                        sl_p, tp_p, part_p = mx_p["sl_pips"], mx_p["tp_pips"], 0.0
                                    else:
                                        sl_mult_eff = TUN_SL_ATR_MULT
                                        if TUN_CRYPTO_SL_MULT > 0 and ("BTC" in sym_p or "ETH" in sym_p):
                                            sl_mult_eff = TUN_CRYPTO_SL_MULT
                                        levels_p = forex.get_atr_exit_levels(
                                            cd2["atr_pips"], spec_p["sl_pips"], spec_p["tp_pips"],
                                            sl_atr_mult=sl_mult_eff, tp_atr_mult=TUN_TP_ATR_MULT, rr_floor=TUN_RR_FLOOR)
                                        sl_p, tp_p, part_p = levels_p["sl_pips"], levels_p["tp_pips"], levels_p["first_target_pips"]
                                pos_p = open_position(cd2, sl_p, tp_p, part_p, idx)
                                if pos_p is not None:
                                    book_p.positions.append(pos_p)
                                    last_entry_bar[(sym_p, cd2["action"])] = idx
                        else:
                            blocked_events.append(("TEYIT", dict(cd, gate="TEYIT")))
                    elif idx - p["idx_signal"] < 3:
                        still_pending.append(p)
                pending_confirm[vname_p] = still_pending

        # 3a) Para Birimi Güç Matrisi (CSM) — 28 FX paritesinin son 1 saatlik (12 bar) değişiminden hesaplanır
        csm_data_now = None
        if in_window:
            csm_ticks_now: Dict[str, Dict[str, Any]] = {}
            for s_csm in symbols:
                ci_csm = cursors[s_csm]
                if ci_csm >= 13 and len(data[s_csm]) >= ci_csm:
                    p_now = float(data[s_csm][ci_csm - 1][4])
                    p_old = float(data[s_csm][ci_csm - 13][4])
                    if p_old > 0:
                        csm_ticks_now[s_csm] = {"change_pct": ((p_now - p_old) / p_old) * 100.0}
            csm_data_now = forex.compute_currency_strength_matrix(csm_ticks_now) if csm_ticks_now else None

        for sym in symbols:
            if not in_window or not fresh[sym]:
                continue
            bars = data[sym]
            ci = cursors[sym]
            window = bars[max(0, ci - INDICATOR_WINDOW):ci]
            if len(window) < 30:
                continue
            closes = [b[4] for b in window]
            highs = [b[2] for b in window]
            lows = [b[3] for b in window]
            opens = [b[1] for b in window]
            btimes = [int(b[0]) for b in window]
            item = next((i for i in forex.FOREX_SYMBOLS if i["symbol"] == sym), None)
            item = item or REPLAY_SYMBOL_DEFS.get(sym)
            pip_size = item["pip_size"] if item else 0.0001
            spread_pips = CATEGORY_SPREAD_PIPS.get(item["category"] if item else "index", 3.0)
            if sym in SPREAD_PROFILE:
                spread_pips = float(SPREAD_PROFILE[sym])  # gerçek spread profili (max_spread kapısı da buna tabi — bilinçli)
            # SAAT-DUYARLI MALİYET (2026-11-12): rollover (21-23 UTC) FX'te 7-62×
            # pahalı; tek ortalama ile o saatte açılan işlem bedava sayılıyordu.
            # `hour` bar damgasından gelir; profil saatleri UTC olduğu için broker
            # ofseti (MT5 sunucu saati) çıkarılır.
            _ph = SPREAD_PROFILE_HOURLY.get(sym)
            if _ph:
                _h_utc = int((hour - SPREAD_PROFILE_TZ_HOURS) % 24)
                if _h_utc in _ph:
                    spread_pips = float(_ph[_h_utc])
            is_commodity = ("XAU" in sym or "GOLD" in sym or "OIL" in sym)
            is_fx_major = sym in FX_MAJORS
            if sym == "BTCUSD" and TUN_BTC_MIN_SCORE > 0:
                base_req = TUN_BTC_MIN_SCORE
            elif is_commodity:
                base_req = 78.0
            elif is_fx_major and TUN_FX_MIN_SCORE > 0:
                base_req = TUN_FX_MIN_SCORE
            else:
                base_req = TUN_MIN_SCORE
            max_spread = 20.0 if ("BTC" in sym or "ETH" in sym) else TUN_MAX_SPREAD_FX
            close_now = closes[-1]

            for vname in (("NEW",) if TUN_SKIP_OLD else ("OLD", "NEW")):
                book = books[vname]
                tech = forex._compute_technical_indicators(closes, highs, lows, opens, sym,
                                                           include_momentum=(vname == "NEW"),
                                                           bar_times=btimes if vname == "NEW" else None)
                if not tech:
                    continue
                def emit(vname, action, score, mode_exits=None, entry_source=None, mode_tsb=0,
                         replace_symbol=False):
                    """Adayı ORTAK kapı zincirinden geçirir; geçerse candidates[vname]'e ekler.

                    2026-10-12 çoklu-kol: klasik radar VE --combined kolları aynı kapıları
                    (EV/spread/skor/seans/korelasyon) paylaşır — canlı motorun tek-bütçeli
                    davranışının replay paritesi. `continue` → `return` (aday başına erken çıkış).

                    2026-10-14 canlı-parite (yerinden etme): `replace_symbol=True` iken bu
                    sembolün MEVCUT adayları (klasik radar adayı dahil) kapı zincirine
                    GİRMEDEN ÖNCE düşürülür — canlı `forex.py` kol bloklarının
                    `candidates = [c for c in candidates if symbol != sym] + [yeni]`
                    satırının birebir karşılığı. Canlıda yerinden etme kapı zincirinden
                    önce olduğu için, kol adayı sonradan bir kapıda elenirse o sembol o
                    siklusta HİÇ aday taşımaz (klasik aday geri gelmez) — bu davranış
                    bilerek korunur.
                    """
                    book = books[vname]
                    atr_pips = tech["atr"] / pip_size if pip_size > 0 else 15.0
                    spec = forex.get_symbol_trading_specs(sym, atr_pips=atr_pips)
                    pip_val = _entry_pip_value(data, sym, ts, pip_size, spec["pip_val"])
                    if pip_val is None:
                        return
                    adx_halflot = False
                    score_half_flag = False
                    # Piyasa rejimi yalnızca NEW defteri için ve yalnızca bayrak açıkken
                    # hesaplanır: kapanmış barlar (bars[:ci]) → ortak market_regime kuralı.
                    regime_now = ""
                    regime_risk_mult = 1.0
                    btc_budget_factor = None
                    if vname == "NEW" and (TUN_REGIME_ADAPTIVE or TUN_REGIME_TAG):
                        regime_features = _regime_info(sym, bars, ci)
                        regime_now = str(regime_features.get("regime") or "UNKNOWN")
                    if replace_symbol:
                        candidates[vname] = [c for c in candidates[vname]
                                             if str(c.get("symbol", "")).upper() != sym.upper()]

                    s3_signal_atr_pips = (
                        _mini_atr_series(window)[-1] / pip_size
                        if pip_size > 0 and _s3_completion_exit(entry_source, sym) else 0.0
                    )

                    def cand(gate_note=None):
                        return {
                            "symbol": sym, "action": action, "score": score, "price": close_now,
                            "atr_pips": atr_pips, "pip_size": pip_size, "pip_val": pip_val,
                            "digits": spec["digits"], "spread_pips": spread_pips, "gate": gate_note,
                            "exits": mode_exits, "adx_halflot": adx_halflot, "score_halflot": score_half_flag,
                            "entry_source": entry_source,
                            "s3_signal_atr_pips": s3_signal_atr_pips,
                            "time_stop_bars": int(mode_tsb or 0),
                            "entry_ts": ts, "regime": regime_now, "risk_mult": regime_risk_mult,
                            "btc_budget_factor": btc_budget_factor,
                        }

                    # 2026-12-22 PİYASA REJİMİ ADAPTİF KAPISI (varsayılan kapalı).
                    # Canlı motordaki aynı `adaptive_decision` politikasını uygular.
                    if vname == "NEW" and TUN_REGIME_ADAPTIVE:
                        from backend.app import market_regime as _mr
                        _dec = _mr.adaptive_decision(entry_source, regime_now,
                                                     policy_name=TUN_REGIME_POLICY, symbol=sym,
                                                     trend_side=regime_features.get("trend_side"),
                                                     action=action, score=score,
                                                     s3_btc_budget_pct=TUN_S3_BTC_BUDGET_PCT)
                        if not _dec["allow"]:
                            blocked_events.append(("REJIM", cand("REJIM")))
                            return
                        btc_budget_factor = _dec.get("btc_budget_factor")
                        regime_risk_mult = float(_dec.get("risk_mult", 1.0) or 1.0)

                    # ---- Kapı zinciri (NEW: yeni kapılar da devrede; OLD: yalnız ortak kapılar) ----
                    if vname == "NEW" and TUN_COMBINED:
                        # 1) Günlük kâr kilidi veya gün sonu (23:40+ UTC) aktifse yeni giriş yok
                        if day_halted.get(day_id, False) or (hour == 23 and minute >= 40):
                            return
                        # 1b) Sembol Gün İçi Devre Kesici & Günlük Zarar Devre Kesici
                        cb_block, _ = forex.evaluate_intraday_circuit_breaker(
                            sym,
                            sym_day_sl.get((sym, day_id), 0),
                            sym_day_pnl.get((sym, day_id), 0.0),
                            day_realized_pnl.get(day_id, 0.0),
                            is_crypto=("BTC" in sym or "ETH" in sym),
                            max_day_loss_usd=(-75.0 if day_sl_count.get(day_id, 0) >= 3 else -150.0),
                        )
                        if cb_block:
                            return
                        # 2) Pazar gecesi FX açılış (20:00+ UTC) spread genişlemesi koruması: yalnız BTCUSD açık
                        if weekday == 6 and sym != "BTCUSD":
                            return
                        # 3) Rollover saatleri (21:00-22:59 UTC) hafta içi spread genişlemesi engeli
                        if not is_weekend and hour in (21, 22):
                            blocked_events.append(("SAAT", cand("SAAT")))
                            return
                        # 4) Varlık sınıfı seans likidite penceresi:
                        #    US30/NAS100 ve XAUUSD Londra açılışı öncesi (00:00-06:59 UTC) işlem açmaz
                        if not TUN_NO_SESSION:
                            if sym in INDEX_GATED and not (7 <= hour < 20):
                                blocked_events.append(("ISEANS", cand("ISEANS")))
                                return
                            if ("XAU" in sym or "GOLD" in sym) and not (7 <= hour < 20):
                                blocked_events.append(("SEANS", cand("SEANS")))
                                return
                        # Avrupa ve Kuzey Amerika çapraz kurları (EUR/GBP/CAD/CHF krosları, JPY hariç) Asya seansında (00:00-06:59 UTC) işlem açmaz
                            if (("EUR" in sym or "GBP" in sym or "CAD" in sym or "CHF" in sym)
                                    and "USD" not in sym and "JPY" not in sym) and not (7 <= hour < 20):
                                blocked_events.append(("SEANS", cand("SEANS")))
                                return
                        # 5) Aynı sembolde eşzamanlı tek pozisyon (3x piramit yığılma zararı engeli)
                        if any(p.symbol == sym for p in book.positions):
                            return
                    if vname == "NEW" and EV_GUARD:
                        ev_rows = [c["pnl_usd"] for c in book.closed
                                   if c["symbol"] == sym and c.get("closed_ts", 0.0) >= ts - EV_WINDOW_SEC]
                        ev_stats = {
                            "n": len(ev_rows),
                            "net": round(sum(ev_rows), 2),
                            "win_rate": round(100.0 * sum(1 for p in ev_rows if p >= 0) / len(ev_rows), 1) if ev_rows else 0.0,
                        }
                        ev_risk_floor = BALANCE * (forex.get_symbol_risk_pct(sym) / 100.0) * EV_LOSS_RISK_MULT
                        if forex.ev_guard_decision(ev_stats, EV_MIN_TRADES, EV_MAX_WIN_RATE, ev_risk_floor):
                            blocked_events.append(("EV", cand("EV")))
                            return
                    # BTC net-negatif pencere freni (canlı P0-3 ayarının replay karşılığı).
                    # EV kapısı kapalıyken de çalışır — BTC canlıda EV'den muaf tutulduğu için
                    # frenin tek başına etkisini ölçmek gerekiyor.
                    if vname == "NEW" and TUN_BTC_NETNEG_HOURS > 0 and sym == "BTCUSD":
                        nn_rows = [c["pnl_usd"] for c in book.closed
                                   if c["symbol"] == sym and c.get("closed_ts", 0.0) >= ts - TUN_BTC_NETNEG_HOURS * 3600.0]
                        if len(nn_rows) >= TUN_BTC_NETNEG_MIN and sum(nn_rows) < TUN_BTC_NETNEG_USD:
                            blocked_events.append(("BTCNEG", cand("BTCNEG")))
                            return
                    if vname == "NEW" and BLOCKED_HOURS and forex.is_entry_hour_blocked(hour, BLOCKED_HOURS):
                        blocked_events.append(("SAAT", cand("SAAT")))
                        return
                    if vname == "NEW":
                        veto = forex.dxy_entry_veto(sym, action, dxy_regime)
                        if veto == "dxy_conflict":
                            if TUN_GOLD_DXY_SOFT and ("XAU" in sym or "GOLD" in sym):
                                # XAUUSD: sert veto yerine ekstra skor eşiği (kategori bazlı yumuşatma)
                                weak_bump = TUN_GOLD_DXY_BUMP
                            else:
                                blocked_events.append(("DXY", cand("DXY")))
                                return
                        else:
                            weak_bump = 5.0 if veto == "dxy_strict_neutral" else 0.0
                    else:
                        weak_bump = 0.0

                    # 2026-10-17: Ekonomik Takvim Yön Kanıtı Kapısı (live forex.py:7802-7844 paritesi)
                    _news_bypass = False
                    if TUN_NEWS_BIAS and vname == "NEW":
                        nb_dir = news_bias_lookup.get((sym, ts), 0)
                        if nb_dir != 0:
                            act_dir = 1 if action == "BUY" else (-1 if action == "SELL" else 0)
                            if act_dir == nb_dir:
                                score = min(98.0, round(score + TUN_NEWS_SCORE_BUMP, 1))
                                if TUN_NEWS_BYPASS_FILTERS:
                                    _news_bypass = True
                            elif act_dir == -nb_dir:
                                score = max(30.0, round(score - 15.0, 1))
                                if TUN_NEWS_BLOCK_OPPOSING:
                                    blocked_events.append(("NEWS_OPPOSE", cand("NEWS_OPPOSE")))
                                    return

                    # 5c. Majör güçlendirme kapıları (2026-10-06 araştırma mekanizmaları, yalnız NEW):
                    # Asya seansı chop'u, ölü piyasa ve kovalama (EMA21 uzaması) girişleri eler.
                    # --gate-extras ile eklenen adaylar, --gold-session ile altın da kapsanır.
                    _gate_syms = sym in FX_MAJORS or sym in GATED_EXTRAS or (TUN_GOLD_SESSION and ("XAU" in sym or "GOLD" in sym))
                    _ext_syms = _gate_syms or (TUN_EXT_GATE_XG and ("XAU" in sym or "GOLD" in sym or "BTC" in sym))
                    # Dalga-2 modları KENDİ zaman/volatilite filtresini taşır (tokyo_fix 00:55,
                    # reopen 00:00, eurusd_tod saat-blokları, orb_filtered OR/ADR, squeeze_exp sıkışma)
                    # → majör saat + mutlak min-ATR kapıları bunları budamasın.
                    _mode_own_clock = TUN_ENTRY_MODE in ("eurusd_tod", "reopen_fade", "tokyo_fix",
                                                         "orb_filtered", "squeeze_exp")
                    if vname == "NEW" and _gate_syms and not _news_bypass:
                        if TUN_MAJOR_HOURS and not _mode_own_clock and not (TUN_MAJOR_HOURS[0] <= hour < TUN_MAJOR_HOURS[1]):
                            blocked_events.append(("SEANS", cand("SEANS")))
                            return
                        # Sembol bazli asgari ATR esigi (EURUSD/AUDUSD 1.5p, USDJPY/GBPUSD 2.0p)
                        sym_min_atr = TUN_MAJOR_MIN_ATR
                        if sym in ("EURUSD", "AUDUSD", "NZDUSD", "USDCHF", "EURGBP"):
                            sym_min_atr = min(TUN_MAJOR_MIN_ATR, 1.5) if TUN_MAJOR_MIN_ATR > 0 else 0.0
                        elif sym in ("USDJPY", "USDCAD", "GBPUSD"):
                            sym_min_atr = min(TUN_MAJOR_MIN_ATR, 2.0) if TUN_MAJOR_MIN_ATR > 0 else 0.0
                        if sym_min_atr > 0 and not _mode_own_clock and atr_pips < sym_min_atr:
                            blocked_events.append(("VOLATİLİTE", cand("VOLATİLİTE")))
                            return
                    if vname == "NEW" and _ext_syms and TUN_MAJOR_MAX_EXT > 0 and float(tech.get("ema21", 0.0)) > 0 and atr_pips > 0:
                        ext_atr = ((close_now - float(tech["ema21"])) if action == "BUY"
                                   else (float(tech["ema21"]) - close_now)) / (atr_pips * pip_size)
                        if ext_atr > TUN_MAJOR_MAX_EXT:
                            blocked_events.append(("UZAMA", cand("UZAMA")))
                            return
                    # 5d. BTC rejim kapıları (yalnız NEW): yapısal EMA200(1h) ve günlük VWAP yön hizası
                    if vname == "NEW" and sym == "BTCUSD":
                        if TUN_BTC_EMA200:
                            ema_val = btc_ema200_by_hour.get(int(ts // 3600) - 1)
                            if ema_val is not None and ((action == "BUY" and close_now <= ema_val) or (action == "SELL" and close_now >= ema_val)):
                                blocked_events.append(("REJIM", cand("REJIM")))
                                return
                        if TUN_BTC_VWAP:
                            vw = btc_vwap_by_ts.get(ts)
                            if vw is not None and ((action == "BUY" and close_now <= vw) or (action == "SELL" and close_now >= vw)):
                                blocked_events.append(("VWAP", cand("VWAP")))
                                return
                    # 5e. ABD endeks kapıları (yalnız NEW): seans likidite penceresi + açılış sürüşü teyidi
                    if vname == "NEW" and sym in INDEX_GATED:
                        if TUN_INDEX_HOURS is not None:
                            dt_min = hour * 60 + datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).minute
                            if not (TUN_INDEX_HOURS[0] <= dt_min < TUN_INDEX_HOURS[1]):
                                blocked_events.append(("ISEANS", cand("ISEANS")))
                                return
                        if TUN_INDEX_OPEN_DRIVE:
                            day_mod = int(ts % 86400)
                            if 48900 <= day_mod < 54000:  # 13:35-15:00 UTC — açılış penceresi
                                odir = open_drive_dir.get((sym, int(ts // 86400)))
                                if odir and ((action == "BUY" and odir < 0) or (action == "SELL" and odir > 0)):
                                    blocked_events.append(("ACILIS", cand("ACILIS")))
                                    return
                    if spread_pips > max_spread:
                        return  # ortak kapı — gölge izlenmez
                    req = base_req + weak_bump
                    if score < req:
                        return  # SKOR — sinyal taban eşiği, gölge izlenmez
                    if vname == "NEW" and TUN_ADX_MIN > 0 and (not TUN_ADX_MIN_SYMS or sym in TUN_ADX_MIN_SYMS) and float(tech.get("adx", 25.0)) < TUN_ADX_MIN:
                        if TUN_ADX_HALFLOT > 0:
                            adx_halflot = True  # engelleme yok — lot çarpanı ile sınıflandır (A/B/C lite)
                        else:
                            blocked_events.append(("ADX", cand("ADX")))
                            return
                    if vname == "NEW" and TUN_SCORE_HALF_BELOW > 0 and score < TUN_SCORE_HALF_BELOW:
                        score_half_flag = True  # engelleme yok — lot çarpanı ile sınıflandır (skor-bazlı A/B/C lite)
                    if vname == "NEW" and TUN_ST_FILTER:
                        st_dir = int(tech.get("supertrend_dir", 0))
                        # Canlı parite: `forex.py:1022` bu kaynakları ST kapısından
                        # muaf tutar (EAP/S3/FVG kendi yön motoru; squeeze_kc kanıtı ST kapalı
                        # alındı).
                        _st_exempt = (
                            entry_source == "ema_adx_pullback"
                            or str(entry_source or "").startswith("s3_")
                            or entry_source == "squeeze_kc"
                            or entry_source == "fvg_pullback"
                        )
                        if st_dir != 0 and not _st_exempt and ((action == "BUY" and st_dir < 0) or (action == "SELL" and st_dir > 0)):
                            blocked_events.append(("SUPERTREND", cand("SUPERTREND")))
                            return
                    # 7d. Varlık Sınıfı Akıllı Kalite Kalkanı (canlı forex.py:7992 paritesi)
                    if vname == "NEW" and not _news_bypass and not TUN_NO_QUALITY:
                        c_body = float(tech.get("body_ratio", 0.5) if tech.get("body_ratio") is not None else 0.5)
                        c_dist = float(tech.get("dist_ema21_pct", 0.0) if tech.get("dist_ema21_pct") is not None else 0.0)
                        c_chop = tech.get("chop_14") if not entry_source else None
                        c_ker = tech.get("ker_10") if not entry_source else None
                        if TUN_CHOP_MAX > 0 and c_chop is not None and float(c_chop) > TUN_CHOP_MAX:
                            blocked_events.append(("CHOP", cand("CHOP")))
                            return
                        ok_asset, _ = forex.asset_quality_gate(
                            sym, action, c_body, c_dist, float(tech.get("adx", 25.0)),
                            hour_utc=hour, chop_14=c_chop, ker_10=c_ker,
                        )
                        if not ok_asset:
                            blocked_events.append(("QUALITY", cand("QUALITY")))
                            return
                    # MTF trend kapısı (2026-10-08 araştırma): H1 EMA200 durumu tersse giriş yok
                    if vname == "NEW" and TUN_HTF_EMA200_GATE:
                        h1s = h1_ema_maps.get(sym, {}).get(int(ts // 3600), 0)
                        if h1s != 0 and ((action == "BUY" and h1s < 0) or (action == "SELL" and h1s > 0)):
                            blocked_events.append(("H1TREND", cand("H1TREND")))
                            return
                    # Göreli-ATR bandı (2026-10-08 araştırma): ölü piyasa (düşük) ve kaos (yüksek) elenir
                    if vname == "NEW" and TUN_REL_ATR_BAND and atr_pips > 0:
                        med = rel_atr_lookup.get(sym, {}).get(ts, 0.0)
                        if med > 0:
                            atr_price_now = atr_pips * pip_size
                            if atr_price_now < TUN_REL_ATR_LO * med or atr_price_now > TUN_REL_ATR_HI * med:
                                blocked_events.append(("RELATR", cand("RELATR")))
                                return
                    # "Trend bitti" dedektör kapıları (yalnız NEW):
                    # HTF  — 15M SuperTrend yönü tersse 5M sıçraması sayaç-trend girişidir (BTCUSD'de 15M EMA htf_trend kullanılır)
                    if vname == "NEW" and TUN_HTF_ALIGN:
                        if "BTC" in sym:
                            htf_tr = str(tech.get("htf_trend", "NEUTRAL"))
                            if (action == "BUY" and htf_tr == "BEARISH") or (action == "SELL" and htf_tr == "BULLISH"):
                                blocked_events.append(("HTF", cand("HTF")))
                                return
                        else:
                            d15 = htf_maps.get(sym, {}).get(int(ts // 900), 0)
                            if d15 != 0 and ((action == "BUY" and d15 < 0) or (action == "SELL" and d15 > 0)):
                                blocked_events.append(("HTF", cand("HTF")))
                                return
                    # IRAD — fiyat zirve/dibi yenilerken RSI teyit etmiyorsa (uyumsuzluk = tükenme)
                    if vname == "NEW" and TUN_DIV_GATE > 0:
                        div = div_maps.get(sym, {}).get(ts, 0)
                        if (action == "BUY" and div == 1) or (action == "SELL" and div == -1):
                            blocked_events.append(("IRAD", cand("IRAD")))
                            return
                    # SERI — sembol ardışık tam-SL kayıplarından sonra kısa süre yeni giriş almaz
                    if vname == "NEW" and TUN_LOSS_STREAK > 0 and ts < loss_cd_until.get(sym, 0.0):
                        blocked_events.append(("SERI", cand("SERI")))
                        return
                    bias = forex.get_usd_bias(sym, action)
                    if vname == "NEW" and bias != "USD_NEUTRAL":
                        pos_biases = [(p.symbol, forex.get_usd_bias(p.symbol, p.direction)) for p in book.positions]
                        ok, _r = corr.cluster_check(sym, bias, pos_biases)
                        if not ok:
                            blocked_events.append(("KORELASYON", cand("KORELASYON")))
                            return
                    _non_usd_fiat = {"EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD"}
                    if vname == "NEW" and TUN_COMBINED and len(sym) == 6 and sym.isalpha() and "USD" not in sym:
                        c_legs = {leg for leg in (sym[:3], sym[3:]) if leg in _non_usd_fiat}
                        shared_fx = next(
                            (p.symbol for p in book.positions
                             if p.symbol != sym and len(p.symbol) == 6 and p.symbol.isalpha()
                             and bool(c_legs & {p.symbol[:3], p.symbol[3:]})),
                            None,
                        )
                        if shared_fx:
                            blocked_events.append(("KORELASYON", cand("KORELASYON")))
                            return
                    same_dir = [p for p in book.positions if p.symbol == sym and p.direction == action]
                    if len(same_dir) >= MAX_PER_SYMBOL_DIR:
                        return
                    if same_dir:
                        # YAS — trend yaşlandıysa (5M ST flip'ten beri N bar geçtiyse) aynı yöne
                        # piramit yok; ilk giriş serbest. (Kayıp kümeleri tepedeki yığılmalardandı.)
                        if vname == "NEW" and TUN_PYR_AGE_MAX > 0:
                            d5, age5 = st_age_maps.get(sym, {}).get(ts, (0, 0))
                            if d5 != 0 and d5 == (1 if action == "BUY" else -1) and age5 > TUN_PYR_AGE_MAX:
                                blocked_events.append(("YAS", cand("YAS")))
                                return
                        if TUN_DCA and vname == "NEW":
                            return  # DCA: aynı yönde ek işlem yalnız katman mekanizmasından (kâr şartlı pyramid kapalı)
                        dir_pnl = sum(p.partial_realized_usd + float_pnl(p, close_now) for p in same_dir)
                        if dir_pnl < PYRAMID_MIN_PROFIT_USD:
                            return
                    if (sym, action) in last_entry_bar and idx - last_entry_bar[(sym, action)] < 1:
                        return
                    candidates[vname].append(cand())

                # Klasik radar kolu (her zaman açık). Tek-mod araştırması: --entry-mode.
                # Canlı forex.py:6567-6575 paritesi:
                # - mode_exclusive sembollerde (GBPJPY, EURJPY, CHFJPY) ham klasik radar kapalıdır (Donchian/FVG/Squeeze çalışır)
                # - CANLI_CLASSIC_SYMBOLS dışındaki semboller klasik radardan yalnız DSS A+ (CSM + HTF + Yapısal onay >= 80) ile girebilir.
                mode_applies = (TUN_ENTRY_MODE != "classic" and vname == "NEW"
                                and (not MODE_SYMBOLS or sym in MODE_SYMBOLS))
                if not mode_applies:
                    _ba = tech.get("action")
                    if _ba in ("BUY", "SELL"):
                        _allow = True
                        if vname == "NEW" and TUN_COMBINED:
                            if sym in forex.CANLI_MODE_EXCLUSIVE_SYMBOLS:
                                _allow = False
                            # Canlı forex.py:6643-6646 paritesi: Klasik radar adayları CANLI_CLASSIC_SYMBOLS içinde
                            # olmalı VEYA DSS A+ (Decision Support Score >= 80) kurumsal kurulumuna sahip olmalıdır.
                            elif sym not in forex.CANLI_CLASSIC_SYMBOLS:
                                csm_diff, _ = forex.get_symbol_csm_differential(sym, csm_data_now)
                                atr_p_now = tech["atr"] / pip_size if pip_size > 0 else 15.0
                                _dss_sc, _dss_tier = forex.calculate_dss_score(
                                    sym=sym,
                                    action=_ba,
                                    htf_trend=str(tech.get("htf_trend", "NEUTRAL")),
                                    csm_diff=csm_diff,
                                    rsi_5m=float(tech.get("rsi", 50.0)),
                                    macd_hist=float(tech.get("macd_hist", 0.0)),
                                    fvg_type=str(tech.get("fvg_type", "NONE")),
                                    supertrend_dir=int(tech.get("supertrend_dir", 0)),
                                    spread_pips=spread_pips,
                                    atr_pips=atr_p_now,
                                    adx=float(tech.get("adx", 25.0)),
                                    body_ratio=float(tech.get("body_ratio", 0.5)),
                                    dist_ema21_pct=float(tech.get("dist_ema21_pct", 0.0)),
                                    hour_utc=hour,
                                )
                                if _dss_tier != "A+":
                                    _allow = False

                        if _allow and vname == "NEW":
                            # 1) GOSTERGELER.HTML: Hull Hareketli Ortalaması (HMA 21) - Endeksler için sıfır-gecikmeli yön teyidi
                            if any(idx in sym for idx in ("NAS100", "US30", "USTEC")):
                                hma_vals = _HMA_CACHE.get(sym)
                                if hma_vals and ci - 1 < len(hma_vals) and ci - 2 >= 0:
                                    hma_now = hma_vals[ci - 1]
                                    hma_prev = hma_vals[ci - 2]
                                    hma_slope = hma_now - hma_prev
                                    if _ba == "BUY" and (close_now < hma_now or hma_slope < 0):
                                        _allow = False
                                    elif _ba == "SELL" and (close_now > hma_now or hma_slope > 0):
                                        _allow = False
                        if _allow:
                            emit(vname, _ba, float(tech["score"]))
                else:
                    _mc = _entry_mode_candidate(sym, ts, bars, ci, tech, pip_size)
                    if _mc is not None:
                        emit(vname, _mc["action"], 200.0, _mc.get("exits"), mode_tsb=_mc.get("time_stop_bars", 0))
                # 2026-10-12 ÇOKLU-KOL: canlı ayarlarındaki bağımsız kollar (yalnız NEW defteri).
                # 2026-10-14 canlı-parite: kollar canlı sırayla (donchian→…→squeeze_kc) emit
                # edilir ve `replace_symbol=True` ile aynı sembolün önceki adayını (klasik
                # radar adayı dahil) yerinden eder — canlı forex.py'nin kol bloklarındaki
                # `candidates = [c for c in candidates if symbol != sym] + [yeni]` paritesi.
                if TUN_COMBINED and vname == "NEW":
                    for _ac in _combined_arm_candidates(sym, ts, bars, ci, tech, pip_size):
                        emit("NEW", _ac["action"], 200.0, _ac.get("exits"), _ac.get("entry_source"),
                             mode_tsb=_ac.get("time_stop_bars", 0), replace_symbol=True)


        # 4) Skor sırasına göre açılış (eski USD-yön sayacı kaldırıldı — korelasyon kalkanı koruyor)
        break_gate_blocked = {}
        abstain_blocked = {}
        for vname, book in books.items():
            opened = 0
            for cand_d in sorted(candidates[vname], key=lambda x: -x["score"]):
                if len(book.positions) >= MAX_OPEN_POSITIONS or opened >= TRADES_PER_BAR_CAP:
                    break
                if vname == "NEW" and TUN_COMBINED:
                    if day_halted.get(day_id, False):
                        break
                    cur_realized = day_realized_pnl.get(day_id, 0.0)
                    if day_green_locked.get(day_id, False):
                        floor_usd = max(3.0 if is_weekend else 10.0, round(day_peak_pnl.get(day_id, 18.0) * 0.55, 2))
                        free_buf = cur_realized - floor_usd
                        if free_buf < (2.0 if is_weekend else 5.0) or len(book.positions) >= 1:
                            break
                        cand_d["max_risk_usd"] = round(free_buf * 0.45, 2)
                    elif not is_weekend and hour < 7:
                        if len(book.positions) >= 2:
                            break
                    elif not is_weekend and 7 <= hour < 20:
                        if hour < 11:
                            # Londra açılışı (07:00-10:59 UTC): sabah volatilite atağında tek işlem riskini $35 ile sınırla
                            cand_d["max_risk_usd"] = min(cand_d.get("max_risk_usd", 1000.0), 35.0)
                        if cur_realized < -20.0:
                            if len(book.positions) >= 2:
                                break
                            cand_d["max_risk_usd"] = min(cand_d.get("max_risk_usd", 1000.0), 35.0)
                            cand_d["risk_mult"] = 0.25
                        elif 16 <= hour < 20:
                            cand_d["risk_mult"] = min(cand_d.get("risk_mult", 1.0), 0.50)
                spec = forex.get_symbol_trading_specs(cand_d["symbol"], atr_pips=cand_d["atr_pips"])
                mx = cand_d.get("exits") if vname == "NEW" else None
                if mx:
                    # Özel kol çıkışları (FVG 1.8R, Donchian 2x/4x ATR, LB kutu, Squeeze KC, S3):
                    # Maliyet tabanı (4×spread+komisyon) altında kalmaması garanti edilir.
                    cost_sl, _, _ = compute_cost_aware_levels(cand_d, spec["sl_pips"], spec["tp_pips"])
                    sl_pips = max(float(mx["sl_pips"]), cost_sl) if TUN_COST_AWARE_EXITS else float(mx["sl_pips"])
                    tp_pips = float(mx["tp_pips"])
                    if tp_pips > 0 and sl_pips > float(mx["sl_pips"]) and float(mx["sl_pips"]) > 0:
                        tp_pips = round(sl_pips * (float(mx["tp_pips"]) / float(mx["sl_pips"])), 1)
                    partial = 0.0
                elif TUN_COST_AWARE_EXITS:
                    sl_pips, tp_pips, partial = compute_cost_aware_levels(cand_d, spec["sl_pips"], spec["tp_pips"])
                elif vname == "NEW":
                    mx = cand_d.get("exits")
                    if mx:
                        # Giriş-modu çıkışları: modun kendi SL/TP'si (ATR çıkış motoru devre dışı)
                        sl_pips, tp_pips, partial = mx["sl_pips"], mx["tp_pips"], 0.0
                    else:
                        sl_mult_eff = TUN_SL_ATR_MULT
                        if TUN_CRYPTO_SL_MULT > 0 and ("BTC" in cand_d["symbol"] or "ETH" in cand_d["symbol"]):
                            sl_mult_eff = TUN_CRYPTO_SL_MULT
                        levels = forex.get_atr_exit_levels(
                            cand_d["atr_pips"], spec["sl_pips"], spec["tp_pips"],
                            sl_atr_mult=sl_mult_eff, tp_atr_mult=TUN_TP_ATR_MULT, rr_floor=TUN_RR_FLOOR)
                        sl_pips, tp_pips = levels["sl_pips"], levels["tp_pips"]
                        partial = levels["first_target_pips"]
                else:
                    sl_pips, tp_pips, partial = spec["sl_pips"], spec["tp_pips"], 0.0
                if vname == "NEW" and TUN_CLOSE_CONFIRM:
                    # Kapanış-teyidi modu: hemen açılmaz; sonraki taze barın kapanışı yönü
                    # onaylarsa o barın kapanışından girilir (3-öncesi bloğu işler).
                    pending_confirm[vname].append({"cand": cand_d, "idx_signal": idx, "ci_signal": cursors[cand_d["symbol"]]})
                    continue
                # P1 YAPI KIRILMASI KAPISI (varsayılan KAPALI): kırılma sonrası
                # `TUN_BREAK_GATE_BARS` bar boyunca yeni giriş yok. Yalnız araştırma
                # bayrağıyla (`--break-gate-bars`) devreye girer.
                if vname == "NEW" and TUN_ABSTAIN_GATE and _abstain_blocks(book, cand_d["symbol"]):
                    abstain_blocked['n'] = abstain_blocked.get('n', 0) + 1
                    continue
                if vname == "NEW" and TUN_BREAK_GATE_BARS > 0:
                    _bsym = cand_d["symbol"]
                    # DİKKAT: `idx` ORTAK zaman çizgisidir; kırılma indeksi sembolün
                    # KENDİ bar listesinde. İkisini karşılaştırmak zaman çizgilerini
                    # karıştırıyordu (kapı fiilen hiç tetiklenmiyordu) → sembolün
                    # kendi imleci (`cursors[sym]`) kullanılır.
                    _bci = int(cursors.get(_bsym, idx))
                    _blast = _break_gate_state(_bsym, data.get(_bsym) or [], _bci)
                    if _blast is not None and 0 <= (_bci - _blast) < TUN_BREAK_GATE_BARS:
                        break_gate_blocked['n'] = break_gate_blocked.get('n', 0) + 1
                        continue
                pos = open_position(cand_d, sl_pips, tp_pips, partial, idx)
                if pos is None:
                    continue  # Risk kalkanı: en küçük mümkün lot bile sert risk sınırını aşıyor
                book.positions.append(pos)
                last_entry_bar[(cand_d["symbol"], cand_d["action"])] = idx
                opened += 1

        # 5) Gölge defterler: NEW'in yeni kapılarının reddettikleri (cap'li)
        for gate, cand_d in blocked_events:
            if gate not in SHADOW_GATES:
                continue
            sh = shadow_book.setdefault(gate, {"book": Book(f"SHADOW-{gate}"), "blocked": 0})
            sh["blocked"] += 1
            if len(sh["book"].positions) >= SHADOW_MAX_CONCURRENT:
                continue
            spec = forex.get_symbol_trading_specs(cand_d["symbol"], atr_pips=cand_d["atr_pips"])
            if TUN_COST_AWARE_EXITS:
                sl_pips, tp_pips, partial = compute_cost_aware_levels(cand_d, spec["sl_pips"], spec["tp_pips"])
            else:
                levels = forex.get_atr_exit_levels(
                    cand_d["atr_pips"], spec["sl_pips"], spec["tp_pips"],
                    sl_atr_mult=TUN_SL_ATR_MULT, tp_atr_mult=TUN_TP_ATR_MULT, rr_floor=TUN_RR_FLOOR)
                sl_pips, tp_pips, partial = levels["sl_pips"], levels["tp_pips"], levels["first_target_pips"]
            spos = open_position(cand_d, sl_pips, tp_pips, partial, idx)
            if spos is not None:
                sh["book"].positions.append(spos)

        if idx % 300 == 0:
            old_txt = (f"OLD: {len(books['OLD'].closed)} işlem ${books['OLD'].balance:+.2f} | "
                       if "OLD" in books else "")
            print(f"  ... bar {idx}/{len(common_ts)} | {old_txt}"
                  f"NEW: {len(books['NEW'].closed)} işlem ${books['NEW'].balance:+.2f}")

    # 6) Kalan pozisyonları kapat — pencere tanımlıysa pencere içi son bar fiyatıyla
    for book in list(books.values()) + [sh["book"] for sh in shadow_book.values()]:
        for pos in list(book.positions):
            bars_sym = data[pos.symbol]
            last_bar = bars_sym[-1]
            if entry_end_ts is not None:
                for b in reversed(bars_sym):
                    if b[0] < entry_end_ts:
                        last_bar = b
                        break
            reason = "EOM" if entry_end_ts is None else "HAFTA_KAPANIS"
            close_position(book, pos, reason, last_bar[4], closed_ts=last_bar[0])
        book.positions = []

    if orig_dxy is not None:
        forex._TECHNICAL_CACHE["DXY"] = orig_dxy
    else:
        forex._TECHNICAL_CACHE.pop("DXY", None)

    report: Dict[str, Any] = {"days": days, "bars": len(common_ts), "variants": {}, "gate_attribution": {}}
    if entry_start_ts or entry_end_ts:
        report["entry_window"] = {
            "start_ts": entry_start_ts,
            "end_ts": entry_end_ts,
            "start": datetime.datetime.fromtimestamp(entry_start_ts, datetime.timezone.utc).isoformat() if entry_start_ts else None,
            "end": datetime.datetime.fromtimestamp(entry_end_ts, datetime.timezone.utc).isoformat() if entry_end_ts else None,
        }
    for vname, book in books.items():
        wins = sum(1 for t in book.closed if t["pnl_usd"] >= 0)
        n = len(book.closed)
        gross_profit = sum(t["pnl_usd"] for t in book.closed if t["pnl_usd"] >= 0)
        gross_loss = abs(sum(t["pnl_usd"] for t in book.closed if t["pnl_usd"] < 0))
        pf = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0)
        daily: Dict[str, float] = {}
        daily_stats: Dict[str, Dict[str, Any]] = {}
        for t in book.closed:
            if not t.get("closed_ts"):
                continue
            d = datetime.datetime.fromtimestamp(t["closed_ts"], datetime.timezone.utc).strftime("%Y-%m-%d")
            daily[d] = round(daily.get(d, 0.0) + t["pnl_usd"], 2)
            ds = daily_stats.setdefault(d, {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0, "gw": 0.0, "gl": 0.0})
            ds["trades"] += 1
            if t["pnl_usd"] >= 0:
                ds["wins"] += 1
                ds["gw"] += t["pnl_usd"]
            else:
                ds["losses"] += 1
                ds["gl"] += abs(t["pnl_usd"])
            ds["pnl"] = round(ds["pnl"] + t["pnl_usd"], 2)
        for d, ds in daily_stats.items():
            ds["win_rate"] = round(100.0 * ds["wins"] / ds["trades"], 1) if ds["trades"] else 0.0
            ds["gw"] = round(ds["gw"], 2)
            ds["gl"] = round(ds["gl"], 2)
        var = {
            "trades": n,
            "win_rate": round(100 * wins / n, 1) if n else 0.0,
            "net_pnl_usd": round(book.realized, 2),
            "avg_pnl_usd": round(book.realized / n, 3) if n else 0.0,
            "profit_factor": pf,
            "balance": book.balance,
            "per_symbol": book.per_symbol,
            "daily_pnl": dict(sorted(daily.items())),
            "daily_stats": dict(sorted(daily_stats.items())),
            "closed": book.closed,
        }
        by_reason: Dict[str, Dict[str, float]] = {}
        for t in book.closed:
            r = "TRAIL" if t.get("trail") else str(t["reason"])
            st_r = by_reason.setdefault(r, {"n": 0, "pnl_usd": 0.0})
            st_r["n"] = int(st_r["n"]) + 1
            st_r["pnl_usd"] = round(st_r["pnl_usd"] + t["pnl_usd"], 2)
        var["exit_reasons"] = by_reason
        if vname == "NEW" and eq_new:
            peak = eq_new[0]
            max_dd = 0.0
            for e in eq_new:
                peak = max(peak, e)
                max_dd = max(max_dd, peak - e)
            var["max_drawdown_usd"] = round(max_dd, 2)
            var["equity_start"] = round(eq_new[0], 2)
            var["equity_end"] = round(eq_new[-1], 2)
        report["variants"][vname] = var
    for gate, sh in shadow_book.items():
        n = len(sh["book"].closed)
        pnl = round(sum(c["pnl_usd"] for c in sh["book"].closed), 2)
        wins = sum(1 for c in sh["book"].closed if c["pnl_usd"] >= 0)
        report["gate_attribution"][gate] = {
            "blocked": sh["blocked"],
            "shadow_trades": n,
            "shadow_win_rate": round(100 * wins / n, 1) if n else 0.0,
            "shadow_pnl_usd": pnl,
        }
    return report


def fetch_btc_volume_map(days: int = 32) -> Dict[float, float]:
    """Yahoo BTC-USD 5m hacim serisi (ts -> volume) — VWAP kapısı için; disk önbellekli."""
    cache = os.path.join(ROOT, "outputs", f"btc_volume_{days}d.json")
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            return {float(k): float(v) for k, v in json.load(f).items()}
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/BTC-USD?interval=5m&range={days}d"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=25) as resp:
        d = json.loads(resp.read().decode("utf-8"))
    res = d["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    ts = res.get("timestamp", [])
    vol = q.get("volume", [])
    out = {float(ts[i]): float(vol[i]) for i in range(min(len(ts), len(vol))) if vol[i] is not None}
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(out, f)
    return out


def _load_btc_volume_map() -> Dict[float, float]:
    try:
        return fetch_btc_volume_map(32)
    except Exception as exc:
        print(f"[UYARI] BTC hacim verisi alınamadı — VWAP kapısı etksiz: {exc}")
        return {}


def _bar_index_at_or_before(bars: List[Tuple], ts: float) -> Optional[int]:
    lo, hi = 0, len(bars) - 1
    if not bars or bars[0][0] > ts:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if bars[mid][0] <= ts:
            lo = mid
        else:
            hi = mid - 1
    return lo


def main():
    global TUN_MIN_SCORE, TUN_SL_ATR_MULT, TUN_TP_ATR_MULT, TUN_RR_FLOOR, TUN_HEADROOM_FOREX
    global TUN_ADX_MIN, TUN_CHOP_MAX, TUN_ADX_MIN_SYMS, TUN_ADX_HALFLOT, TUN_CLOSE_CONFIRM, TUN_ST_FILTER, BLOCKED_HOURS, EV_GUARD
    global TUN_ST_EXEMPT_ARMS
    global TUN_SCORE_HALF_BELOW, TUN_SCORE_HALF_MULT
    global TUN_FX_MIN_SCORE, TUN_GOLD_DXY_SOFT, TUN_GOLD_DXY_BUMP, EV_WINDOW_SEC, EV_MAX_WIN_RATE
    global TUN_CHANDLIER, TUN_MAJOR_HOURS, TUN_MAJOR_MIN_ATR, TUN_MAJOR_MAX_EXT, GATED_EXTRAS
    global TUN_GOLD_SESSION, TUN_BTC_EMA200, TUN_BTC_VWAP, TUN_CRYPTO_SL_MULT, TUN_BTC_MIN_SCORE, TUN_TP_MODE
    global TUN_GOLD_VOL_EXITS, TUN_VOL_BE_MULT, TUN_VOL_TRAIL_MULT, TUN_VOL_TRAIL_FLOOR
    global TUN_ADX_TRAIL, TUN_ADX_TREND_LEVEL, TUN_ADX_TREND_MULT, TUN_ADX_CHOP_MULT
    global TUN_TP_RATCHET, TUN_TP_RATCHET_GAP_ATR
    global TUN_BE_USD_GOLD, TUN_BE_RATIO_GOLD, TUN_BE_PIP_FIXED_GOLD
    global TUN_INDEX_HOURS, TUN_INDEX_OPEN_DRIVE
    global TUN_DCA, TUN_DCA_DIST_FRAC, TUN_DCA_LOT_MULT, TUN_DCA_TP_USD, TUN_DCA_SL_USD
    global TUN_DCA_BUFFER_USD, TUN_DCA_LEVEL_CHECK, TUN_DCA_LEVEL_TOL_ATR
    global TUN_DCA_MAX_LAYERS, TUN_DCA_DIST_STEP
    global RSI2_ENABLED, RSI2_ENTRY, RSI2_EXIT, FADE_ENABLED, FADE_K_ATR, FADE_EARLY_ONLY
    parser = argparse.ArgumentParser(description="Forex replay A/B (eski vs yeni algoritma)")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--cache", default="")
    parser.add_argument("--source", choices=["auto", "db", "cache"], default="auto",
                        help="Mum kaynağı: auto (DB varsa DB, yoksa JSON önbellek/Yahoo — VARSAYILAN) | "
                             "db (yalnız PostgreSQL historical_candles; MT5 köprüsü besler) | cache (eski JSON yolu)")
    parser.add_argument("--out", default=os.path.join(ROOT, "outputs", "forex_replay_7d_report.json"))
    parser.add_argument("--window", choices=["full", "recent", "prior"], default="full",
                        help="recent: son 7 gün (in-sample) | prior: önceki 7 gün (out-of-sample)")
    parser.add_argument("--start", default="", help="Giriş penceresi başlangıcı (YYYY-MM-DD, UTC) — window'u geçersiz kılar")
    parser.add_argument("--end", default="", help="Giriş penceresi sonu, dahil değil (YYYY-MM-DD, UTC)")
    parser.add_argument("--symbols", default="", help="Virgüllü sembol filtresi (örn: XAUUSD,US30,NAS100) — yalnız bu semboller işlenir")
    parser.add_argument("--add-symbols", default="", help="Virgüllü ek aday semboller (örn: XAGUSD,USOIL,GBPJPY) — izin listesine EKLENİR (test-only)")
    parser.add_argument("--exclude-symbols", default="", help="Virgüllü hariç tutulacak semboller (örn: XAUUSD,BTCUSD) — izole FX defteri için")
    parser.add_argument("--spread-profile", default="", help="JSON spread profili: sembol başına gerçek spread (pip); örn outputs/fx_spread_reality.json")
    parser.add_argument("--bar-tz-offset", type=float,
                        help="DB kaynak saatinin UTC farkı. Örnek: broker UTC+2 için 2, UTC için 0.")
    parser.add_argument("--cache-tz-offset", type=float,
                        help="Saat dilimi kaydı olmayan eski JSON önbelleğinin UTC farkı.")
    parser.add_argument("--donchian-max-per-day", type=int, default=2,
                        help="donchian_adx: yön başına günde azami giriş (canlı varsayılan 2; 0 = sınırsız). "
                             "Frekans-kâr A/B'si için.")
    parser.add_argument("--jpy-spec-atr", action="store_true",
                        help="JPY çiftlerinde spec SL/TP'sini ATR ile genişlet (JPY dışı FX dallarıyla aynı kural). "
                             "Verilmezse eski davranış (8/20 sabit) — R:R çökmesi sürer.")
    parser.add_argument("--interval", default="5m", help="Bar zaman dilimi (5m / 15m — Aşama 3 merdiven testi; 15m'de HTF ≈ 45m olur)")
    parser.add_argument("--entry-mode", default="classic", choices=["classic", "london_breakout", "pullback", "donchian_adx", "donchian_pure", "squeeze", "nr7", "orb_ny", "eurusd_tod", "orb_filtered", "squeeze_exp", "reopen_fade", "tokyo_fix", "ema_adx_pullback", "supertrend_rsi", "bb_bandwalk", "london_sign", "squeeze_kc"], help="Giriş algoritması: classic = mevcut skor sistemi; diğerleri giriş-kalibrasyonu araştırma adayları")
    parser.add_argument("--lb-box-end", type=int, default=7, help="London breakout kutu bitiş saati (UTC)")
    parser.add_argument("--lb-entry-end", type=int, default=11, help="London breakout tetik penceresi bitiş saati (UTC)")
    parser.add_argument("--lb-sl-frac", type=float, default=0.5, help="LB SL = kutu yüksekliği × bu oran")
    parser.add_argument("--lb-tp-r", type=float, default=1.5, help="LB TP = SL × bu R katı")
    parser.add_argument("--lb-min-box-atr", type=float, default=0.0, help="Min kutu yüksekliği (×ATR; 0 = kapalı)")
    parser.add_argument("--eap-adx-min", type=float, default=25.0, help="ema_adx_pullback: ADX(14) esigi (spesifikasyon 25)")
    parser.add_argument("--eap-touch-atr", type=float, default=0.30, help="ema_adx_pullback: EMA21'e degme toleransi (x ATR)")
    parser.add_argument("--eap-sl-atr", type=float, default=1.5, help="ema_adx_pullback: SL (x ATR(14))")
    parser.add_argument("--eap-tp-atr", type=float, default=2.0, help="ema_adx_pullback: TP (x ATR(14)); 0 = sabit TP yok (trailing)")
    parser.add_argument("--eap-max-per-day", type=int, default=0, help="ema_adx_pullback: gun basina azami giris (0 = sinirsiz)")
    # ---- goose AI stratejileri #3 / #4 (2026-10-08 kural seti) ----
    parser.add_argument("--srp-rsi-lo", type=float, default=40.0, help="supertrend_rsi: long pullback band alt siniri (40-50 bandi)")
    parser.add_argument("--srp-adx-min", type=float, default=25.0, help="supertrend_rsi: ADX esigi (0 = kapali; spec: opsiyonel ama onerilir)")
    parser.add_argument("--srp-no-ema200", action="store_true", help="supertrend_rsi: EMA200 tarafi filtresini kapat (spec: acik)")
    parser.add_argument("--srp-sl-atr", type=float, default=1.5, help="supertrend_rsi: SL (x ATR14)")
    parser.add_argument("--srp-tp-atr", type=float, default=2.0, help="supertrend_rsi: TP (x ATR14); 0 = TP yok (--st-flip-exit ile ST cevirince cik)")
    parser.add_argument("--srp-max-per-day", type=int, default=0, help="supertrend_rsi: gun basina azami giris (0 = sinirsiz)")
    parser.add_argument("--bbw-walk-n", type=int, default=8, help="bb_bandwalk: walk tespit penceresi (bar)")
    parser.add_argument("--bbw-walk-touch", type=int, default=3, help="bb_bandwalk: pencerede min bant temas sayisi")
    parser.add_argument("--bbw-adx-min", type=float, default=25.0, help="bb_bandwalk: ADX esigi (0 = kapali)")
    parser.add_argument("--bbw-no-ema200", action="store_true", help="bb_bandwalk: EMA200 tarafi filtresini kapat (spec: acik)")
    parser.add_argument("--bbw-sqz-pct", type=float, default=40.0, help="bb_bandwalk: BBW bu persentilin altindaysa squeeze -> giris yok (0 = kapali)")
    parser.add_argument("--bbw-sl-atr", type=float, default=1.5, help="bb_bandwalk: min SL (x ATR14)")
    parser.add_argument("--bbw-tp-atr", type=float, default=0.0, help="bb_bandwalk: sabit TP (x ATR14); 0 = TP yok (orta-bant/karsi-bant cikisi)")
    parser.add_argument("--bbw-no-exit-mid", action="store_true", help="bb_bandwalk: orta-bant kapanis cikisini kapat")
    parser.add_argument("--bbw-no-exit-opp", action="store_true", help="bb_bandwalk: karsi-bant dokunus cikisini kapat")
    parser.add_argument("--pb-adx-min", type=float, default=20.0, help="Pullback modu ADX eşiği")
    parser.add_argument("--da-adx-min", type=float, default=18.0, help="Donchian+ADX modu ADX eşiği")
    parser.add_argument("--da-sl-atr", type=float, default=2.0, help="Donchian+ADX modu SL (× ATR)")
    parser.add_argument("--da-tp-atr", type=float, default=4.0, help="Donchian+ADX modu TP (× ATR)")
    parser.add_argument("--mode-sl-atr", type=float, default=2.0, help="Yeni modlar (donchian_pure/squeeze/nr7) SL (× ATR)")
    parser.add_argument("--mode-tp-atr", type=float, default=0.0, help="Yeni modlar TP (× ATR; 0 = sabit TP yok → --chandelier trailing çıkar)")
    parser.add_argument("--squeeze-bb-pct", type=float, default=20.0, help="Squeeze modu: bandwidth persentil eşiği (alt = sıkışma)")
    parser.add_argument("--squeeze-bb-period", type=int, default=20, help="Squeeze modu Bollinger periyodu")
    parser.add_argument("--sqz-kc-mult", type=float, default=1.5, help="squeeze_kc: Keltner ATR çarpanı (spec 1.5)")
    parser.add_argument("--sqz-kc-bb-mult", type=float, default=2.0, help="squeeze_kc: Bollinger std-dev çarpanı (spec 2.0)")
    parser.add_argument("--sqz-kc-period", type=int, default=20, help="squeeze_kc: BB/Keltner periyodu (spec 20)")
    parser.add_argument("--sqz-kc-mom-min", type=float, default=0.0, help="squeeze_kc: momentum |.| onay eşiği (0 = kapalı)")
    parser.add_argument("--sqz-kc-tp-r", type=float, default=2.0, help="squeeze_kc: TP = SL × bu R katı (0 = trail)")
    parser.add_argument("--nr7-n", type=int, default=7, help="NR7 modu: en dar aralık penceresi (bar)")
    parser.add_argument("--nr7-adx-min", type=float, default=18.0, help="NR7 modu ADX eşiği (0 = kapalı)")
    parser.add_argument("--orb-box-start", type=int, default=7, help="ORB kutusu başlangıç saati UTC (London)")
    parser.add_argument("--orb-box-end", type=int, default=13, help="ORB kutusu bitiş saati UTC")
    parser.add_argument("--orb-entry-start", type=int, default=13, help="ORB tetik penceresi başlangıç saati UTC")
    parser.add_argument("--orb-entry-end", type=int, default=16, help="ORB tetik penceresi bitiş saati UTC")
    parser.add_argument("--orb-min-atr", type=float, default=0.0, help="ORB kutu yüksekliği / ATR alt sınırı (0 = kapalı)")
    parser.add_argument("--orb-max-atr", type=float, default=0.0, help="ORB kutu yüksekliği / ATR üst sınırı (0 = kapalı)")
    parser.add_argument("--orb-sl-frac", type=float, default=0.5, help="ORB SL = kutu yüksekliği × bu oran")
    parser.add_argument("--orb-tp-r", type=float, default=1.5, help="ORB TP = SL × bu R katı; 0 = sabit TP yok → trail-ride (chandelier)")
    parser.add_argument("--orb-hold-h", type=float, default=0.0, help="ORB trail-ride: girişten bu saat sonra zorla kapat (EoD; 0 = kapalı)")
    parser.add_argument("--ls-symbols", default="", help="london_sign modu sembolleri (virgüllü; boş = tümü)")
    parser.add_argument("--ls-sign", default="07:00-07:30", help="london_sign: sign penceresi (UTC aralığı)")
    parser.add_argument("--ls-entry", default="07:30-08:00", help="london_sign: giriş penceresi (UTC aralığı)")
    parser.add_argument("--ls-hold-h", type=float, default=8.0, help="london_sign: girişten bu saat sonra EoD çıkışı")
    parser.add_argument("--ls-sl-atr", type=float, default=1.5, help="london_sign: SL (× ATR(14)); TP yok → trail")
    # ---- Dalga-2 aday parametreleri ----
    parser.add_argument("--tod-long-hours", default="12-16", help="eurusd_tod: long (USD saatleri) UTC aralığı")
    parser.add_argument("--tod-short-hours", default="7-11", help="eurusd_tod: short (EUR saatleri) UTC aralığı")
    parser.add_argument("--orb15-or-adr-lo", type=float, default=0.05, help="orb_filtered: OR/ADR alt sınır")
    parser.add_argument("--orb15-or-adr-hi", type=float, default=0.25, help="orb_filtered: OR/ADR üst sınır")
    parser.add_argument("--orb15-min-adr", type=float, default=25.0, help="orb_filtered: ADR tabanı (pip)")
    parser.add_argument("--orb15-sessions", default="7,13", help="orb_filtered: seans açılış saatleri UTC")
    parser.add_argument("--orb15-max-hold", type=float, default=4.0, help="orb_filtered: time-exit (saat)")
    parser.add_argument("--sqx-comp-pct", type=float, default=20.0, help="squeeze_exp: sıkışma persentili")
    parser.add_argument("--sqx-no-htf", action="store_true", help="squeeze_exp: HTF trend yön filtresi kapalı")
    parser.add_argument("--reopen-min-gap", type=float, default=1.0, help="reopen_fade: min gap (pip)")
    parser.add_argument("--tfix-gotobi-only", action="store_true", help="tokyo_fix: yalnız gotobi/ay-sonu günleri")
    parser.add_argument("--tfix-window", type=int, default=5, help="tokyo_fix: fix öncesi/sonrası pencere (dk)")
    parser.add_argument("--htf-ema200-gate", action="store_true", help="H1 EMA200 MTF trend kapısı: ters yönde 5m girişi engelle (2026-10-08 araştırma)")
    parser.add_argument("--rel-atr-band", action="store_true", help="Göreli-ATR bandı: ATR kendi medyanının [LO,HI] katı dışındaysa giriş yok")
    parser.add_argument("--rel-atr-lo", type=float, default=0.8, help="Göreli-ATR alt sınırı (× medyan)")
    parser.add_argument("--rel-atr-hi", type=float, default=3.0, help="Göreli-ATR üst sınırı (× medyan)")
    parser.add_argument("--rel-atr-lookback", type=int, default=576, help="Göreli-ATR medyan penceresi (bar)")
    parser.add_argument("--flat-16", action="store_true", help="16:00 UTC'de FX pozisyonlarını zorla kapat (araştırma: NY öğleden sonrası negatif) — yalnız FX çiftleri")
    parser.add_argument("--mode-symbols", default="", help="Giriş modunun uygulanacağı semboller (virgüllü; boş = tümüne). Diğer semboller classic motorla kalır — ör. XAU/BTC bozulmadan yalnız denenen çiftlerde mod")
    parser.add_argument("--combined", action="store_true", help="2026-10-12 ÇOKLU-KOL (canlı-parite): --arm-symbols ile tanımlı bağımsız kolları (S3/LB/EAP/Donchian) klasik radarın YANINDA üret; hepsi aynı kapı zincirini paylaşır")
    parser.add_argument("--arm-symbols", default="",
                        help="Çoklu-kol sembol tarifi: 's3_5m=XAUUSD;s3_15m=XAUUSD,BTCUSD,US30,GBPUSD;ema_adx_pullback=XAUUSD;london_breakout=XAUUSD,GBPUSD,USDJPY,BTCUSD,USDCHF,US30;donchian_adx=XAUUSD'. Canlı varsayılanları birebir budur.")
    parser.add_argument("--gate-extras", default="", help="Virgüllü: --add-symbols ile eklenen sembollerden majör kapılarına (seans+minATR) tabi tutulacaklar")
    parser.add_argument("--all-symbols", action="store_true", help="Tüm veri kümesindeki sembollerde çalış (allowed_symbols kısıtını kaldır)")
    parser.add_argument("--balance", type=float, default=10000.0, help="Başlangıç bakiyesi USD")
    parser.add_argument("--min-score", type=float, default=75.0)
    parser.add_argument("--sl-mult", type=float, default=1.5)
    parser.add_argument("--tp-mult", type=float, default=1.4)
    parser.add_argument("--rr-floor", type=float, default=1.5)
    parser.add_argument("--headroom", type=float, default=3.5)
    parser.add_argument("--adx-min", type=float, default=20.0, help="ADX eşiği (varsayılan 20.0: testere kalkanı)")
    parser.add_argument("--adx-syms", default="", help="ADX kalkanını yalnız bu sembollere uygula (virgüllü; boş = tümü)")
    parser.add_argument("--adx-halflot", type=float, default=0.0, help=">0: ADX eşiği altı adaylar engellenmez, lot bu çarpanla alınır (örn. 0.5)")
    parser.add_argument("--close-confirm", action="store_true", help="Kapanış teyidi: aday sonraki barın yön onayı bekler, giriş onay barının kapanışından")
    parser.add_argument("--score-half-below", type=float, default=0.0, help=">0: radar skoru bu eşiğin altındaki adayların lotu küçültülür (skor-bazlı A/B/C lite)")
    parser.add_argument("--score-half-mult", type=float, default=0.5, help="skor-bazlı yarım lot çarpanı")
    parser.add_argument("--btc-netneg-hours", type=float, default=0.0, help=">0: BTC net-negatif pencere freni (saat; canlı varsayılan 6.0)")
    parser.add_argument("--btc-netneg-min", type=int, default=6, help="BTC net-negatif freni için pencerede gereken min işlem")
    parser.add_argument("--btc-netneg-usd", type=float, default=0.0, help="BTC net-negatif freni eşiği (USD); pencere net'i bunun altındaysa dinlenir")
    parser.add_argument("--st-filter", action="store_true", help="SuperTrend yön teyidini aç")
    parser.add_argument("--st-exempt-arms", action="store_true",
                        help="Canlı parite: EAP/S3/squeeze_kc adaylarını SuperTrend kapısından muaf tut (forex.py:6212-6215; --st-filter ile birlikte anlamlı)")
    parser.add_argument("--hours", default="", help="Engellenecek UTC saatleri, virgüllü (örn 5,15)")
    parser.add_argument("--no-ev-guard", action="store_true", help="Sembol EV kalkanını kapat")
    parser.add_argument("--no-be", action="store_true", help="BE kilidini tamamen kapat (BE-istismarı testi; trailing bağımsız çalışır)")
    parser.add_argument("--be-trigger", default="union",
                        choices=["union", "usd", "dollar", "max_r", "max_atr", "max_r_atr", "min_r_atr"],
                        help="BE tetik formülü: union (replay varsayılanı: $1+hurdle VEYA eff_be) | "
                             "dollar (yalnız $1+hurdle) | max_r / max_atr / max_r_atr (canlı formül) | "
                             "min_r_atr (ılımlı taban: 0.25R + 0.35ATR)")
    parser.add_argument("--be-atr-mult", type=float, default=0.5, help="max_atr/max_r_atr ATR taban çarpanı (canlı 0.5)")
    parser.add_argument("--fx-min-score", type=float, default=0.0, help="FX majörleri için ayrı skor eşiği (0 = min_score ile aynı)")
    parser.add_argument("--gold-dxy-soft", action="store_true", help="(Eski) XAUUSD DXY vetosunu +skora indirmek için — canlıda artık XAUUSD tamamen muaf, etki etmez")
    parser.add_argument("--gold-dxy-bump", type=float, default=5.0, help="XAUUSD DXY yumuşatma ekstra skoru")
    parser.add_argument("--ev-window", type=float, default=24.0, help="EV kalkanı bakış penceresi (saat)")
    parser.add_argument("--ev-wr", type=float, default=45.0, help="EV kronik kayıp WR eşiği (%%) — canlı default 45")
    parser.add_argument("--st-period", type=int, default=10, help="SuperTrend period (canlı default 10)")
    parser.add_argument("--st-mult", type=float, default=3.0, help="SuperTrend ATR çarpanı (canlı default 3.0)")
    parser.add_argument("--wilder-atr", action="store_true", help="#15: ATR'yi Wilder yumuşatmasıyla hesapla (ARTIK VARSAYILAN; geriye dönük uyumluluk için duruyor)")
    parser.add_argument("--plain-atr", action="store_true", help="#15 A/B kolu: eski düz 14-ortalama ATR davranışına dön")
    parser.add_argument("--gold-session", action="store_true", help="Altın için de majör seans penceresini uygula (7-20 UTC)")
    parser.add_argument("--btc-ema200", action="store_true", help="BTC girişlerine EMA200(1h) rejim kapısı")
    parser.add_argument("--btc-vwap", action="store_true", help="BTC girişlerine günlük VWAP kapısı (hacim verisi çeker)")
    parser.add_argument("--crypto-sl-mult", type=float, default=0.0, help="Kripto özel SL ATR çarpanı (0 = global)")
    parser.add_argument("--btc-min-score", type=float, default=0.0, help="BTC özel skor eşiği (0 = global min_score)")
    parser.add_argument("--no-tp-on-trail", action="store_true", help="Trailing aktiflenince sabit TP emri çekilir — muhafazakâr model (aktifleşen barda TP geçerli)")
    parser.add_argument("--no-tp-on-trail-live", action="store_true", help="Trailing aktiflenince TP çekilir — canlıya yakın model (aktifleşen barda da geçersiz; MODIFY_SLTP saniyeler içinde etkili olur)")
    parser.add_argument("--no-tp-crypto", action="store_true", help="TP yalnız BTC/ETH'de kapalı")
    parser.add_argument("--no-tp", action="store_true", help="Sabit TP tamamen kapalı (aşırı uç kontrolü)")
    parser.add_argument("--adx-trail", action="store_true", help="ADX-rejimli dinamik trailing: ADX>eşik → trail×trend-mult (geniş), altı → chop-mult")
    parser.add_argument("--adx-trend-level", type=float, default=25.0, help="ADX trend eşiği (üstü = trend rejimi)")
    parser.add_argument("--adx-trend-mult", type=float, default=2.0, help="Trend rejiminde trail mesafe çarpanı (geniş = koştur)")
    parser.add_argument("--adx-chop-mult", type=float, default=1.0, help="Chop rejiminde trail mesafe çarpanı (1.0 = spec)")
    parser.add_argument("--tp-ratchet", action="store_true", help="TP-ratchet: trailing yükseldikçe TP yukarı kayar (silinmez)")
    parser.add_argument("--tp-ratchet-gap-atr", type=float, default=0.0, help="Ratchet hedefi trail seviyesinin üstüne ek ATR-katı (0 = trail seviyesi)")
    parser.add_argument("--gold-vol-exits", action="store_true", help="Altında BE tetiği ve trailing mesafesi giriş-ATR'ine göre ölçeklenir")
    parser.add_argument("--vol-be-mult", type=float, default=0.8, help="BE tetik tabanı çarpanı (× giriş-ATR, pip)")
    parser.add_argument("--vol-trail-mult", type=float, default=1.5, help="Trailing mesafe çarpanı (× giriş-ATR, pip)")
    parser.add_argument("--vol-trail-floor", type=float, default=40.0, help="Trailing alt sınırı (pip); düşük değer oransal-sıkı moda izin verir")
    parser.add_argument("--be-usd-gold", type=float, default=1.0, help="Altın BE dolar tabanı (garantili kilit $)")
    parser.add_argument("--be-ratio-gold", type=float, default=0.40, help="Altın BE anında kilitlenen kâr oranı")
    parser.add_argument("--be-pip-fixed-gold", type=float, default=0.0, help="Altın BE'yi lot-bağımsız sabit pip'e bağla (0 = kapalı)")
    parser.add_argument("--dca", action="store_true", help="Kademeli alım + sepet kapatma: zarardaki işlemde dist-frac mesafede lot-mult katmanı; sepet TP/SL/BE eşikleri")
    parser.add_argument("--dca-dist-frac", type=float, default=0.5, help="Katman tetiği: giriş-SL mesafesinin bu oranında (0.5 = yarı)")
    parser.add_argument("--dca-lot-mult", type=float, default=2.0, help="Katman lotu = ilk pozisyon lotu × çarpan")
    parser.add_argument("--dca-tp-usd", type=float, default=4.0, help="Sepet TP: toplam kâr ≥ bu ($) → hepsi kapanır")
    parser.add_argument("--dca-sl-usd", type=float, default=10.0, help="Sepet SL: toplam zarar ≤ -bu ($) → hepsi kapanır")
    parser.add_argument("--dca-buffer-usd", type=float, default=1.0, help="Sepet BE kilidi tamponu ($)")
    parser.add_argument("--dca-level-check", action="store_true", help="Katman tetiğinde S/R+Fibo seviye onayı (±tol×ATR komşuluk)")
    parser.add_argument("--dca-level-tol-atr", type=float, default=0.25, help="Seviye onayı toleransı (× ATR)")
    parser.add_argument("--dca-max-layers", type=int, default=1, help="Pozisyon başına en fazla katman (3 = lead + 3 katman)")
    parser.add_argument("--dca-dist-step", type=float, default=0.0, help="Katman tetiği derinleşme adımı (× sl0; tetikler frac, frac+step, ...)")
    parser.add_argument("--dxy-exempt-extra", default="", help="DXY vetosundan muaf tutulacak ek sembol parçaları (virgüllü, test için — canlı DXY_EXEMPT_SYMBOLS'a dokunmaz)")
    parser.add_argument("--index-hours", default="", help="ABD endeksleri (NAS100/US30) giriş penceresi '1330-2000' UTC dakika (boş = kapalı)")
    parser.add_argument("--index-open-drive", action="store_true", help="ABD açılış ilk 5m mumu yönü 13:35-15:00 arası yön teyidi zorunlu")
    parser.add_argument("--mini-only", action="store_true", help="Ana replay'i atla; yalnız mini-motorları koş (hızlı test)")
    parser.add_argument("--skip-old", action="store_true", help="OLD defterini atla (yalnız NEW) — giriş-modu süpürmelerinde ~2× hız")
    parser.add_argument("--rsi2", action="store_true", help="Connors RSI(2) mini-motorunu koş (NAS100/US30)")
    parser.add_argument("--rsi2-entry", type=float, default=10.0, help="RSI(2) giriş eşiği (long)")
    parser.add_argument("--rsi2-exit", type=float, default=65.0, help="RSI(2) çıkış eşiği (long)")
    parser.add_argument("--fade", action="store_true", help="Seans-çapa fade mini-motorunu koş (NAS100/US30)")
    parser.add_argument("--fade-k-atr", type=float, default=2.0, help="Fade sapma eşiği (× ATR)")
    parser.add_argument("--fade-early-only", action="store_true", help="Fade girişleri yalnız ilk 2 saat (13:30-15:30 UTC)")
    parser.add_argument("--abstain-gate", action="store_true",
                        help="P2: sembolün isabet oranı %%90 alt sınırı break-even'ı aşmıyorsa giriş yok")
    parser.add_argument("--abstain-min-trades", type=int, default=30,
                        help="P2 kapısının devreye girdiği kapanmış işlem sayısı (ısınma)")
    parser.add_argument("--break-gate-bars", type=int, default=0,
                        help="P1 ARAŞTIRMA bayrağı: kırılma sonrası N bar giriş yok. "
                             "ÖLÇÜM: 24 bar −%%17 net, 48 bar −%%60 → CANLIYA ALINMADI.")
    parser.add_argument("--chandelier", type=float, default=0.0, help="MFE−ATR chandelier trailing çarpanı (0 = sabit pip trail; scalping için ~2.0)")
    parser.add_argument("--chand-indep-gate", action="store_true", help="2026-10-14 Kol C: chandelier kapısını BE kilidinden bağımsızlaştır (MFE > mult×giriş ATR'si olur olmaz kur). Kapalı = mevcut davranış.")
    parser.add_argument("--be-trigger-atr-gold", type=float, default=0.0, help="XAUUSD'ye özel BE tetik tabanı (× giriş ATR'si; 0 = kapalı). Canlı `be_trigger_atr_mult_gold` ile aynı.")
    parser.add_argument("--be-trigger-atr-crypto", type=float, default=0.0, help="BTCUSD/ETHUSD'ye özel BE tetik tabanı (× giriş ATR'si; 0 = kapalı). Canlı `be_trigger_atr_mult_crypto` ile aynı.")
    parser.add_argument("--st-flip-exit", action="store_true", help="Açık pozisyonda 5M SuperTrend yönü ters dönünce bar kapanışında kapat (MOMFLIP — erken trend-dönüş çıkışı)")
    parser.add_argument("--st-flip-min-pnl", type=float, default=0.0, help="MOMFLIP yalnız pnl(pip) ≥ eşikken uygulansın (0 = zarardayken de erken kes)")
    parser.add_argument("--st-flip-quote", action="store_true", help="Evaluate ATR flip threshold after half-spread adjustment")
    parser.add_argument("--st-flip-min-atr", type=float, default=0.0, help="MOMFLIP yalnız kâr giriş ATR'sinin bu katını aşarken uygulansın (× entry ATR; 0 = kapalı)")
    parser.add_argument("--s3-btc-budget-pct", type=float, default=50.0, help="symbol_adaptive: S3 BTCUSD bütçe yüzdesi (canlı s3_btc_budget_pct; 50 = önceki davranış)")
    parser.add_argument("--st-exit-period", type=int, default=10, help="MOMFLIP çıkış SuperTrend periyodu (canlı sinyal ST: 10)")
    parser.add_argument("--st-exit-mult", type=float, default=3.0, help="MOMFLIP çıkış SuperTrend ATR çarpanı (canlı sinyal ST: 3.0)")
    parser.add_argument("--ema-flip-exit", action="store_true", help="EMA9/EMA21 çaprazı pozisyona karşı + kapanış EMA21 ötesinde → kapat")
    parser.add_argument("--ext-gate-xg", action="store_true", help="XAU/BTC girişlerinde de EMA21 uzama kapısı (--major-max-ext ile eşik) — trend tepesinde yığılmayı önler")
    parser.add_argument("--st-flip-tighten", type=float, default=0.0, help="ST flip'te kapatma; kâr varsa stopu bu pip mesafeye sıkılaştır (0 = kapalı; MOMFLIP-close ile birlikte kullanma)")
    parser.add_argument("--htf-align", action="store_true", help="15M SuperTrend yönü tersse yeni giriş yok (sayaç-trend 5M sıçramalarını ele)")
    parser.add_argument("--div-gate", type=float, default=0.0, help="RSI(14) uyumsuzluk eşiği (0 = kapalı; ~4-6): fiyat zirve/dip yenilerken RSI teyit etmiyorsa giriş yok")
    parser.add_argument("--pyr-age-max", type=int, default=0, help="5M ST yaşı bu barı aşınca aynı yönde piramit yok (0 = kapalı; 24 bar = 2 saat)")
    parser.add_argument("--loss-streak", type=int, default=0, help="N ardışık tam-SL kaybında sembol yeni giriş almaz (0 = kapalı; kullanıcı önerisi: 3)")
    parser.add_argument("--loss-streak-cd", type=float, default=300.0, help="Seri-SL tetiklenince sembol soğuma penceresi (saniye; kullanıcı önerisi: 300)")
    parser.add_argument("--max-open", type=int, default=0, help="Maksimum açık pozisyon cap'i (0 = varsayılan 6; kullanıcı testi: 99 = slot rekabeti yok)")
    parser.add_argument("--max-per-symbol", type=int, default=0, help="Sembol başına maksimum açık pozisyon / piramit tavanı (0 = varsayılan 3)")
    parser.add_argument("--max-spread", type=float, default=3.0,
                        help="FX spread kapisi (pip). 3.0 = canli. Maliyet stresini IZOLE etmek icin yuksek deger verin.")
    parser.add_argument("--be-usd-fx", type=float, default=1.0,
                        help="FX BE dolar-kurali esigi (varsayilan 1.0 = canli davranis). 0 = dolar-kurali BE kapali.")
    parser.add_argument("--be-pips", type=float, default=0.0,
                        help="BE tetik mesafesini pip cinsinden ez (0 = spec varsayilan 14). Zaman-dilimi merdiveni testi.")
    parser.add_argument("--trail-pips", type=float, default=0.0,
                        help="Trailing mesafesini pip cinsinden ez (0 = spec varsayilan 20). Zaman-dilimi merdiveni testi.")
    parser.add_argument("--slip-pips", type=float, default=0.0, help="Bacak basina aleyhe kayma (pip) — maliyet stresi; giris+exit toplam 2x uygulanir (0 = kapali)")
    parser.add_argument("--spec-atr", action="store_true", help="Spec BE/Trail'i işlem-bazlı giriş ATR'siyle hesapla (motor-cmd hizalı köprü davranışı; kapalı = eski köprü ATR'siz)")
    parser.add_argument("--major-hours", default="7-20", help="Majörler için UTC saat penceresi '7-20' (canlı default 7-20; boş = kapalı)")
    parser.add_argument("--major-min-atr", type=float, default=4.0, help="Majörler minimum ATR(pips) tabanı (canlı default 4.0; 0 = kapalı)")
    parser.add_argument("--major-max-ext", type=float, default=0.0, help="Majörlerde EMA21'den maks. ATR-katı uzama — kovalamama (0 = kapalı)")
    parser.add_argument("--cost-aware-exits", action="store_true", help="Broker maliyetine duyarlı dinamik SL/TP/BE motoru")
    parser.add_argument("--cost-be-r", type=float, default=1.0, help="Maliyet duyarlı BE tetik R-oranı (varsayılan 1.0 = 1R; erken BE tuzağını önler)")
    parser.add_argument("--news-bias", action="store_true", help="Ekonomik takvim açıklanmış veri yön kanıtı motorunu aç (live forex.py paritesi)")
    parser.add_argument("--news-calendar", default="", help="Ekonomik takvim olayları JSON dosyası yolu (boş = outputs/economic_calendar_events_monthly.json)")
    parser.add_argument("--news-window", type=float, default=1800.0, help="Ekonomik takvim olay etki penceresi (saniye; varsayılan 1800 = 30 dk)")
    parser.add_argument("--news-no-block-opposing", action="store_true", help="Zıt yönlü takvim olaylarında girişi engellemeyi kapat")
    parser.add_argument("--news-bypass-filters", action="store_true", help="Destekleyici takvim olaylarında yumuşak seans/min-ATR filtrelerini atla")
    parser.add_argument("--news-score-bump", type=float, default=10.0, help="Destekleyici takvim olayı skor primi (canlı 10.0)")
    parser.add_argument("--chop-max", type=float, default=0.0, help="Choppiness Index kalkanı (örn. 61.8; CHOP >= bu değerde yatay/testerede giriş engellenir)")
    parser.add_argument("--no-quality-gate", action="store_true", help="Varlik kalitesi kalkanini devre disi birak")
    parser.add_argument("--no-session-filter", action="store_true", help="Seans penceresi filtresini devre disi birak")
    parser.add_argument("--tag", default="")
    parser.add_argument("--regime-tag", action="store_true",
                        help="2026-12-22: işlem kaydına kapanmış mumlardan hesaplanan piyasa rejimini ekle (davranışı değiştirmez)")
    parser.add_argument("--regime-adaptive", action="store_true",
                        help="2026-12-22: RADAR/S3 adaylarını `app.market_regime` adaptif politikasıyla süz/ölçekle (varsayılan kapalı)")
    try:
        from backend.app import market_regime as _mr_cli
        _regime_policy_choices = list(_mr_cli.POLICIES.keys())
    except Exception:  # noqa: BLE001 - import hatasında eski sabit listeye düş
        _regime_policy_choices = ["v1", "highvol_only", "s3_highvol"]
    parser.add_argument("--regime-policy", default="v1", choices=_regime_policy_choices,
                        help="Adaptif rejim politikası (v1: RADAR yalnız TREND, S3 TREND+RANGE; highvol_only: yalnız HIGH_VOL kapat; s3_highvol: yalnız S3'ü HIGH_VOL'da kapat)")
    parser.add_argument("--regime-vol-ratio", type=float, default=0.0,
                        help="HIGH_VOL için ATR(14)/ATR(100) eşiği (0 = modül varsayılanı 1.5; daha dar filtre için örn. 1.8/2.0)")
    args = parser.parse_args()

    # Spread profili (--spread-profile): {"symbols": {"EURUSD": {"avg_pips": 1.2, "hour_pips": {...}}}} → {SYM: avg_pips}
    global SPREAD_PROFILE, SPREAD_PROFILE_HOURLY, SPREAD_PROFILE_TZ_HOURS
    if args.spread_profile:
        _sp_path = args.spread_profile if os.path.isabs(args.spread_profile) else os.path.join(ROOT, args.spread_profile)
        if os.path.exists(_sp_path):
            try:
                with open(_sp_path, encoding="utf-8") as _sp_f:
                    _sp_raw = json.load(_sp_f)
                _sp_syms = _sp_raw.get("symbols", {}) if isinstance(_sp_raw, dict) else {}
                for _sp_sym, _sp_def in _sp_syms.items():
                    if not isinstance(_sp_def, dict):
                        continue
                    if _sp_def.get("avg_pips") is not None:
                        SPREAD_PROFILE[str(_sp_sym).upper()] = float(_sp_def["avg_pips"])
                    # Saat-duyarlı tablo: rollover saati tek ortalamaya sığmıyor.
                    _hours = _sp_def.get("hour_pips")
                    if isinstance(_hours, dict) and _hours:
                        _clean = {}
                        for _h, _v in _hours.items():
                            try:
                                _clean[int(_h)] = float(_v)
                            except (TypeError, ValueError):
                                continue
                        if _clean:
                            SPREAD_PROFILE_HOURLY[str(_sp_sym).upper()] = _clean
                _meta = _sp_raw.get("meta") if isinstance(_sp_raw, dict) else None
                if isinstance(_meta, dict) and _meta.get("server_offset_hours") is not None:
                    SPREAD_PROFILE_TZ_HOURS = int(round(float(_meta["server_offset_hours"])))
                print(f"[KONFIG] Spread profili yüklendi: {args.spread_profile} "
                      f"({len(SPREAD_PROFILE)} sembol, {len(SPREAD_PROFILE_HOURLY)} saat-duyarlı, "
                      f"tz kaydırma {SPREAD_PROFILE_TZ_HOURS:+d}s)")
            except (ValueError, TypeError, OSError) as _sp_err:
                print(f"[UYARI] Spread profili yüklenemedi ({args.spread_profile}): {_sp_err} — kategori spread'leri kullanılacak")
        else:
            print(f"[UYARI] Spread profili bulunamadı: {args.spread_profile} — kategori spread'leri kullanılacak")

    # 2026-11-12 A/B anahtarı: JPY spec ATR genişletmesi.
    # TUZAK: burada `from app.routers import forex` YAPMA — bu betik `forex`i
    # `backend.app.routers.forex` adıyla yüklüyor; ikinci bir import AYRI bir modül
    # nesnesi yaratır ve anahtar hiç etki etmez (2026-11-12'de iki A/B bu yüzden
    # "birebir aynı" çıktı). Modül düzeyindeki `forex` nesnesini kullan.
    if args.jpy_spec_atr:
        forex.JPY_SPEC_ATR_WIDENING = True
        print("[KONFIG] JPY spec ATR genişletmesi AÇIK")
    global TUN_DA_MAX_PER_DAY
    TUN_DA_MAX_PER_DAY = int(args.donchian_max_per_day)

    # Zaman-dilimi merdiveni (Aşama 3): --interval 15m ile 15m bar üzerinde replay
    global FETCH_INTERVAL
    if args.interval and args.interval != FETCH_INTERVAL:
        FETCH_INTERVAL = args.interval
        print(f"[KONFIG] Bar zaman dilimi: {FETCH_INTERVAL}")

    global TUN_ENTRY_MODE, TUN_LB_BOX_END_H, TUN_LB_ENTRY_END_H, TUN_LB_SL_BOX_FRAC, TUN_LB_TP_R, TUN_LB_MIN_BOX_ATR
    global TUN_REGIME_ADAPTIVE, TUN_REGIME_TAG, TUN_REGIME_POLICY, TUN_REGIME_VOL_RATIO
    TUN_ENTRY_MODE = args.entry_mode
    TUN_REGIME_ADAPTIVE = bool(args.regime_adaptive)
    TUN_REGIME_TAG = bool(args.regime_tag or args.regime_adaptive)
    TUN_REGIME_POLICY = str(args.regime_policy or "v1")
    TUN_REGIME_VOL_RATIO = float(args.regime_vol_ratio or 0.0)
    _REGIME_CACHE.clear()
    TUN_LB_BOX_END_H = args.lb_box_end
    TUN_LB_ENTRY_END_H = args.lb_entry_end
    TUN_LB_SL_BOX_FRAC = args.lb_sl_frac
    TUN_LB_TP_R = args.lb_tp_r
    TUN_LB_MIN_BOX_ATR = args.lb_min_box_atr
    LB_STATE.clear()
    MODE_DAY_STATE.clear()
    global TUN_PB_ADX_MIN, TUN_DA_ADX_MIN, TUN_MODE_FLAT16
    global TUN_EAP_ADX_MIN, TUN_EAP_TOUCH_ATR, TUN_EAP_SL_ATR, TUN_EAP_TP_ATR, TUN_EAP_MAX_PER_DAY
    global TUN_SRP_RSI_LO, TUN_SRP_ADX_MIN, TUN_SRP_EMA200, TUN_SRP_SL_ATR, TUN_SRP_TP_ATR, TUN_SRP_MAX_PER_DAY
    global TUN_BBW_WALK_N, TUN_BBW_WALK_TOUCH, TUN_BBW_ADX_MIN, TUN_BBW_EMA200
    global TUN_BBW_SQZ_PCT, TUN_BBW_SL_ATR, TUN_BBW_TP_ATR, TUN_BBW_EXIT_MID, TUN_BBW_EXIT_OPP_BAND
    TUN_SRP_RSI_LO = args.srp_rsi_lo
    TUN_SRP_ADX_MIN = args.srp_adx_min
    TUN_SRP_EMA200 = not args.srp_no_ema200
    TUN_SRP_SL_ATR = args.srp_sl_atr
    TUN_SRP_TP_ATR = args.srp_tp_atr
    TUN_SRP_MAX_PER_DAY = args.srp_max_per_day
    TUN_BBW_WALK_N = args.bbw_walk_n
    TUN_BBW_WALK_TOUCH = args.bbw_walk_touch
    TUN_BBW_ADX_MIN = args.bbw_adx_min
    TUN_BBW_EMA200 = not args.bbw_no_ema200
    TUN_BBW_SQZ_PCT = args.bbw_sqz_pct
    TUN_BBW_SL_ATR = args.bbw_sl_atr
    TUN_BBW_TP_ATR = args.bbw_tp_atr
    TUN_BBW_EXIT_MID = not args.bbw_no_exit_mid
    TUN_BBW_EXIT_OPP_BAND = not args.bbw_no_exit_opp
    BBW_STATE.clear()
    _SR_EMA_CACHE.clear()
    _SR_RSI_CACHE.clear()
    _SR_ATR_CACHE.clear()
    _SR_ST_CACHE.clear()
    TUN_EAP_ADX_MIN = args.eap_adx_min
    TUN_EAP_TOUCH_ATR = args.eap_touch_atr
    TUN_EAP_SL_ATR = args.eap_sl_atr
    TUN_EAP_TP_ATR = args.eap_tp_atr
    TUN_EAP_MAX_PER_DAY = args.eap_max_per_day
    TUN_PB_ADX_MIN = args.pb_adx_min
    TUN_DA_ADX_MIN = args.da_adx_min
    TUN_MODE_FLAT16 = args.flat_16
    global MODE_SYMBOLS
    MODE_SYMBOLS = {x.strip().upper() for x in args.mode_symbols.split(",") if x.strip()}
    # 2026-10-12 ÇOKLU-KOL tarifi (canlı forex.py varsayılanlarının birebir aynası).
    global TUN_COMBINED, TUN_ARM_SYMBOLS
    TUN_COMBINED = bool(args.combined)
    TUN_ARM_SYMBOLS = {}
    if args.arm_symbols:
        for _pair in args.arm_symbols.split(";"):
            if "=" not in _pair:
                continue
            _k, _v = _pair.split("=", 1)
            _k = _k.strip()
            if _k in ARM_KEYS:
                TUN_ARM_SYMBOLS[_k] = {s.strip().upper() for s in _v.split(",") if s.strip()}
    global TUN_DA_SL_ATR, TUN_DA_TP_ATR
    TUN_DA_SL_ATR = args.da_sl_atr
    TUN_DA_TP_ATR = args.da_tp_atr
    global TUN_MODE_SL_ATR, TUN_MODE_TP_ATR, TUN_SQUEEZE_BB_PCT, TUN_SQUEEZE_BB_PERIOD
    global TUN_NR7_N, TUN_NR7_ADX_MIN, TUN_ORB_BOX_START_H, TUN_ORB_BOX_END_H
    global TUN_ORB_ENTRY_START_H, TUN_ORB_ENTRY_END_H, TUN_ORB_MIN_ATR, TUN_ORB_MAX_ATR
    global TUN_ORB_SL_FRAC, TUN_ORB_TP_R, TUN_SQZ_KC_MULT, TUN_SQZ_KC_BB_MULT
    global TUN_SQZ_KC_PERIOD, TUN_SQZ_KC_MOM_MIN, TUN_SQZ_KC_TP_R
    TUN_MODE_SL_ATR = args.mode_sl_atr
    TUN_MODE_TP_ATR = args.mode_tp_atr
    TUN_SQUEEZE_BB_PCT = args.squeeze_bb_pct
    TUN_SQUEEZE_BB_PERIOD = args.squeeze_bb_period
    TUN_SQZ_KC_MULT = args.sqz_kc_mult
    TUN_SQZ_KC_BB_MULT = args.sqz_kc_bb_mult
    TUN_SQZ_KC_PERIOD = args.sqz_kc_period
    TUN_SQZ_KC_MOM_MIN = args.sqz_kc_mom_min
    TUN_SQZ_KC_TP_R = args.sqz_kc_tp_r
    TUN_NR7_N = args.nr7_n
    TUN_NR7_ADX_MIN = args.nr7_adx_min
    TUN_ORB_BOX_START_H = args.orb_box_start
    TUN_ORB_BOX_END_H = args.orb_box_end
    TUN_ORB_ENTRY_START_H = args.orb_entry_start
    TUN_ORB_ENTRY_END_H = args.orb_entry_end
    TUN_ORB_MIN_ATR = args.orb_min_atr
    TUN_ORB_MAX_ATR = args.orb_max_atr
    TUN_ORB_SL_FRAC = args.orb_sl_frac
    TUN_ORB_TP_R = args.orb_tp_r
    # 2026-10-12 yeni adaylar: ORB trail-ride + london_sign
    global TUN_ORB_HOLD_H, TUN_LS_SYMS, TUN_LS_SIGN, TUN_LS_ENTRY, TUN_LS_HOLD_H, TUN_LS_SL_ATR
    TUN_ORB_HOLD_H = args.orb_hold_h
    TUN_LS_SYMS = {s.strip().upper() for s in args.ls_symbols.split(",") if s.strip()}
    TUN_LS_SIGN = args.ls_sign
    TUN_LS_ENTRY = args.ls_entry
    TUN_LS_HOLD_H = args.ls_hold_h
    TUN_LS_SL_ATR = args.ls_sl_atr
    global TUN_HTF_EMA200_GATE, TUN_REL_ATR_BAND, TUN_REL_ATR_LO, TUN_REL_ATR_HI, TUN_REL_ATR_LOOKBACK
    global TUN_SKIP_OLD
    TUN_SKIP_OLD = bool(getattr(args, "skip_old", False))
    TUN_HTF_EMA200_GATE = args.htf_ema200_gate
    TUN_REL_ATR_BAND = args.rel_atr_band
    TUN_REL_ATR_LO = args.rel_atr_lo
    TUN_REL_ATR_HI = args.rel_atr_hi
    TUN_REL_ATR_LOOKBACK = args.rel_atr_lookback
    global TUN_TOD_LONG_HOURS, TUN_TOD_SHORT_HOURS, TUN_ORB15_OR_ADR_LO, TUN_ORB15_OR_ADR_HI
    global TUN_ORB15_MIN_ADR_PIPS, TUN_ORB15_SESSIONS, TUN_ORB15_MAX_HOLD_H
    global TUN_SQX_COMP_PCT, TUN_SQX_HTF_TREND, TUN_REOPEN_MIN_GAP_PIPS
    global TUN_TFIX_GOTOBI_ONLY, TUN_TFIX_WINDOW_MIN
    TUN_TOD_LONG_HOURS = args.tod_long_hours
    TUN_TOD_SHORT_HOURS = args.tod_short_hours
    TUN_ORB15_OR_ADR_LO = args.orb15_or_adr_lo
    TUN_ORB15_OR_ADR_HI = args.orb15_or_adr_hi
    TUN_ORB15_MIN_ADR_PIPS = args.orb15_min_adr
    TUN_ORB15_SESSIONS = args.orb15_sessions
    TUN_ORB15_MAX_HOLD_H = args.orb15_max_hold
    TUN_SQX_COMP_PCT = args.sqx_comp_pct
    TUN_SQX_HTF_TREND = not args.sqx_no_htf
    TUN_REOPEN_MIN_GAP_PIPS = args.reopen_min_gap
    TUN_TFIX_GOTOBI_ONLY = args.tfix_gotobi_only
    TUN_TFIX_WINDOW_MIN = args.tfix_window
    _HTF_EMA_STATE.clear()
    _BB_BW_CACHE.clear()

    TUN_MIN_SCORE = args.min_score
    TUN_SL_ATR_MULT = args.sl_mult
    TUN_TP_ATR_MULT = args.tp_mult
    TUN_RR_FLOOR = args.rr_floor
    TUN_HEADROOM_FOREX = args.headroom
    TUN_ADX_MIN = args.adx_min
    TUN_CHOP_MAX = args.chop_max
    TUN_ADX_MIN_SYMS = set(s.strip().upper() for s in args.adx_syms.split(",") if s.strip())
    TUN_ADX_HALFLOT = args.adx_halflot
    TUN_CLOSE_CONFIRM = bool(args.close_confirm)
    TUN_SCORE_HALF_BELOW = args.score_half_below
    TUN_SCORE_HALF_MULT = args.score_half_mult
    global TUN_BTC_NETNEG_HOURS, TUN_BTC_NETNEG_MIN, TUN_BTC_NETNEG_USD
    TUN_BTC_NETNEG_HOURS = args.btc_netneg_hours
    TUN_BTC_NETNEG_MIN = args.btc_netneg_min
    TUN_BTC_NETNEG_USD = args.btc_netneg_usd
    TUN_ST_FILTER = args.st_filter
    TUN_ST_EXEMPT_ARMS = bool(args.st_exempt_arms)
    global TUN_SPEC_ATR, TUN_BE_PIPS_OVERRIDE, TUN_TRAIL_PIPS_OVERRIDE, TUN_BE_USD_FX, TUN_MAX_SPREAD_FX
    global TUN_NO_BE, TUN_BE_TRIGGER, TUN_BE_ATR_MULT, TUN_SLIP_PIPS
    global TUN_CHAND_INDEP
    global TUN_BE_ATR_GOLD, TUN_BE_ATR_CRYPTO, TUN_COST_AWARE_EXITS, TUN_COST_BE_R
    global TUN_NEWS_BIAS, TUN_NEWS_CALENDAR_PATH, TUN_NEWS_WINDOW_SEC, TUN_NEWS_BLOCK_OPPOSING, TUN_NEWS_BYPASS_FILTERS, TUN_NEWS_SCORE_BUMP
    TUN_NEWS_BIAS = bool(args.news_bias)
    TUN_NEWS_CALENDAR_PATH = str(args.news_calendar).strip() or os.path.join(ROOT, "outputs", "economic_calendar_events_monthly.json")
    TUN_NEWS_WINDOW_SEC = float(args.news_window)
    TUN_NEWS_BLOCK_OPPOSING = not bool(args.news_no_block_opposing)
    TUN_NEWS_BYPASS_FILTERS = bool(args.news_bypass_filters)
    TUN_NEWS_SCORE_BUMP = float(args.news_score_bump)
    TUN_COST_AWARE_EXITS = bool(args.cost_aware_exits)
    TUN_COST_BE_R = float(args.cost_be_r)
    TUN_CHAND_INDEP = bool(args.chand_indep_gate)
    TUN_BE_ATR_GOLD = float(args.be_trigger_atr_gold)
    TUN_BE_ATR_CRYPTO = float(args.be_trigger_atr_crypto)
    TUN_NO_BE = args.no_be
    TUN_BE_TRIGGER = args.be_trigger
    TUN_BE_ATR_MULT = args.be_atr_mult
    TUN_SLIP_PIPS = args.slip_pips
    TUN_SPEC_ATR = args.spec_atr
    TUN_BE_USD_FX = args.be_usd_fx
    TUN_MAX_SPREAD_FX = args.max_spread
    TUN_BE_PIPS_OVERRIDE = args.be_pips
    TUN_TRAIL_PIPS_OVERRIDE = args.trail_pips
    EV_GUARD = not args.no_ev_guard
    TUN_FX_MIN_SCORE = args.fx_min_score
    TUN_GOLD_DXY_SOFT = args.gold_dxy_soft
    TUN_GOLD_DXY_BUMP = args.gold_dxy_bump
    EV_WINDOW_SEC = args.ev_window * 3600.0
    EV_MAX_WIN_RATE = args.ev_wr
    TUN_CHANDLIER = args.chandelier
    globals()['TUN_BREAK_GATE_BARS'] = int(getattr(args, 'break_gate_bars', 0) or 0)
    globals()['TUN_ABSTAIN_GATE'] = 1 if getattr(args, 'abstain_gate', False) else 0
    globals()['TUN_ABSTAIN_MIN_TRADES'] = int(getattr(args, 'abstain_min_trades', 30) or 30)
    global TUN_NO_QUALITY, TUN_NO_SESSION
    TUN_NO_QUALITY = args.no_quality_gate
    TUN_NO_SESSION = args.no_session_filter
    if args.major_hours:
        parts = args.major_hours.split("-")
        TUN_MAJOR_HOURS = (int(parts[0]), int(parts[1]))
    TUN_MAJOR_MIN_ATR = args.major_min_atr
    TUN_MAJOR_MAX_EXT = args.major_max_ext
    GATED_EXTRAS = {s.strip().upper() for s in args.gate_extras.split(",") if s.strip()}
    TUN_GOLD_SESSION = args.gold_session
    TUN_BTC_EMA200 = args.btc_ema200
    TUN_BTC_VWAP = args.btc_vwap
    TUN_CRYPTO_SL_MULT = args.crypto_sl_mult
    TUN_BTC_MIN_SCORE = args.btc_min_score
    if args.no_tp:
        TUN_TP_MODE = "no_tp"
    elif args.no_tp_crypto:
        TUN_TP_MODE = "no_tp_crypto"
    elif args.no_tp_on_trail_live:
        TUN_TP_MODE = "no_tp_on_trail_live"
    elif args.no_tp_on_trail:
        TUN_TP_MODE = "no_tp_on_trail"
    TUN_GOLD_VOL_EXITS = args.gold_vol_exits
    TUN_ADX_TRAIL = args.adx_trail
    TUN_ADX_TREND_LEVEL = args.adx_trend_level
    TUN_ADX_TREND_MULT = args.adx_trend_mult
    TUN_ADX_CHOP_MULT = args.adx_chop_mult
    TUN_TP_RATCHET = args.tp_ratchet
    TUN_TP_RATCHET_GAP_ATR = args.tp_ratchet_gap_atr
    TUN_VOL_BE_MULT = args.vol_be_mult
    TUN_VOL_TRAIL_MULT = args.vol_trail_mult
    TUN_VOL_TRAIL_FLOOR = args.vol_trail_floor
    TUN_BE_USD_GOLD = args.be_usd_gold
    TUN_BE_RATIO_GOLD = args.be_ratio_gold
    TUN_BE_PIP_FIXED_GOLD = args.be_pip_fixed_gold
    global TUN_ST_FLIP_EXIT, TUN_ST_FLIP_MIN_PNL, TUN_ST_FLIP_MIN_ATR, TUN_EMA_FLIP_EXIT, ST_EXIT_PERIOD, ST_EXIT_MULT
    TUN_ST_FLIP_EXIT = args.st_flip_exit
    TUN_ST_FLIP_MIN_PNL = args.st_flip_min_pnl
    global TUN_FLIP_QUOTE
    TUN_FLIP_QUOTE = args.st_flip_quote
    TUN_ST_FLIP_MIN_ATR = args.st_flip_min_atr
    global TUN_S3_BTC_BUDGET_PCT
    TUN_S3_BTC_BUDGET_PCT = args.s3_btc_budget_pct
    TUN_EMA_FLIP_EXIT = args.ema_flip_exit
    ST_EXIT_PERIOD = args.st_exit_period
    ST_EXIT_MULT = args.st_exit_mult
    global TUN_EXT_GATE_XG
    TUN_EXT_GATE_XG = args.ext_gate_xg
    global TUN_ST_FLIP_TIGHTEN
    TUN_ST_FLIP_TIGHTEN = args.st_flip_tighten
    global TUN_HTF_ALIGN, TUN_DIV_GATE, TUN_PYR_AGE_MAX
    TUN_HTF_ALIGN = args.htf_align
    TUN_DIV_GATE = args.div_gate
    TUN_PYR_AGE_MAX = args.pyr_age_max
    global TUN_LOSS_STREAK, TUN_LOSS_STREAK_CD
    TUN_LOSS_STREAK = args.loss_streak
    TUN_LOSS_STREAK_CD = args.loss_streak_cd
    if args.balance and args.balance > 0:
        global BALANCE
        BALANCE = args.balance
    if args.max_open and args.max_open > 0:
        global MAX_OPEN_POSITIONS
        MAX_OPEN_POSITIONS = args.max_open
    if args.max_per_symbol and args.max_per_symbol > 0:
        global MAX_PER_SYMBOL_DIR
        MAX_PER_SYMBOL_DIR = args.max_per_symbol
    TUN_DCA = args.dca
    TUN_DCA_DIST_FRAC = args.dca_dist_frac
    TUN_DCA_LOT_MULT = args.dca_lot_mult
    TUN_DCA_TP_USD = args.dca_tp_usd
    TUN_DCA_SL_USD = args.dca_sl_usd
    TUN_DCA_BUFFER_USD = args.dca_buffer_usd
    TUN_DCA_LEVEL_CHECK = args.dca_level_check
    TUN_DCA_LEVEL_TOL_ATR = args.dca_level_tol_atr
    TUN_DCA_MAX_LAYERS = args.dca_max_layers
    TUN_DCA_DIST_STEP = args.dca_dist_step
    if args.index_hours:
        _ih = args.index_hours.split("-")
        # HHMM formatı → dakika: "1330" = 13*60+30 = 810
        TUN_INDEX_HOURS = (int(_ih[0][:2]) * 60 + int(_ih[0][2:4]), int(_ih[1][:2]) * 60 + int(_ih[1][2:4]))
    TUN_INDEX_OPEN_DRIVE = args.index_open_drive
    RSI2_ENABLED = args.rsi2
    RSI2_ENTRY = args.rsi2_entry
    RSI2_EXIT = args.rsi2_exit
    FADE_ENABLED = args.fade
    FADE_K_ATR = args.fade_k_atr
    FADE_EARLY_ONLY = args.fade_early_only
    if args.dxy_exempt_extra:
        _extra = tuple(w.strip().upper() for w in args.dxy_exempt_extra.split(",") if w.strip())
        forex.DXY_EXEMPT_SYMBOLS = tuple(forex.DXY_EXEMPT_SYMBOLS) + _extra
    # #15 ATR yumuşatma. Canlı varsayılan artık WILDER (2026-10-07 kullanıcı
    # kararı, A/B aşağıda); replay de aynı tabanı kullanır ki ölçüm canlıyı
    # yansıtsın. `--plain-atr` eski düz-ortalama davranışına döndürür (A/B'nin
    # diğer kolu). `--wilder-atr` geriye dönük uyumluluk için kabul edilir
    # (artık varsayılanla aynı; eski komut satırları bozulmasın).
    if args.plain_atr:
        forex.ATR_USE_WILDER = False
        print("[KONFIG] ATR yumuşatma = DÜZ 14-ORTALAMA (#15 A/B kolu, eski davranış)")
    else:
        forex.ATR_USE_WILDER = True
        print("[KONFIG] ATR yumuşatma = WILDER (#15, canlı varsayılan)")
    # SuperTrend parametre denemesi: canlı fonksiyonu parametreyle sarmala (canlı kod değişmez)
    if (args.st_period, args.st_mult) != (10, 3.0):
        _orig_st = forex._compute_supertrend
        def _st_patched(h, l, c, period=10, mult=3.0, _o=_orig_st, _p=args.st_period, _m=args.st_mult):
            return _o(h, l, c, _p, _m)
        forex._compute_supertrend = _st_patched
    BLOCKED_HOURS = [int(h) for h in args.hours.split(",") if h.strip().isdigit()]
    cfg_str = (f"{args.tag} | min_score={TUN_MIN_SCORE} sl_mult={TUN_SL_ATR_MULT} tp_mult={TUN_TP_ATR_MULT} "
               f"rr_floor={TUN_RR_FLOOR} headroom={TUN_HEADROOM_FOREX} adx_min={TUN_ADX_MIN} st={TUN_ST_FILTER} "
               f"ev_guard={EV_GUARD} ev_win={args.ev_window}h ev_wr={args.ev_wr} fx_min_score={TUN_FX_MIN_SCORE or '-'} "
               f"goldDXYsoft={TUN_GOLD_DXY_SOFT}(+{TUN_GOLD_DXY_BUMP}) chandelier={TUN_CHANDLIER or '-'} beUsdFX={TUN_BE_USD_FX} maxSpread={TUN_MAX_SPREAD_FX} bePips={TUN_BE_PIPS_OVERRIDE or '-'} trailPips={TUN_TRAIL_PIPS_OVERRIDE or '-'} "
               f"stP={args.st_period} stM={args.st_mult} goldSession={TUN_GOLD_SESSION} btcEMA200={TUN_BTC_EMA200} "
               f"btcVWAP={TUN_BTC_VWAP} cryptoSL={TUN_CRYPTO_SL_MULT or '-'} btcScore={TUN_BTC_MIN_SCORE or '-'} "
               f"majorHours={args.major_hours or '-'} majorMinAtr={TUN_MAJOR_MIN_ATR or '-'} majorMaxExt={TUN_MAJOR_MAX_EXT or '-'} "
               f"tpMode={TUN_TP_MODE} goldVol={TUN_GOLD_VOL_EXITS}(be={TUN_VOL_BE_MULT} trail={TUN_VOL_TRAIL_MULT}) "
               f"beUSD={TUN_BE_USD_GOLD} beRatio={TUN_BE_RATIO_GOLD} bePipFixed={TUN_BE_PIP_FIXED_GOLD or '-'} "
               f"momflip={TUN_ST_FLIP_EXIT}(minPnl={TUN_ST_FLIP_MIN_PNL or '-'} stP={ST_EXIT_PERIOD}/{ST_EXIT_MULT}) emaFlip={TUN_EMA_FLIP_EXIT} "
               f"htfAlign={TUN_HTF_ALIGN} divGate={TUN_DIV_GATE or '-'} pyrAge={TUN_PYR_AGE_MAX or '-'} "
               f"lossStreak={TUN_LOSS_STREAK or '-'}({TUN_LOSS_STREAK_CD:.0f}s) "
               f"idxHours={args.index_hours or '-'} idxOpenDrive={TUN_INDEX_OPEN_DRIVE} "
               f"dca={TUN_DCA}(dist={TUN_DCA_DIST_FRAC}+{TUN_DCA_DIST_STEP} lot={TUN_DCA_LOT_MULT} katman={TUN_DCA_MAX_LAYERS} tp={TUN_DCA_TP_USD} "
               f"sl={TUN_DCA_SL_USD} buf={TUN_DCA_BUFFER_USD} lvl={TUN_DCA_LEVEL_CHECK}/{TUN_DCA_LEVEL_TOL_ATR}) "
               f"hours={BLOCKED_HOURS or 'kapalı'} spreadProfile={os.path.basename(args.spread_profile) if args.spread_profile else '-'} "
               f"window={args.window} pencere={args.start or '-'}→{args.end or '-'}")
    if args.tag:
        print(f"[KONFIG] {cfg_str}")

    cache_path = args.cache or os.path.join(ROOT, "outputs", f"forex_replay_data_{args.days}d.json")

    # 2026-10-14: ÖNCE PostgreSQL (MT5 köprüsü verisi). JSON önbelleği elle tazelenir ve
    # pencere dışıysa sessizce 0 işlem dönerdi; `historical_candles` sürekli beslenir.
    # 2026-11-10: "hepsi ya hiç" davranışı KALDIRILDI — tek bir eksik sembol 300k MT5
    # barını çöpe atıp ağdan Yahoo indirmeye düşürüyordu. Artık DB verisi KORUNUR, yalnız
    # eksikler önbellek/Yahoo ile tamamlanır ve hangi sembolün nereden geldiği yazılır.
    data = None
    source_timezones: Dict[str, Dict[str, Any]] = {}

    def normalize_source(series, source, offset, option):
        if series:
            source_timezones[source] = {"utc_offset_hours": offset, "normalized_timezone": "UTC"}
        return {sym: _utc_bar_source(bars, source, offset, option) for sym, bars in series.items()}

    _missing: List[str] = []
    _want: set = set()
    if args.source in ("db", "auto"):
        _want = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        if not _want:
            _want = set(ALL_SYMBOL_CODES) if args.all_symbols else set(DEFAULT_SYMBOLS)
        # Pip değeri için gereken quote/USD kurları da yüklenir;
        # tek sembollü DB koşusunda bunlar da yüklenir ama işlem filtresine girmez.
        _ref = {"USDJPY", "USDCAD", "USDCHF", "NZDUSD", "AUDUSD", "EURUSD", "GBPUSD"}
        _db = fetch_candles_from_db(args.interval, (_want | _ref) if _want else None)
        _missing = sorted(s for s in _want if s not in _db) if _want else []
        if data is None and _db:
            data = normalize_source(_db, "historical_candles", args.bar_tz_offset, "--bar-tz-offset")
        if args.source == "db":
            if not data:
                raise SystemExit("[VERI] --source db istendi ama historical_candles boş. "
                                 "Köprü/motor veri akıtıyor mu? (backend/app/routers/maintenance.py)")
            if _missing:
                raise SystemExit(f"[VERI] --source db istendi ama şu semboller DB'de yok: {_missing}")
        if _missing:
            print(f"[VERI] DB'de eksik sembol: {_missing} — yalnız bunlar önbellek/Yahoo ile tamamlanacak")

    _db_data_available = data is not None
    if _missing or data is None:
        _fill: Dict[str, List[Tuple]] = {}
        if os.path.exists(cache_path):
            print(f"[VERI] Önbellekten yükleniyor: {cache_path}")
            with open(cache_path, encoding="utf-8") as f:
                raw = json.load(f)
            if "candles" in raw and "source_timezone" in raw:
                cache_offset = raw["source_timezone"]["utc_offset_hours"]
                raw = raw["candles"]
            else:
                cache_offset = args.cache_tz_offset
                if cache_offset is None and not _db_data_available:
                    cache_offset = args.bar_tz_offset  # Legacy single-source CLI usage.
            _fill = normalize_source(raw, "cache", cache_offset, "--cache-tz-offset")
        _need = [s for s in _missing if s not in _fill] if _missing else []
        if (data is None and not _fill) or _need:
            print(f"[VERI] Yahoo Finance'ten {args.days} gün 5M mum çekiliyor...")
            _yf = fetch_all(args.days)
            for sym, bars in normalize_source(_yf, "yahoo", 0.0, "--cache-tz-offset").items():
                _fill.setdefault(sym, bars)
        if data is None:
            data = _fill
            if not args.cache and not os.path.exists(cache_path):
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump({"source_timezone": {"utc_offset_hours": 0.0},
                               "candles": data}, f)
                print(f"[VERI] Önbelleğe yazıldı: {cache_path} ({len(data)} sembol)")
        else:
            _used = 0
            for s in _missing:
                if s in _fill and _fill[s]:
                    data[s] = _fill[s]
                    _used += 1
            if _used:
                print(f"[VERI] Karma kaynak: DB + {_used} sembol önbellek/Yahoo "
                      f"(toplam {len(data)} sembol)")

    # Tüm kaynaklar kendi saat farkıyla normalize edildi; profil anahtarları UTC.
    SPREAD_PROFILE_TZ_HOURS = 0
    print(f"[VERI] Kaynak saat dilimleri: {source_timezones}")

    entry_start_ts = None
    entry_end_ts = None
    if args.start:
        entry_start_ts = datetime.datetime.strptime(args.start, "%Y-%m-%d").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    if args.end:
        entry_end_ts = datetime.datetime.strptime(args.end, "%Y-%m-%d").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    elif args.window in ("recent", "prior"):
        all_last = max(bars[-1][0] for bars in data.values())
        split_ts = all_last - 7 * 86400
        if args.window == "recent":
            entry_start_ts = split_ts
        else:
            entry_end_ts = split_ts

    t0 = time.time()
    sym_filter = {s.strip().upper() for s in args.symbols.split(",") if s.strip()} or None
    add_syms = {s.strip().upper() for s in getattr(args, "add_symbols", "").split(",") if s.strip()} or None
    excl_syms = {s.strip().upper() for s in getattr(args, "exclude_symbols", "").split(",") if s.strip()} or None
    if args.mini_only:
        report = {"days": args.days, "variants": {}}
        if RSI2_ENABLED:
            report["variants"]["RSI2"] = run_rsi2_engine(data, entry_start_ts, entry_end_ts)
        if FADE_ENABLED:
            report["variants"]["FADE"] = run_fade_engine(data, entry_start_ts, entry_end_ts)
    else:
        report = run_replay(data, args.days, entry_start_ts=entry_start_ts, entry_end_ts=entry_end_ts,
                            symbol_filter=sym_filter, add_symbols=add_syms, exclude_symbols=excl_syms,
                            all_symbols=getattr(args, "all_symbols", False))
    report["config"] = cfg_str
    report["source_timezones"] = source_timezones
    print(f"\n[REPLAY BİTTİ] {time.time() - t0:.1f} sn")

    print("\n" + "=" * 76)
    print(f"{'VARYANT':8s} {'İŞLEM':>6s} {'KAZANMA':>8s} {'NET PnL':>10s} {'İŞLEM BAŞINA':>13s}")
    print("-" * 76)
    for vname, v in report["variants"].items():
        print(f"{vname:8s} {v['trades']:>6d} {v['win_rate']:>7.1f}% {v['net_pnl_usd']:>+10.2f} {v['avg_pnl_usd']:>+13.3f}")
    print("-" * 76)
    new_v = report["variants"].get("NEW")
    if new_v is None:
        # Mini-only mod: NEW/OLD karşılaştırması yok — mini varyant ayrıntılarını yaz ve çık
        for vname, v in report["variants"].items():
            if v.get("max_drawdown_usd") is not None:
                print(f"{vname} Maks. Düşüş: ${v['max_drawdown_usd']:.2f}")
            print(f"\n{vname} çıkış nedenleri:")
            for r, st in sorted(v.get("exit_reasons", {}).items(), key=lambda kv: -kv[1]["n"]):
                print(f"  {r:10s} n:{st['n']:>4d} pnl:${st['pnl_usd']:+9.2f}")
            print(f"\n{vname} sembol bazlı:")
            for sym, st in sorted(v.get("per_symbol", {}).items(), key=lambda kv: kv[1]["pnl"]):
                print(f"  {sym:9s} n:{int(st['n']):>4d} win%:{100 * st['wins'] / max(1, st['n']):5.1f} pnl:${st['pnl']:+8.2f}")
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"\n[RAPOR] {args.out}")
        return
    if new_v.get("max_drawdown_usd") is not None:
        print(f"NEW Özkaynak: ${new_v['equity_start']:.2f} -> ${new_v['equity_end']:.2f} | Maks. Düşüş: ${new_v['max_drawdown_usd']:.2f}")
    if new_v.get("daily_stats"):
        print("\nGÜNLÜK İŞLEM SAYILARI VE KÂRLILIK TABLOSU (NEW):")
        print(f"{'Tarih':10s} | {'İşlem':6s} | {'W / L':10s} | {'Kazanma %':9s} | {'Brüt Kâr ($)':12s} | {'Brüt Zarar ($)':14s} | {'Net PnL ($)':12s}")
        print("-" * 88)
        cum = 0.0
        for d, ds in new_v["daily_stats"].items():
            cum += ds["pnl"]
            print(f"{d:10s} | {ds['trades']:5d}  | {ds['wins']:3d}/{ds['losses']:<4d}  | %{ds['win_rate']:7.1f} | ${ds['gw']:>10.2f} | ${ds['gl']:>12.2f} | ${ds['pnl']:>+10.2f}")
    elif new_v.get("daily_pnl"):
        print("\nGÜNLÜK PnL (NEW):")
        for d, pnl in new_v["daily_pnl"].items():
            bar = "+" * max(0, int(pnl / 2)) + "-" * max(0, int(-pnl / 2))
            print(f"  {d}  ${pnl:>+9.2f}  {bar}")
    print("\nKAPI KATKI ANALİZİ (NEW'in engellediklerinin gölge defter sonuçları):")
    print(f"{'KAPI':12s} {'ENGEL':>6s} {'GÖLGE İŞLEM':>11s} {'GÖLGE WR':>9s} {'GÖLGE PnL':>10s}  YORUM")
    print("-" * 76)
    for gate, g in report["gate_attribution"].items():
        verdict = "[OK] dogru eledi" if g["shadow_pnl_usd"] < 0 else "[X] kar kesiyor - esik gevsetilmeli"
        print(f"{gate:12s} {g['blocked']:>6d} {g['shadow_trades']:>11d} {g['shadow_win_rate']:>8.1f}% {g['shadow_pnl_usd']:>+10.2f}  {verdict}")

    print("\nSembol bazlı NEW:")
    for sym, st in sorted(report["variants"]["NEW"]["per_symbol"].items(), key=lambda kv: kv[1]["pnl"]):
        print(f"  {sym:9s} n:{int(st['n']):>3d} win%:{100 * st['wins'] / max(1, st['n']):5.1f} pnl:${st['pnl']:+8.2f}")

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n[RAPOR] {args.out}")


if __name__ == "__main__":
    main()
