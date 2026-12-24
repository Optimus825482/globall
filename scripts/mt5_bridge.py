#!/usr/bin/env python3
"""Scalper Agent Global - IC Markets MetaTrader 5 (MT5) Canlı Köprü İşçisi.

Bu script, kullanıcının Windows bilgisayarındaki IC Markets MT5 terminaline bağlanır,
canlı bakiye ve pozisyonları web paneline (https://global.erkanerdem.online) eşitler ve
otonom scalper sinyallerini gerçek MT5 Demo hesabında milisaniyeler içinde icra eder.
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import hashlib
import math
import json
import os
from pathlib import Path
from typing import Optional, Set
import sqlite3
import sys
import time
import urllib.request
import urllib.error
import uuid

# Windows konsolunda Türkçe cp1254 karakter kodlaması hatasını önle
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

try:
    import MetaTrader5 as mt5
except ImportError:
    print("[HATA] MetaTrader5 kütüphanesi bulunamadı! 'pip install MetaTrader5' komutuyla yükleyin.")
    sys.exit(1)


# Varsayılan Konfigürasyon
DEFAULT_TERMINAL_PATH = r"C:\Program Files\MetaTrader 5 IC Markets Global\terminal64.exe"
DEFAULT_LOGIN = int(os.environ.get("MT5_LOGIN", 53077151))
DEFAULT_PASSWORD = os.environ.get("MT5_PASSWORD", "gE&w5OzpUyQmWx")
DEFAULT_SERVER = os.environ.get("MT5_SERVER", "ICMarketsSC-Demo")
DEFAULT_API_URL = os.environ.get("SCALPER_API_URL", "https://global.erkanerdem.online")

# Sert Risk Sınırları (Broker tavanı)
BRIDGE_MAGIC = 825482
COMMAND_JOURNAL = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Globall" / "mt5-command-journal.sqlite3"
HARD_MAX_FOREX_LOT = 50.0
HARD_MAX_GOLD_LOT = 50.0
HARD_MIN_GOLD_COOLDOWN_SEC = 60.0
LAST_GOLD_EXIT_TIME = 0.0
LAST_BTC_EXIT_TIME = 0.0
KNOWN_DEAL_TICKETS: set = set()
RECENTLY_CLOSED_TICKETS: dict = {}
INITIALIZED_DEALS = False

# ── Emir-sonuç kanalı (2026-10-10 denetim P0-1) ───────────────────────────────
# Eskiden başarısız `order_send` sonucu YALNIZ konsola yazılıyordu; backend emri
# "açıldı" sayıp bekleyen komutu koşulsuz temizliyordu → panelde hayalet pozisyon
# ve sessizce kapanan soğuma. Artık her emrin sonucu bir sonraki sync yükünde
# `command_results` olarak geri gönderilir; backend başarısızlıkta soğumayı geri açar.
_COMMAND_RESULTS: list = []            # son sync'ten beri biriken emir sonuçları
_COMMAND_RESULT_CAP = 50               # taşma koruması (backend'e yetişemezse en yeni 50)
TZ_UTC3 = datetime.timezone(datetime.timedelta(hours=3), name="UTC+3")

# ── Broker mum push'u (2026-10-07) ───────────────────────────────────────────
# Panel grafiği Yahoo (GC=F vadeli) yerine BROKER'ın kendi mumlarını kullansın:
# köprü, backend'in `candle_watch` listesindeki (sembol, periyot) çiftleri
# MT5'ten `copy_rates_from_pos` ile çeker ve sync payload'ında `candles` olarak
# gönderir. Böylece geçmiş + canlı AYNI broker kotasyonudur (vadeli/spot baz
# farkı sıfır) ve grafik işlem gören fiyatla birebir olur.
CANDLE_WATCH: list = []                # backend'den gelen son izleme listesi
_SERVER_UTC_OFFSET: "int | None" = None  # MT5 sunucu saati ↔ UTC farkı (sn)
CANDLE_BARS = 300                      # çift başına çekilecek mum sayısı
# Mum push'unu seyrelt: her senkronda ~200 KB göndermek gereksizdi. 3 turda bir
# (≈4,5 sn) gönderilir; TTL 30 sn olduğundan backend'de bayatlama olmaz.
_CANDLE_PUSH_EVERY = 3
_CANDLE_TICK = 0

MT5_TIMEFRAMES = {
    "1m": mt5.TIMEFRAME_M1,
    # 2026-10-14: grafik sayfasının TF seti 1-3-5-15-30-H1-H4-D1 oldu; köprü de
    # M3 push edebilsin diye eklendi. Bu olmadan panel 3m istediğinde
    # `fetch_watch_candles` anahtarı tanımaz ve çift sessizce atlanır → grafik
    # broker yerine Yahoo'ya düşerdi.
    "3m": mt5.TIMEFRAME_M3,
    "5m": mt5.TIMEFRAME_M5,
    "15m": mt5.TIMEFRAME_M15,
    "30m": mt5.TIMEFRAME_M30,
    "1h": mt5.TIMEFRAME_H1,
    "4h": mt5.TIMEFRAME_H4,
    "1d": mt5.TIMEFRAME_D1,
}


def _get_server_utc_offset() -> int:
    """MT5 broker sunucu saati (ör. UTC+2/UTC+3) ile gerçek UTC epoch farkını saniye olarak döner."""
    try:
        now_utc = int(time.time())
        for probe in ("EURUSD", "XAUUSD", "GBPUSD", "BTCUSD"):
            t = mt5.symbol_info_tick(probe)
            t_sec = getattr(t, "time", None) if t is not None else None
            if isinstance(t_sec, (int, float)) and t_sec > 0:
                diff = int(t_sec) - now_utc
                if 1800 <= diff <= 50400:
                    return int(round(diff / 3600.0)) * 3600
    except Exception:
        pass
    return 0


def _next_watch_candles() -> dict:
    """`fetch_watch_candles`'i seyreltilmiş olarak çağır (her `_CANDLE_PUSH_EVERY` turda bir)."""
    global _CANDLE_TICK
    _CANDLE_TICK += 1
    if _CANDLE_TICK % _CANDLE_PUSH_EVERY != 0:
        return {}
    return fetch_watch_candles()


def fetch_watch_candles() -> dict:
    """`CANDLE_WATCH` listesindeki çiftler için broker mumlarını döndür.

    Dönüş: { "XAUUSD|5m": [ {time,open,high,low,close}, ... ] }  (time = UTC saniye)
    """
    out: dict = {}
    if not CANDLE_WATCH:
        return out
    offset = _get_server_utc_offset()
    for item in CANDLE_WATCH:
        try:
            sym_req = str(item.get("symbol", "")).upper()
            tf_key = str(item.get("interval", ""))
            tf = MT5_TIMEFRAMES.get(tf_key)
            if not tf or not sym_req:
                continue
            res_sym = resolve_mt5_symbol(sym_req)
            # Market Watch'a ekle: seçili değilse copy_rates boş dönebilir
            try:
                mt5.symbol_select(res_sym, True)
            except Exception:
                pass
            rates = mt5.copy_rates_from_pos(res_sym, tf, 0, CANDLE_BARS)
            if rates is None or len(rates) == 0:
                continue
            bars = []
            for r in rates:
                # r["time"] broker sunucu saatinde (epoch sanılır) → UTC'ye indir
                t_utc = int(r["time"]) - offset
                bars.append({
                    "time": t_utc,
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                })
            if bars:
                out[f"{sym_req}|{tf_key}"] = bars
        except Exception as e:
            print(f"  ⚠️ [MUM ÇEKME UYARISI] {item}: {e}")
    return out


def print_banner():
    print(r"""
======================================================================
  ⚡ SCALPER AGENT GLOBAL - IC MARKETS MT5 OTOMATİK KÖPRÜ (BRIDGE) ⚡
======================================================================
    """)


def connect_mt5(path: str, login: int, password: str, server: str) -> bool:
    """MT5 Terminaline bağlanır."""
    if not os.path.exists(path):
        print(f"[UYARI] Belirtilen MT5 yolu bulunamadı: {path}")
        print("Varsayılan yüklü terminal aranıyor...")
        init_res = mt5.initialize(login=login, password=password, server=server, timeout=30000)
    else:
        init_res = mt5.initialize(path=path, login=login, password=password, server=server, timeout=30000)

    if not init_res:
        err = mt5.last_error()
        print(f"[HATA] MT5 Bağlantısı Başarısız! Hata Kodu: {err}")
        return False

    acc = mt5.account_info()
    if not acc:
        print("[HATA] Hesap bilgileri alınamadı!")
        return False

    print(f"✓ MT5 Başarıyla Bağlandı!")
    print(f"  • Hesap No : {acc.login} ({acc.name})")
    print(f"  • Sunucu   : {acc.server}")
    print(f"  • Bakiye   : ${acc.balance:,.2f} {acc.currency}")
    print(f"  • Özsermaye: ${acc.equity:,.2f} {acc.currency}")
    print(f"  • Kaldıraç : 1:{acc.leverage}")
    return True


# Bilinen Sembol Eşleşmeleri (Web Paneli <-> IC Markets MT5)
SYMBOL_ALIAS_MAP = {
    "NAS100": ["USTEC", "NAS100", "US100", "NDX"],
    "USTEC": ["USTEC", "NAS100"],
    "US30": ["US30", "DJ30", "WS30"],
    "DXY": ["DXY_Z6", "DXY_H7", "DXY_M7", "DXY_U7", "USDX", "DXY"],
    "ETHUSD": ["ETHUSD"],
    "ETH": ["ETHUSD"],
    "BTCUSD": ["BTCUSD"],
    "BTC": ["BTCUSD"],
    "SOLUSD": ["SOLUSD", "SOL"],
    "BNBUSD": ["BNBUSD", "BNB"],
    "XRPUSD": ["XRPUSD", "XRP"],
    "LNKUSD": ["LNKUSD", "LINKUSD", "LINK"],
    "UNIUSD": ["UNIUSD", "UNI"],
    "AVXUSD": ["AVAXUSD", "AVXUSD", "AVAX"],
    "ADAUSD": ["ADAUSD", "ADA"],
    "XTZUSD": ["XTZUSD", "XTZ"],
    "DATAUSD": ["DATAUSD", "DATA"],
    "GOLD": ["XAUUSD"],
    "XAUUSD": ["XAUUSD"],
    "SILVER": ["XAGUSD"],
    "USOIL": ["XTIUSD", "WTICRUDE", "WTI", "USOUSD", "OIL"],
    "UKOIL": ["XBRUSD", "BRENT", "UKOUSD"],
    "BRENT": ["XBRUSD", "UKOIL"],
    "WTI": ["XTIUSD", "USOIL"],
}

REVERSE_SYMBOL_ALIAS_MAP = {
    "USTEC": "NAS100",
    "US30": "US30",
    "AVAXUSD": "AVXUSD",
    "LINKUSD": "LNKUSD",
    "DXY_Z6": "DXY",
    "DXY_H7": "DXY",
    "DXY_M7": "DXY",
    "DXY_U7": "DXY",
    "USDX": "DXY",
    "XTIUSD": "USOIL",
    "XBRUSD": "UKOIL",
}

# Broker → uygulama adı tam eşleme tablosu (2026-10-10 P2-7). `SYMBOL_ALIAS_MAP`
# uygulama→broker yönündedir; burada tersi kurulur ki broker'ın kendi kısa adları
# ("GOLD", "BTC", "WTI") da uygulama adına dönsün. Öncelik: kimlik → elle yazılmış
# REVERSE_SYMBOL_ALIAS_MAP → SYMBOL_ALIAS_MAP'in tersi.
_BROKER_TO_APP_SYMBOL: Dict[str, str] = {k: k for k in SYMBOL_ALIAS_MAP}
_BROKER_TO_APP_SYMBOL.update(REVERSE_SYMBOL_ALIAS_MAP)
for _app, _brokers in SYMBOL_ALIAS_MAP.items():
    for _b in _brokers:
        _BROKER_TO_APP_SYMBOL.setdefault(_b, _app)


def to_app_symbol(mt5_symbol: str) -> str:
    """MT5 broker sembolünü (sonekli olabilir: BTCUSD.m, XAUUSD.a) UYGULAMA sembolüne çevirir.

    2026-10-10 denetim P2-7: motor `sym == "BTCUSD"` gibi TAM eşitlik yolları kullanıyor.
    Broker sonekli sembol gönderirse (`BTCUSD.m`) motor BTC'yi tanımaz: BTC soğuması,
    btc_min_score, EV muafiyeti ve seri-SL hiç uygulanmaz — sessiz koruma kaybı.
    """
    raw = str(mt5_symbol or "").upper().strip()
    if not raw:
        return ""
    if raw in _BROKER_TO_APP_SYMBOL:
        return _BROKER_TO_APP_SYMBOL[raw]
    # "BTCUSD.m" / "XAUUSD-ECN" / "US30.cash" → soneki at, bilinen köke bak
    base = raw.split(".")[0].split("+")[0].split("-")[0].replace("#", "").strip()
    if base.startswith("DXY_"):
        return "DXY"
    return _BROKER_TO_APP_SYMBOL.get(base, base or raw)


def resolve_mt5_symbol(symbol: str) -> str:
    """Web panelinden gelen sembolü MT5 terminalindeki gerçek sembol adı ile eşleştirir."""
    raw = str(symbol).upper().replace("/", "").strip()
    if mt5.symbol_info(raw) is not None:
        return raw

    clean = raw.split(".")[0].split("+")[0].split("-")[0].replace("#", "").strip()
    candidates = SYMBOL_ALIAS_MAP.get(raw, []) + SYMBOL_ALIAS_MAP.get(clean, [])
    for cand in candidates:
        if mt5.symbol_info(cand) is not None:
            return cand

    try:
        all_syms = mt5.symbols_get()
        if all_syms:
            names = [s.name for s in all_syms]
            if clean in ("USOIL", "OIL", "WTI"):
                for n in names:
                    if "XTIUSD" in n:
                        return n
            if clean in ("UKOIL", "BRENT"):
                for n in names:
                    if "XBRUSD" in n:
                        return n
            if clean in ("NAS100", "USTEC", "US100", "NDX"):
                for n in names:
                    if "USTEC" in n:
                        return n
            if clean in ("DXY", "USDX"):
                for n in names:
                    if n.startswith("DXY_") or n in ("USDX", "DXY"):
                        return n
            for n in names:
                if clean in n:
                    return n
    except Exception:
        pass

    if candidates:
        return candidates[0]

    return raw


_POSITION_TAG_CACHE = {}


def _original_position_tag(p):
    """Pozisyonun emir AÇILIRKEN yazılan yorumu. Kısmi kapatmada broker pozisyon yorumunu "Scalper Partial" ile ezer;
    bu durumda giriş (IN) deal'inin yorumu geçmişten okunur (yeniden başlatmaya dayanıklı)."""
    tag = str(getattr(p, "comment", "") or "").strip()
    ticket = getattr(p, "ticket", None)
    if tag and not tag.lower().startswith("scalper"):
        _POSITION_TAG_CACHE[ticket] = tag
        return tag
    if ticket in _POSITION_TAG_CACHE:
        return _POSITION_TAG_CACHE[ticket]
    try:
        for d in mt5.history_deals_get(position=ticket) or []:
            if d.entry == mt5.DEAL_ENTRY_IN and str(d.comment or "").strip():
                _POSITION_TAG_CACHE[ticket] = str(d.comment).strip()
                return _POSITION_TAG_CACHE[ticket]
    except Exception:
        pass
    return tag


def get_symbol_trading_specs(
    symbol: str,
    base_sl: float = 8.0,
    base_tp: float = 20.0,
    base_be: float = 10.0,
    base_trail: float = 16.0,
    atr_pips: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Her parite ve emtia için doğru pip büyüklüğünü (pip_size),
    volatilite çarpanını (mult), basamak sayısını (digits) ve lot başına 1 pip dolar değerini döner.

    Özellikle Ons Altın (XAUUSD) için:
    - MT5 ve uluslararası piyasalarda 1 pip = 0.10 USD (10 point / 10 cent) kabul edilir.
    - Altın'ın yüksek oynaklığı ($4,200 seviyesinde dakikalık mumlar $2 - $5 hareket eder)
      nedeniyle 3.0x taban volatilite tamponu (min 24 pip / $2.40 USD) ve dinamik ATR tamponu uygulanır.
    - Erken başabaş (breakeven) stop kilitlenmesini engellemek için altın BE eşiği en az 25 pip ($2.50) olmalıdır.
    - Standart Forex paritelerinde de erken boğulmayı önlemek için BE eşiği en az 10.0 pip olmalıdır.
    """
    s = str(symbol).upper().replace("/", "").strip()
    clean_sym = s.split(".")[0].split("+")[0].split("-")[0].replace("#", "").strip()
    base_be_floored = max(10.0, base_be)

    if "XAU" in clean_sym or "GOLD" in clean_sym:
        pip_size = 0.10          # 1 pip = 0.10 USD (10 cent / 10 point)
        mult = 3.0               # 3.0x volatilite nefes alma çarpanı
        digits = 2
        pip_val = 10.0           # 1 lot (100 oz) * 0.10 USD = $10.0
        base_sl_pips = round(base_sl * mult, 1)
        base_tp_pips = round(base_tp * mult, 1)

        if atr_pips is not None and atr_pips > 0:
            eff_sl_pips = max(base_sl_pips, round(atr_pips * 1.5, 1))
        else:
            eff_sl_pips = base_sl_pips

        eff_tp_pips = max(base_tp_pips, round(eff_sl_pips * 1.83, 1))
        eff_be_pips = max(25.0, round(eff_sl_pips * 0.7, 1))
        eff_trail_pips = max(40.0, round(eff_sl_pips * 1.2, 1))

    elif "XAG" in clean_sym or "SILVER" in clean_sym:
        pip_size = 0.01          # 1 pip = 0.01 USD
        mult = 2.0
        digits = 3
        pip_val = 50.0           # 1 lot (5000 oz) * 0.01 USD = $50.0
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "USOIL" in clean_sym or "OIL" in clean_sym or "WTI" in clean_sym or "XTI" in clean_sym or "XBR" in clean_sym:
        pip_size = 0.01          # 1 pip = 0.01 USD (1 cent)
        mult = 2.0
        digits = 2
        pip_val = 1.0            # IC Markets: 1 lot (100 varil) * 0.01 USD = $1.00
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "JPY" in clean_sym:
        pip_size = 0.01          # 1 pip = 0.01 JPY (10 point)
        mult = 1.0
        digits = 3
        pip_val = 6.60
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(10.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "BTC" in clean_sym:
        pip_size = 1.0           # 1 pip = $1.00
        mult = 5.0
        digits = 2
        pip_val = 1.0
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(40.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "ETH" in clean_sym:
        pip_size = 1.0           # 1 pip = $1.00
        mult = 2.0
        digits = 2
        pip_val = 1.0            # IC Markets: contract_size 1.0 -> 1 lot * $1.0 = $1.00
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "SOL" in clean_sym:
        pip_size = 0.01          # 1 pip = $0.01
        mult = 2.0
        digits = 4
        pip_val = 0.01
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "BNB" in clean_sym:
        pip_size = 0.10          # 1 pip = $0.10
        mult = 2.0
        digits = 3
        pip_val = 0.10
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "XRP" in clean_sym:
        pip_size = 0.0001        # 1 pip = $0.0001
        mult = 2.0
        digits = 4
        pip_val = 0.0001
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "LNK" in clean_sym or "LINK" in clean_sym:
        pip_size = 0.01
        mult = 2.0
        digits = 3
        pip_val = 0.01
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "UNI" in clean_sym:
        pip_size = 0.01
        mult = 2.0
        digits = 4
        pip_val = 0.01
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "AVX" in clean_sym or "AVAX" in clean_sym:
        pip_size = 0.01
        mult = 2.0
        digits = 4
        pip_val = 0.01
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "ADA" in clean_sym:
        pip_size = 0.0001
        mult = 2.0
        digits = 5
        pip_val = 0.001
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "XTZ" in clean_sym:
        pip_size = 0.0001
        mult = 2.0
        digits = 5
        pip_val = 0.001
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "DATA" in clean_sym:
        pip_size = 0.0001
        mult = 2.0
        digits = 4
        pip_val = 0.01
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif "USTEC" in clean_sym or "NAS100" in clean_sym or "US100" in clean_sym or "NDX" in clean_sym:
        pip_size = 1.0           # 1 pip = 1.0 index point
        mult = 2.5
        digits = 2
        pip_val = 1.0            # IC Markets: contract_size 1.0 -> 1 lot * 1.0 point = $1.00
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(20.0, round(base_be_floored * mult, 1))
        eff_trail_pips = max(35.0, round(base_trail * mult, 1))

    elif "US30" in clean_sym or "DJ30" in clean_sym or "WS30" in clean_sym:
        pip_size = 1.0           # 1 pip = 1.0 index point
        mult = 3.0
        digits = 2
        pip_val = 1.0            # IC Markets: contract_size 1.0 -> 1 lot * 1.0 point = $1.00
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(25.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    elif any(k in clean_sym for k in ("JP225", "US2000", "UK100", "HK50", "SWI20", "DE40", "GER40")):
        # backend forex.py:3339 ile parite; drift kilidi test_bridge_spec_parity.
        # (2026-12-23 US2000/UK100 olayı: bu dal yokken semboller forex `else`'ine
        # düşüyordu → pip_size 0.0001/pip_val 10.0, SL broker min stop 0.05 point'a
        # çakılıyor, TP spread içinde kalıyordu ve 26 işlem 1–8 sn'de kapanıyordu.)
        pip_size = 1.0           # 1 pip = 1.0 index point
        mult = 3.0
        digits = 2
        pip_val = 1.0            # IC Markets: contract 1.0 → 1 puan = $1
        base_sl_calc = round(base_sl * mult, 1)
        eff_sl_pips = max(base_sl_calc, round(atr_pips * 1.5, 1)) if (atr_pips and atr_pips > 0) else base_sl_calc
        eff_tp_pips = max(round(base_tp * mult, 1), round(eff_sl_pips * 1.83, 1))
        eff_be_pips = max(25.0, round(eff_sl_pips * 0.75, 1))
        eff_trail_pips = max(round(base_trail * mult, 1), round(eff_sl_pips * 1.25, 1))

    elif len(clean_sym) == 6 and clean_sym[3:6] in ("CAD", "CHF", "GBP", "NZD", "AUD", "EUR"):
        quote = clean_sym[3:6]
        pip_size = 0.0001
        mult = 1.0
        digits = 5
        # Quote dövize göre yaklaşık 1 pip ($/lot) değeri:
        # GBP: 10 * GBPUSD (~13.3), CHF: 10 / USDCHF (~12.1), CAD: 10 / USDCAD (~7.1)
        # NZD: 10 * NZDUSD (~5.7), AUD: 10 * AUDUSD (~7.0), EUR: 10 * EURUSD (~11.3)
        pip_vals = {"GBP": 13.3, "CHF": 12.1, "CAD": 7.0, "NZD": 5.7, "AUD": 7.0, "EUR": 11.3}
        pip_val = pip_vals.get(quote, 10.0)
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(10.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    else:
        # Standart Forex (EURUSD, GBPUSD, AUDUSD, NZDUSD, USDCAD, USDCHF)
        pip_size = 0.0001        # 1 pip = 0.0001 (10 point)
        mult = 1.0
        digits = 5
        pip_val = 10.0
        eff_sl_pips = round(base_sl * mult, 1)
        eff_tp_pips = round(base_tp * mult, 1)
        eff_be_pips = max(10.0, round(base_be_floored * mult, 1))
        eff_trail_pips = round(base_trail * mult, 1)

    return {
        "pip_size": pip_size,
        "digits": digits,
        "pip_val": pip_val,
        "mult": mult,
        "sl_pips": eff_sl_pips,
        "tp_pips": eff_tp_pips,
        "be_pips": eff_be_pips,
        "trail_pips": eff_trail_pips,
    }


def pyramid_entry_gate(total_dir_profit: float, sl_protected_all: bool) -> "tuple[bool, str]":
    """P0 piramitleme kapısı (2026-12-24 Görev 3: eşik `<= 0` — saf, test edilebilir).

    `app.routers.forex.pyramid_entry_gate` ile birebir aynı kural:
      * toplam pnl <= 0 → RET (`pyramid_nonpositive_total`): eski `any()` kontrolü
        tek risksiz pozisyonla zarara ekleme deliği açıyordu; Görev 3 ile başabaş
        (0) toplam da ekleme için yeterli sayılmaz (istisna YOK, katı `> 0` şartı),
      * toplam pnl > 0 VE tüm katmanlar risksiz (SL girişte) → İZİN (istisna),
      * aksi halde +$2.00 kâr eşiği aranır.
    """
    if total_dir_profit <= 0.0:
        return False, (f"pyramid_nonpositive_total: aynı yönde açık pozisyonların toplam pnl'i "
                       f"sıfır veya negatif (${total_dir_profit:+.2f}); SL-korunma istisnası uygulanmaz")
    if sl_protected_all:
        return True, ""
    if total_dir_profit < 2.0:
        return False, f"mevcut pozisyon henüz yeterli kârda değil (${total_dir_profit:+.2f} < +$2.00)"
    return True, ""


def _trade_result(res, requested_volume: float) -> dict:
    if res is None:
        return {"success": False, "status": "unknown", "error": str(mt5.last_error())}
    code = res.retcode
    result = {
        "retcode": code, "broker_order": getattr(res, "order", None),
        "broker_deal": getattr(res, "deal", None),
    }
    partial = code == getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010)
    if partial or code == mt5.TRADE_RETCODE_DONE:
        volume = float(getattr(res, "volume", 0.0) or (0.0 if partial else requested_volume))
        return dict(result, success=True, status="partial" if partial else "filled",
                    filled_volume=volume, remaining_volume=max(0.0, requested_volume - volume))
    # Kabul edilmiş veya bağlantısı kesilmiş emir sonradan gerçekleşebilir.
    status = "unknown" if code in (10008, 10012, 10031) else "rejected"
    return dict(result, success=False, status=status, error=str(res.comment))


def _filled_position(res, symbol: str):
    deal = getattr(res, "deal", 0)
    order = getattr(res, "order", 0)
    if not order or not deal:
        return None
    # History and position snapshots may become visible in separate terminal calls.
    for attempt in range(3):
        # Some Python terminal builds resolve ticket by deal, others by order.
        # Never infer ownership from volume, symbol or direction alone.
        position_id = 0
        for key in dict.fromkeys((deal, order)):
            deals = mt5.history_deals_get(ticket=key) or ()
            position_id = next((d.position_id for d in deals
                                if d.ticket == deal and d.order == order), 0)
            if position_id:
                break
        if position_id:
            positions = mt5.positions_get(symbol=symbol) or ()
            for position in positions:
                if getattr(position, "identifier", position.ticket) == position_id:
                    return position
        if attempt < 2:
            time.sleep(0.1)
    return None


def execute_market_order(cmd: dict, *, settings: dict | None = None) -> dict:
    """MT5 üzerinde piyasa emri açar."""
    raw_symbol = cmd.get("symbol", "EURUSD").upper()
    direction = cmd.get("direction", "BUY").upper()
    if direction not in ("BUY", "SELL"):
        return {"success": False, "error": "Geçersiz emir yönü"}
    raw_lots = float(cmd.get("lots", 0.01))
    sl_pips = float(cmd.get("sl_pips", 12.0))
    tp_pips = float(cmd.get("tp_pips", 22.0))
    comment = str(cmd.get("comment", "Scalper Global"))[:31]

    # Sembolü MT5 broker formatına çözümle (Örn: USOIL -> XTIUSD)
    symbol = resolve_mt5_symbol(raw_symbol)
    if symbol != raw_symbol:
        print(f"  🔄 [SEMBOL EŞLEŞTİRME]: {raw_symbol} -> MT5 Sembolü: {symbol}")

    is_gold = ("XAU" in symbol or "GOLD" in symbol)
    is_crypto = any(k in symbol.upper() for k in ("BTC", "ETH", "SOL", "BNB", "XRP", "LNK", "LINK", "UNI", "AVX", "AVAX", "ADA", "XTZ", "DATA"))
    # "SPX" dalı emekliye ayrılan SPX500 için KALIR (bkz. forex.py _RETIRED_FOREX_SYMBOLS):
    # köprüde arşiv/manuel kayıt gelebilir; sınıflama doğru kalsın.
    is_index = ("USTEC" in symbol or "NAS100" in symbol or "US30" in symbol or "US100" in symbol or "DJ30" in symbol or "SPX" in symbol)
    is_oil = ("XTI" in symbol or "XBR" in symbol or "OIL" in symbol or "USOIL" in raw_symbol)

    # Ons Altın (XAUUSD) Soğuma Koruması (İlk startta dikkate alınmaz; yalnızca canlı kapanıştan sonra çalışır)
    global LAST_GOLD_EXIT_TIME, LAST_BTC_EXIT_TIME
    if is_gold and LAST_GOLD_EXIT_TIME > 0:
        cd_sec = float(CURRENT_SETTINGS.get("gold_cooldown_sec", HARD_MIN_GOLD_COOLDOWN_SEC))
        now_t = time.time()
        elapsed = now_t - LAST_GOLD_EXIT_TIME
        if 0 <= elapsed < cd_sec:
            rem = min(cd_sec, max(0.0, cd_sec - elapsed))
            err = f"Ons Altın soğuma kalkanı aktif: {int(rem)} sn kaldı (min {cd_sec:.0f}s)"
            print(f"  🛑 {err}")
            return {"success": False, "error": err}
        elif elapsed < 0:
            # Zaman kayması koruması (broker timezone uyumsuzluğu)
            LAST_GOLD_EXIT_TIME = 0.0

    # Bitcoin (BTCUSD) Soğuma Koruması (İlk startta dikkate alınmaz; canlı kapanış sonrası 60s)
    if is_crypto and LAST_BTC_EXIT_TIME > 0:
        cd_sec = 60.0
        now_t = time.time()
        elapsed = now_t - LAST_BTC_EXIT_TIME
        if 0 <= elapsed < cd_sec:
            rem = min(cd_sec, max(0.0, cd_sec - elapsed))
            err = f"Bitcoin soğuma kalkanı aktif: {int(rem)} sn kaldı (min 60s)"
            print(f"  🛑 {err}")
            return {"success": False, "error": err}
        elif elapsed < 0:
            LAST_BTC_EXIT_TIME = 0.0

    # Sembolü aktif et ve bilgileri çek
    if not mt5.symbol_select(symbol, True):
        err = f"Sembol seçilemedi: {symbol} (Orijinal: {raw_symbol}, Hata: {mt5.last_error()})"
        print(f"  ❌ [İŞLEM BAŞARISIZ]: {err}")
        return {"success": False, "error": err}

    s_info = mt5.symbol_info(symbol)
    if not s_info:
        err = f"Sembol bilgisi alınamadı: {symbol} (Orijinal: {raw_symbol})"
        print(f"  ❌ [İŞLEM BAŞARISIZ]: {err}")
        return {"success": False, "error": err}

    tick = mt5.symbol_info_tick(symbol)
    if not tick or not (0 < tick.bid <= tick.ask < math.inf):
        err = f"Canlı fiyat alınamadı: {symbol}"
        print(f"  ❌ [İŞLEM BAŞARISIZ]: {err}")
        return {"success": False, "error": err}

    # Minimum, Maksimum ve Adım (Step) Lot Kısıtları
    min_vol = float(s_info.volume_min) if s_info.volume_min > 0 else 0.01
    step_vol = float(s_info.volume_step) if s_info.volume_step > 0 else 0.01
    max_vol = float(s_info.volume_max) if s_info.volume_max > 0 else 50.0

    # Broker ve Yapılandırma Lot Kısıtları (Sunucu dinamik bakiye risk lotunu hesaplar)
    # 2026-10-10 denetim P2-4: kripto ve petrol, FX `max_forex_lot` (=10) tavanına
    # DÜŞMEMELİ. Motor kriptoda 50.0 tavan hesaplıyor; eski kod köprüde sessizce
    # 10'a kırpıyordu → motor "$X risk" derken gerçek risk başka oluyordu.
    if is_gold:
        configured_cap = float(CURRENT_SETTINGS.get("max_gold_lot", HARD_MAX_GOLD_LOT))
    elif is_crypto:
        configured_cap = max_vol
    elif is_oil:
        configured_cap = HARD_MAX_FOREX_LOT
    else:
        configured_cap = float(CURRENT_SETTINGS.get("max_forex_lot", HARD_MAX_FOREX_LOT))
    lot_ceiling = min(max_vol, configured_cap)

    # Sorgu hatası ile gerçekten boş portföyü ayır. Yön değişimi ayrı kapatma
    # komutuyla ve kapanış teyidiyle yapılır.
    active_now = mt5.positions_get()
    if active_now is None:
        return {"success": False, "error": "Pozisyon sorgusu başarısız"}
    active_now = [p for p in active_now if p.symbol in (symbol, raw_symbol)]
    if any((p.type == mt5.POSITION_TYPE_BUY) != (direction == "BUY") for p in active_now):
        return {"success": False, "error": "Ters pozisyonun kapanışı teyit edilmedi"}

    # Aynı sembolde aynı yönde maksimum açık pozisyon kontrolü (Varsayılan: 2)
    max_pos = int(cmd.get("max_positions_per_symbol") or CURRENT_SETTINGS.get("max_positions_per_symbol", 2))
    same_dir_positions = [p for p in active_now
                          if ("BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL") == direction]
    same_dir_count = len(same_dir_positions)
    if same_dir_count >= max_pos:
        err = f"{symbol} için {direction} yönünde zaten {same_dir_count} açık pozisyon var (Maksimum {max_pos} kuralı)."
        print(f"  🛑 {err}")
        return {"success": False, "error": err}

    if same_dir_positions:
        total_dir_profit = sum(getattr(pos, "profit", 0.0) for pos in same_dir_positions)
        # P0 (2026-12-24) piramitleme deliği düzeltmesi + Görev 3 (`<= 0`): SL-korunmuş
        # istisnası artık yalnız TOPLAM pnl > 0 VE TÜM katmanlar risksizken geçerli;
        # toplam pnl <= 0 iken istisna YOK (eski `any()` tek risksiz pozisyonla, diğeri
        # zarardayken, zarara ekleme izni veriyordu). Motor tarafındaki
        # `app.routers.forex.pyramid_entry_gate` ile birebir aynı kural.
        def _sl_at_entry(pos) -> bool:
            sl_v = float(getattr(pos, "sl", 0.0) or 0.0)
            en = float(getattr(pos, "price_open", 0.0) or 0.0)
            return (direction == "BUY" and sl_v > en > 0) or (direction == "SELL" and 0 < sl_v < en)
        sl_protected_all = all(_sl_at_entry(pos) for pos in same_dir_positions)
        gate_ok, gate_err = pyramid_entry_gate(total_dir_profit, sl_protected_all)
        if not gate_ok:
            if gate_err.startswith("pyramid_nonpositive_total"):
                err = (f"pyramid_nonpositive_total: {symbol} {direction} yönünde açık {same_dir_count} "
                       f"pozisyonun toplam pnl'i sıfır veya negatif (${total_dir_profit:+.2f}) — "
                       "SL-korunma istisnası uygulanmaz. Zarara/başabaşa ekleme engellendi!")
            else:
                err = (f"{symbol} {direction} yönünde açık {same_dir_count} pozisyon henüz yeterli "
                       f"kârda/risksiz değil (${total_dir_profit:+.2f} < +$2.00). Zarara ekleme engellendi!")
            print(f"  🛑 [PİRAMİTLEME ENGELİ]: {err}")
            return {"success": False, "error": err}

    spec = get_symbol_trading_specs(symbol)
    # Altın için stop mesafesini dinamik spec koruma seviyesinin altına düşürme
    if is_gold:
        sl_pips = max(sl_pips, spec["sl_pips"])
        tp_pips = max(tp_pips, spec["tp_pips"])

    digits = s_info.digits if s_info else spec["digits"]
    pip_size = spec["pip_size"]

    # Broker minimum stop mesafesi (trade_stops_level) ve point hesaplama
    point = getattr(s_info, "point", 0.0) or (10.0 ** (-digits))
    stops_level = getattr(s_info, "trade_stops_level", 0) or getattr(s_info, "stops_level", 0) or 0
    # MT5 10016 koruması: Stop fiyatı cari fiyata broker stops_level'dan yakın olamaz
    min_stop_dist = max(stops_level * point, point * 5.0)

    # 2026-12-23 US2000/UK100 olayı savunması: SL/TP asla spread içinde kalmasın.
    # (26 işlem 1–8 sn'de kapandı; spec drift'i yüzünden SL broker min stop'a
    # çakılıyor, TP tam spread genişliğindeydi.) Motorun istediği SL/TP spread'in
    # 3 katından dar ise emir GÖNDERİLMEZ — mesafeyi sessizce genişletmek risk
    # bütçesini gizlice büyütür.
    spread_points = float(tick.ask) - float(tick.bid)
    min_sl = 3.0 * spread_points
    if sl_pips > 0 and sl_pips * pip_size < min_sl:
        err = f"SL spread'e göre çok dar (sl={sl_pips * pip_size:.1f} puan, spread={spread_points:.1f} puan; min 3x)"
        print(f"  🛑 [SPREAD VETOSU]: {err}")
        return {"success": False, "error": err}
    if tp_pips > 0 and tp_pips * pip_size < min_sl:
        err = f"TP spread'e göre çok dar (tp={tp_pips * pip_size:.1f} puan, spread={spread_points:.1f} puan; min 3x)"
        print(f"  🛑 [SPREAD VETOSU]: {err}")
        return {"success": False, "error": err}

    if direction == "BUY":
        order_type = mt5.ORDER_TYPE_BUY
        price = tick.ask
        # BUY işlemi BID fiyatından kapanır; SL Bid altında, TP Ask üzerinde olmalıdır.
        sl_dist = max(sl_pips * pip_size, min_stop_dist, min_sl) if sl_pips > 0 else 0.0
        sl = round(tick.bid - sl_dist, digits) if sl_pips > 0 else 0.0
        if sl_pips > 0 and sl >= tick.bid - min_stop_dist:
            sl = round(tick.bid - min_stop_dist, digits)
        tp_dist = max(tp_pips * pip_size, min_stop_dist, min_sl) if tp_pips > 0 else 0.0
        tp = round(price + tp_dist, digits) if tp_pips > 0 else 0.0
        if tp_pips > 0 and tp <= price + min_stop_dist:
            tp = round(price + min_stop_dist, digits)
    else:
        order_type = mt5.ORDER_TYPE_SELL
        price = tick.bid
        # SELL işlemi ASK fiyatından kapanır; SL Ask üzerinde, TP Bid altında olmalıdır.
        sl_dist = max(sl_pips * pip_size, min_stop_dist, min_sl) if sl_pips > 0 else 0.0
        sl = round(tick.ask + sl_dist, digits) if sl_pips > 0 else 0.0
        if sl_pips > 0 and sl <= tick.ask + min_stop_dist:
            sl = round(tick.ask + min_stop_dist, digits)
        tp_dist = max(tp_pips * pip_size, min_stop_dist, min_sl) if tp_pips > 0 else 0.0
        tp = round(price - tp_dist, digits) if tp_pips > 0 else 0.0
        if tp_pips > 0 and tp >= price - min_stop_dist:
            tp = round(price - min_stop_dist, digits)

    # order_calc_profit hesabın para birimini kullanır. USD bütçesini bir başka
    # para birimiyle karşılaştırmak için kur bilgisi gerekir.
    account = mt5.account_info()
    if not account or getattr(account, "currency", "") != "USD":
        return {"success": False, "error": "USD risk bütçesi için USD MT5 hesabı gerekli"}
    if active_now and getattr(account, "margin_mode", None) != getattr(mt5, "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING", 2):
        return {"success": False, "error": "Netting hesabında mevcut pozisyona ekleme engellendi"}
    if str(account.login) != str(cmd.get("account_login", "")):
        return {"success": False, "error": "Emir hesabı değişti"}
    budget = float(cmd.get("risk_budget_usd") or 0)
    if not all(math.isfinite(n) and n > 0 for n in (raw_lots, price, sl, min_vol, step_vol, lot_ceiling)):
        return {"success": False, "error": "Geçerli lot ve SL gerekli"}
    if (direction == "BUY" and sl >= price) or (direction == "SELL" and sl <= price):
        return {"success": False, "error": "SL giriş fiyatının yanlış tarafında"}
    # Broker volume_min ALTINDAKİ isteği yukarı yuvarlama → reddet (2026-12-24).
    # US2000 olayı: motor 0.3 lot istedi; köprü 1.0'a yuvarladı, gerçek risk bütçeyi
    # sessizce ~3x aştı. Bütçe aşımı (broker minimumunda) yine engellenmez, ama lot
    # minimumun üstüne çekilerek risk büyütülmez.
    if raw_lots < min_vol:
        err = f"istenen lot broker minimumunun altında (istenen={raw_lots}, min={min_vol})"
        print(f"  🛑 {err}")
        return {"success": False, "error": err}
    maximum_lots = min(raw_lots, lot_ceiling)
    steps = math.floor((maximum_lots - min_vol) / step_vol + 1e-9)
    lots = round(min_vol + steps * step_vol, 8)
    pnl = mt5.order_calc_profit(order_type, symbol, lots, price, sl)
    if pnl is None or not math.isfinite(pnl) or pnl >= 0:
        return {"success": False, "error": "Emir hacmi için stop riski hesaplanamadı"}
    risk_over_budget = bool(budget > 0 and -pnl > budget + 1e-8)

    # Dolum modunu broker desteğine göre seç (bitmask: 1=FOK, 2=IOC)
    filling = mt5.ORDER_FILLING_IOC
    if s_info.filling_mode & 2:
        filling = mt5.ORDER_FILLING_IOC
    elif s_info.filling_mode & 1:
        filling = mt5.ORDER_FILLING_FOK
    else:
        filling = mt5.ORDER_FILLING_RETURN

    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": lots,
        "type": order_type,
        "price": price,
        "sl": sl,
        "tp": tp,
        "deviation": 25,
        "magic": BRIDGE_MAGIC,
        "comment": comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }

    # 2026-10-28 kayma ölçümü: gönderim anı spread'i (pip) ve gecikme
    _slip_spread_pips = round((float(tick.ask) - float(tick.bid)) / pip_size, 2) if pip_size > 0 else None
    _slip_t0 = time.time()
    validation = _validate_command(cmd, settings) if settings is not None else None
    if validation:
        return validation
    res = mt5.order_send(req)
    _slip_latency_ms = round((time.time() - _slip_t0) * 1000.0, 1)
    result = _trade_result(res, lots)
    if risk_over_budget:
        result.update(risk_over_budget=True, actual_risk_usd=round(-pnl, 2), risk_budget_usd=round(budget, 2))
        print(f"  ⚠️ [RİSK NOTU]: {lots} lot stop riski ${-pnl:.2f} > bütçe ${budget:.2f} "
              f"(broker minimumu) — emir yine iletildi")
    if not result["success"]:
        return result

    position = _filled_position(res, symbol)
    protected = bool(position and _bridge_owned(position) and (
        0 < position.sl >= sl - point / 2 if direction == "BUY"
        else 0 < position.sl <= sl + point / 2
    ))
    result.update({
        "ticket": position.ticket if position else None,
        "protected": protected,
        "price": price,
        "fill_price": float(getattr(res, "price", 0.0) or 0.0) or None,
        "req_price": float(price),
        "spread_pips_exec": _slip_spread_pips,
        "latency_ms": _slip_latency_ms,
        "exec_ts": time.time(),
    })
    if not protected:
        result.update(status="unknown", success=False, error="Gerçekleşen işlemin broker SL'si doğrulanamadı")
    if protected:
        _acct_h, _leg_h, _msk_h, _srv_h = _ensure_active_account_context()
        # Kısmi Kâr Al hedefini açılan pozisyona bağla (server: partial_pips)
        partial_pips = float(cmd.get("partial_pips", 0.0) or 0.0)
        if partial_pips > 0 and bool(CURRENT_SETTINGS.get("partial_tp_enabled", True)):
            if position.ticket not in PARTIAL_TP_MAP:
                ptp_obj = {"target_pips": partial_pips, "done": False}
                PARTIAL_TP_MAP[position.ticket] = ptp_obj
                if _acct_h:
                    PARTIAL_TP_MAP.bind_owner(position.ticket, _acct_h)
                print(f"  💰 [KISMİ TP PLANI]: Bilet #{position.ticket} ilk kâr hedefi +{partial_pips:.1f}p")
        # Pozisyon bazlı BE/Trail çıkış planı (server: be_pips/trail_pips/be_lock_ratio — ATR'li).
        # Yoksa dynamic exits mevcut ATR'siz spec fallback'ine düşer (eski davranış korunur).
        cmd_be = float(cmd.get("be_pips", 0.0) or 0.0)
        cmd_trail = float(cmd.get("trail_pips", 0.0) or 0.0)
        cmd_disable_be = bool(cmd.get("disable_scalper_be", False))
        cmd_tp_cancel = cmd.get("tp_cancel_on_trail", None)
        cmd_sl_pips = float(cmd.get("sl_pips", 0.0) or 0.0)
        if cmd_be > 0 or cmd_trail > 0 or cmd_disable_be or cmd_tp_cancel is not None or cmd_sl_pips > 0:
            if position.ticket not in POSITION_EXITS:
                POSITION_EXITS[position.ticket] = {
                    "be_pips": cmd_be,
                    "trail_pips": cmd_trail,
                    "be_lock_ratio": float(cmd.get("be_lock_ratio", 0.0) or 0.0),
                    "sl_pips": cmd_sl_pips,
                    # 2026-10-13: Motor OPEN_ORDER cmd'si giriş ATR'sini (pips) taşıyorsa sakla;
                    # chandelier bunu köprü-içi yeniden hesaplamaya TERCİH eder (motor köprü tutarlılığı).
                    "entry_atr_pips": float(cmd.get("entry_atr_pips", 0.0) or 0.0),
                    "s3_signal_atr_pips": float(cmd.get("s3_signal_atr_pips") or 0.0),
                    "disable_scalper_be": cmd_disable_be,
                    "tp_cancel_on_trail": cmd_tp_cancel,
                    "hurst_regime": str(cmd.get("hurst_regime") or "UNKNOWN"),
                    "hmm_regime": str(cmd.get("hmm_regime") or "UNKNOWN"),
                }
                print(f"  🎯 [ÇIKIŞ PLANI]: Bilet #{position.ticket} BE {cmd_be:.1f}p / Trail {cmd_trail:.1f}p (motor cmd)")
                # t20 P1 Görev 3: çıkış planı diske yazılır → köprü restart'ında
                # açılmış pozisyon spec fallback'ine düşmez (BE/trail korunur).
                save_exit_profiles()
    return result


def _swap_catalog(symbols) -> dict:
    """Sembol → {"long": pip, "short": pip, "mode": int} taşıma kataloğu (2026-11-10).

    MT5 `swap_long/short` POINTS modunda **point** cinsindendir; ölçümle doğrulandı:
    **1 pip = 10 point** (3 ve 5 haneli semboller). Diğer modlarda çeviri yapılmaz → None
    (uydurma değer göndermiyoruz; tüketiciler None'ı "bilinmiyor" sayar).
    """
    out = {}
    for sym in list(symbols or []):
        i = mt5.symbol_info(sym)
        if i is None:
            continue
        if int(getattr(i, "swap_mode", 0) or 0) == mt5.SYMBOL_SWAP_MODE_POINTS:
            out[sym] = {"long": round(float(i.swap_long) / 10.0, 4),
                        "short": round(float(i.swap_short) / 10.0, 4),
                        "mode": int(i.swap_mode)}
        else:
            out[sym] = {"long": None, "short": None, "mode": int(getattr(i, "swap_mode", 0) or 0)}
    return out


def _bridge_owned(position) -> bool:
    return getattr(position, "magic", None) == BRIDGE_MAGIC


def execute_close_order(cmd: dict) -> dict:
    """Belirli bir MT5 açık pozisyonunu kapatır."""
    ticket = int(cmd.get("ticket", 0))
    positions = mt5.positions_get(ticket=ticket)
    if positions is None:
        return {"success": False, "status": "unknown", "error": "Pozisyon sorgusu başarısız"}
    if not positions:
        return {"success": True, "status": "filled", "ticket": ticket, "already_closed": True}

    pos = positions[0]
    if cmd.get("origin") != "manual" and not _bridge_owned(pos):
        return {"success": False, "status": "rejected", "error": "Pozisyon köprüye ait değil"}
    symbol = pos.symbol
    order_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY

    s_info = mt5.symbol_info(symbol)
    filling = mt5.ORDER_FILLING_IOC
    if s_info and (s_info.filling_mode & 2):
        filling = mt5.ORDER_FILLING_IOC
    elif s_info and (s_info.filling_mode & 1):
        filling = mt5.ORDER_FILLING_FOK
    else:
        filling = mt5.ORDER_FILLING_RETURN

    tick = mt5.symbol_info_tick(symbol)
    price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask

    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": pos.volume,
        "type": order_type,
        "position": ticket,
        "price": price,
        "deviation": 25,
        "magic": BRIDGE_MAGIC,
        "comment": "Scalper Close",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }

    validation = _validate_command(cmd, {})
    if validation:
        return validation
    res = mt5.order_send(req)
    result = _trade_result(res, pos.volume)
    result["ticket"] = ticket
    if result["status"] == "filled":
        remaining = mt5.positions_get(ticket=ticket)
        if remaining is None:
            return dict(result, success=False, status="unknown", error="Kapanış doğrulanamadı")
        if remaining:
            return dict(result, success=False, status="partial", remaining_volume=remaining[0].volume,
                        error="Broker'da açık pozisyon kaldı")
        _close_reason = str(cmd.get("reason") or "").strip()
        _reason_suffix = f" | Sebep: {_close_reason}" if _close_reason else ""
        print(f"  🏁 [POZİSYON KAPATILDI]: Bilet #{ticket} | {symbol} Kapatıldı @ {price}{_reason_suffix}")
        RECENTLY_CLOSED_TICKETS[ticket] = time.time()
        if "XAU" in symbol or "GOLD" in symbol:
            global LAST_GOLD_EXIT_TIME
            LAST_GOLD_EXIT_TIME = time.time()
        if "BTC" in symbol:
            global LAST_BTC_EXIT_TIME
            LAST_BTC_EXIT_TIME = time.time()
    elif result["status"] == "partial":
        result.update(success=False, error="Pozisyon kısmen kapandı")
    return result


def execute_close_partial(cmd: dict) -> dict:
    """Açık MT5 pozisyonunun belirtilen hacmini kısmen kapatır (Kısmi Kâr Al)."""
    ticket = int(cmd.get("ticket", 0))
    volume = float(cmd.get("volume", 0.0))
    positions = mt5.positions_get(ticket=ticket)
    if positions is None:
        return {"success": False, "status": "unknown", "error": "Pozisyon sorgusu başarısız"}
    if not positions:
        return {"success": False, "error": f"Pozisyon #{ticket} bulunamadı veya kapalı"}

    pos = positions[0]
    if cmd.get("origin") != "manual" and not _bridge_owned(pos):
        return {"success": False, "status": "rejected", "error": "Pozisyon köprüye ait değil"}
    symbol = pos.symbol
    s_info = mt5.symbol_info(symbol)
    min_vol = float(s_info.volume_min) if s_info and s_info.volume_min > 0 else 0.01
    step_vol = float(s_info.volume_step) if s_info and s_info.volume_step > 0 else 0.01

    if volume < min_vol or volume >= float(pos.volume):
        return {"success": False, "error": f"Kısmi hacim geçersiz: {volume} (min {min_vol}, pozisyon {pos.volume})"}
    if step_vol > 0:
        steps = round((volume - min_vol) / step_vol)
        volume = round(min_vol + (steps * step_vol), 2)
        if volume < min_vol or volume >= float(pos.volume):
            return {"success": False, "error": f"Kısmi hacim lot adımına uymuyor: {volume} (step {step_vol})"}

    order_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
    filling = mt5.ORDER_FILLING_IOC
    if s_info and (s_info.filling_mode & 2):
        filling = mt5.ORDER_FILLING_IOC
    elif s_info and (s_info.filling_mode & 1):
        filling = mt5.ORDER_FILLING_FOK
    else:
        filling = mt5.ORDER_FILLING_RETURN

    tick = mt5.symbol_info_tick(symbol)
    if not tick:
        return {"success": False, "error": f"Canlı fiyat alınamadı: {symbol}"}
    price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask

    req = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "position": ticket,
        "price": price,
        "deviation": 25,
        "magic": 825482,
        "comment": "Scalper Partial",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }

    validation = _validate_command(cmd, {})
    if validation:
        return validation
    result = _trade_result(mt5.order_send(req), volume)
    return dict(result, ticket=ticket)


def execute_modify_sltp(cmd: dict) -> dict:
    """Açık pozisyonun SL veya TP seviyesini günceller (Breakeven & Trailing).

    `tp` semantiği:
      - `tp > 0`        → TP bu seviyeye ayarlanır,
      - `tp == 0`       → MEVCUT TP KORUNUR (`pos.tp`) — eski davranış, aynen korunur,
      - `tp_action == "cancel"` → TP EMRİ SİLİNİR (mt5'te TP=0.0 gönderilir). Motor
        `tp_cancel_on_trail` ayarı açıkken trailing devreye girince bu sinyali yollar;
        `tp=0` bunu ifade EDEMEZDİ (0 zaten "koru" demek).
    """
    ticket = int(cmd.get("ticket", 0))
    sl = float(cmd.get("sl", 0.0))
    tp = float(cmd.get("tp", 0.0))
    cancel_tp = str(cmd.get("tp_action", "") or "").strip().lower() == "cancel"
    positions = mt5.positions_get(ticket=ticket)
    if positions is None:
        return {"success": False, "status": "unknown", "error": "Pozisyon sorgusu başarısız"}
    if not positions:
        return {"success": False, "error": f"Pozisyon #{ticket} bulunamadı"}

    pos = positions[0]
    if cmd.get("origin") != "manual" and not _bridge_owned(pos):
        return {"success": False, "status": "rejected", "error": "Pozisyon köprüye ait değil"}
    symbol = pos.symbol
    s_info = mt5.symbol_info(symbol)
    digits = s_info.digits if s_info else 5
    sl = round(sl, digits)
    tp = 0.0 if cancel_tp else (round(tp, digits) if tp > 0 else pos.tp)

    spec = get_symbol_trading_specs(symbol)
    pip_size = spec["pip_size"]
    # "Değişiklik yok" kısayolu: iptal isteğinde TP'nin ZATEN olmaması değişiklik yokluğudur;
    # aksi hâlde `tp == 0.0` burada yanlışlıkla "dokunma" sayılır ve iptal hiç uygulanmazdı.
    tp_unchanged = (pos.tp == 0.0) if cancel_tp else (tp == 0.0 or abs(tp - pos.tp) < (0.3 * pip_size))
    if abs(sl - pos.sl) < (0.3 * pip_size) and tp_unchanged:
        return {"success": True, "ticket": ticket, "message": "no changes"}

    req = {
        "action": mt5.TRADE_ACTION_SLTP,
        "position": ticket,
        "symbol": symbol,
        "sl": sl,
        "tp": tp,
    }

    validation = _validate_command(cmd, {})
    if validation:
        return validation
    res = mt5.order_send(req)
    if res and res.retcode == mt5.TRADE_RETCODE_DONE:
        if cancel_tp:
            print(f"  🎯 [TP İPTAL EDİLDİ]: Bilet #{ticket} ({symbol}) -> Sabit TP kaldırıldı, "
                  f"kazanç trailing/BE kilidiyle taşınacak (Yeni SL: {sl})")
        else:
            print(f"  🛡️ [DİNAMİK SL GÜNCELLENDİ]: Bilet #{ticket} ({symbol}) -> Yeni SL: {sl} (BE/Trailing)")
        return {"success": True, "ticket": ticket}
    else:
        err_msg = res.comment if res else str(mt5.last_error())
        print(f"  ⚠️ [SL GÜNCELLEME UYARISI]: Bilet #{ticket} -> {err_msg}")
        return dict(_trade_result(res, 0.0), ticket=ticket)


def execute_close_all(cmd: dict) -> dict:
    """Kapatma denemesinden sonra broker'daki kalan pozisyonları doğrular."""
    if cmd.get("origin") != "manual":
        return {"success": False, "status": "rejected", "error": "Toplu kapatma için manuel komut gerekli"}
    positions = mt5.positions_get()
    if positions is None:
        return {"success": False, "status": "unknown", "error": "İlk pozisyon sorgusu başarısız"}
    targets = {p.ticket for p in positions}
    outcomes = {}
    for p in positions:
        try:
            outcomes[p.ticket] = execute_close_order({**cmd, "ticket": p.ticket})
        except Exception as exc:
            outcomes[p.ticket] = {"success": False, "status": "unknown", "error": str(exc)}
    remaining = mt5.positions_get()
    if remaining is None:
        return {"success": False, "status": "unknown", "error": "Son pozisyon sorgusu başarısız",
                "target_tickets": sorted(targets), "outcomes": outcomes}
    remaining_by_ticket = {p.ticket: p.volume for p in remaining}
    closed_count = len(targets - remaining_by_ticket.keys())
    return {"success": not remaining_by_ticket,
            "status": "filled" if not remaining_by_ticket else "partial",
            "error": "Broker'da açık pozisyon kaldı" if remaining_by_ticket else None,
            "closed_count": closed_count, "target_tickets": sorted(targets),
            "remaining_positions": remaining_by_ticket, "outcomes": outcomes}


class _AccountScopedTicketDict(dict):
    """Her bilet kaydını yazıldığı anda aktif hesap+sunucu kimliğine bağlayan dict.

    Yerinde güncellenen dict/list değerleri (`POSITION_EXITS[t]["be_pips"] = ...`
    veya `POSITION_VELOCITY_HISTORY[t].append(...)`) ilk yazıldığı hesabın sahipliğini
    korur; `pop`/`__delitem__`/`clear`/`popitem` çağrıları sahiplik kaydını da siler.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self._owners: Dict[Any, str] = {}
        if args or kwargs:
            self.update(*args, **kwargs)

    @staticmethod
    def _resolve_current_owner() -> str:
        try:
            acc = mt5.account_info() if mt5 is not None else None
        except Exception:  # noqa: BLE001
            acc = None
        if acc is not None and isinstance(getattr(acc, "login", None), bool):
            return ""
        cur_hash, _leg, _msk, _srv = _exit_account_hashes()
        return cur_hash or ""

    def __setitem__(self, key: Any, value: Any) -> None:
        cur_owner = self._resolve_current_owner()
        if not cur_owner and key in self and self._owners.get(key, ""):
            # Kimlik belirsizken (bağlantı kesintisi vb.) doğrulanmış bir hesaba ait
            # mevcut kaydın sahipliğini veya değerini bozma.
            return
        self._owners[key] = cur_owner
        super().__setitem__(key, value)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            self[key] = default
        return self[key]

    def update(self, other: Any = (), /, **kwargs: Any) -> None:
        if hasattr(other, "keys"):
            for k in other.keys():
                self[k] = other[k]
        else:
            for k, v in other:
                self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self._owners.pop(key, None)

    def pop(self, key: Any, *args: Any) -> Any:
        self._owners.pop(key, None)
        return super().pop(key, *args)

    def popitem(self) -> Tuple[Any, Any]:
        k, v = super().popitem()
        self._owners.pop(k, None)
        return k, v

    def clear(self) -> None:
        super().clear()
        self._owners.clear()

    def owner_of(self, key: Any) -> str:
        return self._owners.get(key, "")

    def bind_owner(self, key: Any, owner_hash: str) -> None:
        if key in self:
            self._owners[key] = owner_hash

    def reassign_owner(self, old_hash: str, new_hash: str) -> None:
        for k, owner in list(self._owners.items()):
            if owner == old_hash:
                self._owners[k] = new_hash

    def purge_not_owned_by(self, cur_hash: str) -> None:
        for k in list(self.keys()):
            if self._owners.get(k, "") != cur_hash:
                self.pop(k, None)


POSITION_PROTECTION_MAP: _AccountScopedTicketDict = _AccountScopedTicketDict()  # ticket -> "BREAKEVEN" | "TRAILING"
PARTIAL_TP_MAP: _AccountScopedTicketDict = _AccountScopedTicketDict()  # ticket -> {"target_pips": float, "done": bool}
# ticket -> pozisyon bazlı çıkış parametreleri (server cmd'den; ATR'li motor değerleri).
# Köprü artık BE/Trail'i kendi ATR'siz spec'inden DEĞİL, işlemi açan motorun değerlerinden yönetir —
# spec çift kopyası (backend köprü ayrışması) kaynaklı erken-kar kesme/trailing sıkı-kilit düzeltmesi.
POSITION_EXITS: _AccountScopedTicketDict = _AccountScopedTicketDict()
# ticket -> açılıştan bu yana görülen en yüksek lehte kâr (pips). Chandelier trailing'in
# tepe-çapalı (peak-anchored) tabanı budur: replay kanıtı MFE - mult*ATR'nin tek iyileştiren
# kaldıraç olduğunu, sabit-pip mesafesinin (12/20/30/40p) düz kaldığını gösterdi (2026-10-13).
POSITION_MFE_PIPS: _AccountScopedTicketDict = _AccountScopedTicketDict()
# ticket -> giriş ATR'si (pips). İlk görüldüğünde BİR KEZ hesaplanır ve dondurulur; böylece
# chandelier mesafesi pozisyon yaşamı boyunca sabit kalır (yeniden hesaplama sürüklenmesi olmaz).
POSITION_ENTRY_ATR_PIPS: _AccountScopedTicketDict = _AccountScopedTicketDict()
POSITION_VELOCITY_HISTORY: _AccountScopedTicketDict = _AccountScopedTicketDict()
_PENDING_EXIT_PROFILES_RESTORE: bool = False
_ACTIVE_ACCOUNT_HASH: str = ""
_ACTIVE_ACCOUNT_LEGACY_HASH: str = ""
_ACTIVE_ACCOUNT_SERVER_BOUND: bool = False
_TICKET_STATE_MAPS = (
    POSITION_PROTECTION_MAP,
    PARTIAL_TP_MAP,
    POSITION_EXITS,
    POSITION_MFE_PIPS,
    POSITION_ENTRY_ATR_PIPS,
    POSITION_VELOCITY_HISTORY,
)

# ── t20 P1 Görev 3: pozisyon bazlı çıkış planı KALICILIĞI ────────────────────────────
# POSITION_EXITS bellek-içi olduğu için köprü restart'ında be_pips/trail_pips
# (ve entry_atr_pips/be_lock_ratio) KAYBOLUYORDU: açılmış pozisyon spec fallback'ine
# düşüyor (erken BE kâr kesme / sıkı trailing riski), backend'e de be/trail=0.0
# yankılanıyordu. Düzeltme: her yazımda ticket→profil tablosu atomik JSON dosyasına
# yazılır; köprü başlangıcında CANLI pozisyon ticket'larına uyan kayıtlar
# POSITION_EXITS'e geri yüklenir. Dosya yolu: `MT5_EXIT_PROFILES_PATH` env → repo
# `outputs/exit_profiles.json` → %LOCALAPPDATA%\Globall\exit_profiles.json.
# Hata toleranslı: kalıcılık hatası ASLA işlem döngüsünü kesmez.

def exit_profiles_path() -> Path:
    """Çıkış planı kalıcılık dosyası yolu (env → repo outputs → LOCALAPPDATA)."""
    env_p = str(os.environ.get("MT5_EXIT_PROFILES_PATH") or "").strip()
    if env_p:
        return Path(env_p)
    try:
        out_dir = Path(__file__).resolve().parent.parent / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir / "exit_profiles.json"
    except OSError:
        pass
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Globall" / "exit_profiles.json"


def _exit_account_hashes(
    account_login: Optional[Any] = None,
    account_server: Optional[Any] = None,
) -> Tuple[str, str, str, bool]:
    """Hesap kimliği (login + broker server) için SHA-256 özetleri ve maskeli gösterim döner.

    Dönen: `(primary_hash, legacy_login_hash, masked, has_server)`.
    `login` eksik, boş veya `'0'` ise `('', '', '', False)` döner.
    """
    raw_login = ""
    raw_server = ""
    acc = None
    try:
        acc = mt5.account_info() if mt5 is not None else None
    except Exception:  # noqa: BLE001
        acc = None

    if account_login is not None:
        cand = str(account_login).strip()
        if cand and cand != "0":
            raw_login = cand
    elif acc is not None:
        cand = str(getattr(acc, "login", "") or "").strip()
        if cand and cand != "0":
            raw_login = cand

    if not raw_login:
        return "", "", "", False

    if account_server is not None:
        raw_server = str(account_server).strip()
    elif acc is not None:
        acc_login = str(getattr(acc, "login", "") or "").strip()
        if account_login is None or acc_login == raw_login:
            raw_server = str(getattr(acc, "server", "") or "").strip()

    legacy_hash = hashlib.sha256(raw_login.encode("utf-8")).hexdigest()[:16]
    has_server = bool(raw_server)
    if has_server:
        primary_hash = hashlib.sha256(f"{raw_login}@{raw_server}".encode("utf-8")).hexdigest()[:16]
    else:
        primary_hash = legacy_hash
    tail = raw_login[-4:] if len(raw_login) >= 4 else raw_login
    return primary_hash, legacy_hash, f"#…{tail}", has_server


def _exit_account_identity(
    account_login: Optional[Any] = None,
    account_server: Optional[Any] = None,
) -> Tuple[str, str]:
    """Hesap kimliğini SHA-256 özeti ve maskeli gösterim olarak döner."""
    primary_hash, _legacy_hash, masked, _has_server = _exit_account_hashes(
        account_login, account_server
    )
    return primary_hash, masked


def _drop_ticket_from_all_maps(ticket: int) -> None:
    """Bir bileti bellek-içi tüm pozisyon durum haritalarından temizler."""
    for state_map in _TICKET_STATE_MAPS:
        state_map.pop(ticket, None)


def _ensure_active_account_context(
    account_login: Optional[Any] = None,
    account_server: Optional[Any] = None,
    *,
    mark_pending_on_switch: bool = True,
) -> Tuple[str, str, str, bool]:
    """Aktif hesap/sunucu kimliğini izler; hesap değişiminde `cur_hash` ile
    yazılmamış tüm bilet kayıtlarını bellek-içi haritalardan temizler.

    Kimlik belirsizse (`''`) belleğe ve aktif sahipliğe dokunmaz.
    """
    global _ACTIVE_ACCOUNT_HASH, _ACTIVE_ACCOUNT_LEGACY_HASH, _ACTIVE_ACCOUNT_SERVER_BOUND
    global _PENDING_EXIT_PROFILES_RESTORE

    cur_hash, cur_legacy_hash, cur_masked, has_server = _exit_account_hashes(
        account_login, account_server
    )
    if not cur_hash:
        return "", "", "", False

    if not _ACTIVE_ACCOUNT_HASH:
        _ACTIVE_ACCOUNT_HASH = cur_hash
        _ACTIVE_ACCOUNT_LEGACY_HASH = cur_legacy_hash
        _ACTIVE_ACCOUNT_SERVER_BOUND = has_server
        for state_map in _TICKET_STATE_MAPS:
            state_map.purge_not_owned_by(cur_hash)
    elif _ACTIVE_ACCOUNT_HASH != cur_hash:
        if (
            not _ACTIVE_ACCOUNT_SERVER_BOUND
            and has_server
            and _ACTIVE_ACCOUNT_HASH == cur_legacy_hash
        ):
            # Aynı hesabın broker server bilgisi sonradan geldi → sahipliği yükselt
            for state_map in _TICKET_STATE_MAPS:
                state_map.reassign_owner(_ACTIVE_ACCOUNT_HASH, cur_hash)
            _ACTIVE_ACCOUNT_HASH = cur_hash
            _ACTIVE_ACCOUNT_LEGACY_HASH = cur_legacy_hash
            _ACTIVE_ACCOUNT_SERVER_BOUND = True
        else:
            # Hesap veya broker sunucusu değişti → cur_hash'e ait olmayan tüm kayıtları temizle.
            # Kimlik belirsizken (owner == "") yazılmış kayıtlar yeni hesaba DEVREDİLMEZ.
            for state_map in _TICKET_STATE_MAPS:
                state_map.purge_not_owned_by(cur_hash)
            _ACTIVE_ACCOUNT_HASH = cur_hash
            _ACTIVE_ACCOUNT_LEGACY_HASH = cur_legacy_hash
            _ACTIVE_ACCOUNT_SERVER_BOUND = has_server
            if mark_pending_on_switch:
                _PENDING_EXIT_PROFILES_RESTORE = True

    return cur_hash, cur_legacy_hash, cur_masked, has_server


def save_exit_profiles(
    account_login: Optional[Any] = None,
    account_server: Optional[Any] = None,
) -> bool:
    """POSITION_EXITS'i atomik JSON olarak yazar (hata toleranslı; True=başarı).

    Hesap kimliği bilinmiyorsa mevcut dosyayı korumak için yazma yapmaz (False döner).
    """
    try:
        if account_login is not None:
            pre_hash = _exit_account_hashes(account_login, account_server)[0]
            if pre_hash:
                POSITION_EXITS.reassign_owner("", pre_hash)
                try:
                    _acc_now = mt5.account_info() if mt5 is not None else None
                except Exception:  # noqa: BLE001
                    _acc_now = None
                if _acc_now is not None and not isinstance(getattr(_acc_now, "login", None), (int, str)):
                    _mock_hash = _exit_account_hashes()[0]
                    if _mock_hash and _mock_hash != pre_hash:
                        POSITION_EXITS.reassign_owner(_mock_hash, pre_hash)
        acct_hash, _legacy_hash, acct_masked, has_server = _ensure_active_account_context(
            account_login, account_server, mark_pending_on_switch=True
        )
        if not acct_hash:
            return False
        # Boş tablo da yazılır (son kaydın silinişi diskteki stale'i temizler);
        # save yalnız değişimde çağrılır (insert/pop) → döngü maliyeti yok.
        p = exit_profiles_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        accounts_map: Dict[str, Any] = {}
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as ef:
                    existing = json.load(ef)
                if isinstance(existing, dict):
                    raw_accts = existing.get("accounts")
                    if isinstance(raw_accts, dict):
                        accounts_map = {
                            str(k): dict(v)
                            for k, v in raw_accts.items()
                            if isinstance(v, dict)
                        }
                    prev_hash = str(existing.get("account_hash") or "").strip()
                    prev_exits = existing.get("exits")
                    if (
                        prev_hash
                        and prev_hash != acct_hash
                        and prev_hash not in accounts_map
                        and isinstance(prev_exits, dict)
                    ):
                        accounts_map[prev_hash] = {
                            "account_masked": str(existing.get("account_masked") or ""),
                            "account_server_bound": bool(existing.get("account_server_bound", False)),
                            "saved_ts": existing.get("saved_ts", 0),
                            "exits": dict(prev_exits),
                        }
            except Exception:  # noqa: BLE001
                accounts_map = {}

        now_ts = time.time()
        cur_exits = {
            str(int(t)): dict(prof)
            for t, prof in POSITION_EXITS.items()
            if POSITION_EXITS.owner_of(t) == acct_hash
        }
        accounts_map[acct_hash] = {
            "account_masked": acct_masked,
            "account_server_bound": has_server,
            "saved_ts": now_ts,
            "exits": cur_exits,
        }
        data = {
            "version": 1,
            "saved_ts": now_ts,
            "account_hash": acct_hash,
            "account_masked": acct_masked,
            "account_server_bound": has_server,
            "exits": cur_exits,
            "accounts": accounts_map,
        }
        tmp = p.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
        return True
    except Exception as exc:  # noqa: BLE001 — kalıcılık hatası ticareti kesmez
        print(f"  ⚠️ [ÇIKIŞ PLANI KAYIT]: {exc}")
        return False


def load_exit_profiles(
    live_tickets: Optional[Set[int]] = None,
    account_login: Optional[Any] = None,
    account_server: Optional[Any] = None,
) -> int:
    """Kayıtlı çıkış planlarını POSITION_EXITS'e geri yükler (t20 P1 Görev 3).

    `live_tickets` verilirse yalnız o ticket'lar yüklenir (stale/ticket-reuse
    temizliği — kapalı pozisyonun planı canlıya taşınmaz). `live_tickets is None`
    ise veya aktif hesap kimliği (`account_login` / `mt5.account_info()`) eksik/
    bilinmiyorsa yüklemeyi erteler (`_PENDING_EXIT_PROFILES_RESTORE=True`),
    dosyayı ve mevcut bellek-içi profilleri koruyarak 0 döner.
    Dönen: yüklenen kayıt sayısı; herhangi bir hatada 0 (fail-open).
    """
    global _PENDING_EXIT_PROFILES_RESTORE
    try:
        if live_tickets is None:
            _PENDING_EXIT_PROFILES_RESTORE = True
            return 0
        cur_hash, cur_legacy_hash, cur_masked, has_server = _ensure_active_account_context(
            account_login, account_server, mark_pending_on_switch=False
        )
        if not cur_hash:
            _PENDING_EXIT_PROFILES_RESTORE = True
            return 0
        p = exit_profiles_path()
        if not p.exists():
            _PENDING_EXIT_PROFILES_RESTORE = False
            return 0
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            _PENDING_EXIT_PROFILES_RESTORE = False
            return 0

        exits: Optional[Dict[str, Any]] = None
        accounts_map = data.get("accounts")
        if isinstance(accounts_map, dict):
            acct_entry = accounts_map.get(cur_hash)
            if isinstance(acct_entry, dict) and isinstance(acct_entry.get("exits"), dict):
                exits = acct_entry.get("exits")
            elif cur_legacy_hash and cur_legacy_hash != cur_hash:
                leg_entry = accounts_map.get(cur_legacy_hash)
                if (
                    isinstance(leg_entry, dict)
                    and not bool(leg_entry.get("account_server_bound", False))
                    and isinstance(leg_entry.get("exits"), dict)
                ):
                    exits = leg_entry.get("exits")

        if exits is None:
            file_hash = str(data.get("account_hash") or "").strip()
            file_masked = str(data.get("account_masked") or "yok")
            if not file_hash:
                # Eski/eksik account_hash içermeyen format: yanlış hesaba uygulanmaz, dosya korunur.
                _PENDING_EXIT_PROFILES_RESTORE = False
                return 0
            file_server_bound = bool(data.get("account_server_bound", False))
            if file_server_bound:
                if not has_server or file_hash != cur_hash:
                    print(
                        f"  ⚠️ [ÇIKIŞ PLANI]: hesap/sunucu değişti (dosya={file_masked}, aktif={cur_masked}) — eski profiller atlandı"
                    )
                    _PENDING_EXIT_PROFILES_RESTORE = False
                    return 0
            elif file_hash not in (cur_hash, cur_legacy_hash):
                print(
                    f"  ⚠️ [ÇIKIŞ PLANI]: hesap değişti (dosya={file_masked}, aktif={cur_masked}) — eski profiller atlandı"
                )
                _PENDING_EXIT_PROFILES_RESTORE = False
                return 0
            raw_exits = data.get("exits")
            exits = raw_exits if isinstance(raw_exits, dict) else None

        if not isinstance(exits, dict):
            _PENDING_EXIT_PROFILES_RESTORE = False
            return 0
        loaded = 0
        for k, prof in exits.items():
            try:
                ticket = int(k)
            except (TypeError, ValueError):
                continue
            if not isinstance(prof, dict):
                continue
            if ticket not in live_tickets:
                continue
            if ticket not in POSITION_EXITS:
                prof_copy = dict(prof)
                POSITION_EXITS[ticket] = prof_copy
                POSITION_EXITS.bind_owner(ticket, cur_hash)
                loaded += 1
        _PENDING_EXIT_PROFILES_RESTORE = False
        return loaded
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠️ [ÇIKIŞ PLANI YÜKLEME]: {exc}")
        return 0


CURRENT_SETTINGS: Dict[str, Any] = {
    "breakeven_pips": 14.0,
    "trailing_stop_pips": 20.0,
    "sl_pips": 8.0,
    "tp_pips": 20.0,
    "max_forex_lot": 10.0,
    "max_gold_lot": 10.0,
    "gold_cooldown_sec": 60.0,
    # 2026-10-13: Chandelier trailing çarpanı. 0.0 (yok sayılır) → bugünkü sabit-pip davranışı
    # BİREBİR korunur; motor /mt5/sync ile >0 gönderirse tepe-çapalı trailing devreye girer.
    "chandelier_atr_mult": 0.0,
    "breakeven_enabled": False,
    "tp_cancel_on_trail": False,
}


def _compute_atr_pips(sym: str, pip_size: float) -> float:
    """M5 son 20 barın basit (high-low) ortalamasını pips cinsinden ATR olarak döndürür.

    2026-10-13: Chandelier trailing'in tepe-çapalı mesafesi `mult * ATR` ile ölçeklenir.
    Kasıtlı olarak BASİT ve deterministiktir (Wilder/true-range yumuşatması yok) — replay
    kanıtı bu formülle üretildi. HERHANGİ bir arızada (bar yok, istisna, pip_size<=0) 0.0
    döner ve ASLA raise etmez; 0.0 çağıran tarafta chandelier'i devre dışı bırakır.
    """
    try:
        if pip_size <= 0:
            return 0.0
        bars = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M5, 0, 20)
        if bars is None or len(bars) == 0:
            return 0.0
        ranges = [float(b["high"]) - float(b["low"]) for b in bars]
        if not ranges:
            return 0.0
        atr_price = sum(ranges) / len(ranges)
        return atr_price / pip_size
    except Exception as e:
        print(f"  ⚠️ [ATR HESAP HATASI]: {sym} — {e} (chandelier devre dışı)")
        return 0.0


def check_and_apply_dynamic_exits(be_pips: float, trail_pips: float):
    """Her açık MT5 pozisyonu için Breakeven ve Trailing Stop seviyelerini yerel olarak denetler ve uygular."""
    acct_hash, _leg, _msk, _srv = _ensure_active_account_context()
    if not acct_hash:
        return
    positions = mt5.positions_get()
    if positions is None:
        return

    active_tickets = {p.ticket for p in positions}
    if _PENDING_EXIT_PROFILES_RESTORE:
        load_exit_profiles(active_tickets)
    for old_t in list(POSITION_PROTECTION_MAP.keys()):
        if old_t not in active_tickets:
            POSITION_PROTECTION_MAP.pop(old_t, None)
    for old_t in list(PARTIAL_TP_MAP.keys()):
        if old_t not in active_tickets:
            PARTIAL_TP_MAP.pop(old_t, None)
    for old_t in list(POSITION_EXITS.keys()):
        if old_t not in active_tickets:
            POSITION_EXITS.pop(old_t, None)
            # t20 P1 Görev 3: kapanan pozisyonun planı diskten de düşülür
            # (stale kayıt sonraki restart'ta canlıya taşınmaz).
            save_exit_profiles()
    # 2026-10-13: Chandelier durumunu da kapanan ticket'lar için temizle (sızıntı/bilet-reuse önlemi).
    for old_t in list(POSITION_MFE_PIPS.keys()):
        if old_t not in active_tickets:
            POSITION_MFE_PIPS.pop(old_t, None)
    for old_t in list(POSITION_ENTRY_ATR_PIPS.keys()):
        if old_t not in active_tickets:
            POSITION_ENTRY_ATR_PIPS.pop(old_t, None)
    for old_t in list(POSITION_VELOCITY_HISTORY.keys()):
        if old_t not in active_tickets:
            POSITION_VELOCITY_HISTORY.pop(old_t, None)

    for p in positions:
        if not _bridge_owned(p):
            continue
        ticket = p.ticket
        sym = p.symbol
        s_info = mt5.symbol_info(sym)
        if not s_info:
            continue

        spec = get_symbol_trading_specs(sym, base_be=be_pips, base_trail=trail_pips)
        digits = s_info.digits if s_info else spec["digits"]
        pip_size = spec["pip_size"]
        eff_be_pips = spec["be_pips"]
        eff_trail_pips = spec["trail_pips"]

        # Pozisyon bazlı çıkış planı (motor cmd'siyle açılan işlem) — spec fallback'i ezer
        pos_exits = POSITION_EXITS.get(ticket)
        if pos_exits:
            if float(pos_exits.get("be_pips", 0.0)) > 0:
                eff_be_pips = float(pos_exits["be_pips"])
            if float(pos_exits.get("trail_pips", 0.0)) > 0:
                eff_trail_pips = float(pos_exits["trail_pips"])

        direction = "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"
        entry_p = p.price_open
        cur_p = p.price_current
        cur_sl = p.sl
        cur_tp = p.tp

        if direction == "BUY":
            pnl_pips = round((cur_p - entry_p) / pip_size, 4)
        else:
            pnl_pips = round((entry_p - cur_p) / pip_size, 4)

        # 2026-10-13: Chandelier trailing durumu — TICKET BAZLI (döngü bazlı DEĞİL).
        # MFE: açılıştan beri görülen en yüksek lehte kâr (pips). Entry ATR: ilk görülüşte BİR KEZ
        # hesaplanıp dondurulur; motor cmd'si değer verdiyse tercih edilir, yoksa köprü M5'ten hesaplar.
        # Değer 0.0 olsa bile saklanır ki bir daha hesaplanmasın (tek-seferlik sözleşmesi).
        _chand_mult_now = float(CURRENT_SETTINGS.get("chandelier_atr_mult", 0.0) or 0.0)
        POSITION_MFE_PIPS[ticket] = max(POSITION_MFE_PIPS.get(ticket, 0.0), pnl_pips)
        if ticket not in POSITION_ENTRY_ATR_PIPS and _chand_mult_now > 0:
            _atr_from_cmd = float((POSITION_EXITS.get(ticket, {}) or {}).get("entry_atr_pips", 0.0) or 0.0)
            POSITION_ENTRY_ATR_PIPS[ticket] = _atr_from_cmd if _atr_from_cmd > 0 else _compute_atr_pips(sym, pip_size)

        # 0. KISMİ KÂR ALMA (Partial TP): İlk kâr hedefinde pozisyonun yarısı
        # kapatılır; kalan pozisyon için SL başabaş üstü net kâra çekilir.
        partial_cfg = PARTIAL_TP_MAP.get(ticket)
        if isinstance(partial_cfg, dict) and not partial_cfg.get("done") and bool(CURRENT_SETTINGS.get("partial_tp_enabled", True)):
            target_pips = float(partial_cfg.get("target_pips", 0.0) or 0.0)
            if target_pips > 0 and pnl_pips >= target_pips:
                partial_cfg["done"] = True
                half = round(float(p.volume) / 2.0, 2)
                vol_min = float(s_info.volume_min) if s_info.volume_min > 0 else 0.01
                closed_half = False
                if vol_min <= half < float(p.volume):
                    cres = execute_close_partial({"ticket": ticket, "volume": half})
                    closed_half = bool(cres.get("success"))
                partial_cfg["confirmed"] = closed_half
                remaining_vol = max(vol_min, round(float(p.volume) - float(cres.get("filled_volume", half)), 2)) if closed_half else float(p.volume)
                lock_dpp = max(0.0001, remaining_vol * spec["pip_val"])
                lock_pips = max(0.5, round(1.0 / lock_dpp, 1))
                if direction == "BUY":
                    lock_sl = round(entry_p + (lock_pips * pip_size), digits)
                    if lock_sl > cur_sl and lock_sl < cur_p:
                        mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": ticket, "symbol": sym, "sl": lock_sl, "tp": cur_tp})
                        print(f"  🛡️ [KISMİ TP KİLİDİ]: Bilet #{ticket} ({sym}) SL {lock_sl} (başabaş üstü net kâr)")
                else:
                    lock_sl = round(entry_p - (lock_pips * pip_size), digits)
                    if (cur_sl == 0.0 or lock_sl < cur_sl) and lock_sl > cur_p:
                        mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": ticket, "symbol": sym, "sl": lock_sl, "tp": cur_tp})
                        print(f"  🛡️ [KISMİ TP KİLİDİ]: Bilet #{ticket} ({sym}) SL {lock_sl} (başabaş üstü net kâr)")

        target_sl = None
        cur_profit = getattr(p, "profit", 0.0)
        vol = p.volume
        pip_val = spec["pip_val"]
        dollar_per_pip = max(0.0001, vol * pip_val)
        pips_for_1usd = max(0.5, round(1.0 / dollar_per_pip, 1))

        be_enabled = bool(CURRENT_SETTINGS.get("breakeven_enabled", False))
        pos_disable_be = bool((pos_exits or {}).get("disable_scalper_be", False))
        _sl0_ref = float((pos_exits or {}).get("sl_pips", 0.0) or 0.0)

        if pos_disable_be:
            # Fırsat Taraması (FRS) pozisyonları: 1.0R'ye ulaşana kadar scalper $1 BE ve
            # dar trailing uygulanmaz. 1.0R geçildikten sonra nefes alan Chandelier trailing
            # (MFE - max(chand_mult*ATR, 0.4R), taban +0.1R) devreye girer ve trendin
            # alabileceği kadar kâr taşıyabilmesi için sabit TP kaldırılır.
            _frs_mfe = float(POSITION_MFE_PIPS.get(ticket, 0.0) or 0.0)
            _frs_peak = max(pnl_pips, _frs_mfe)
            _frs_armed = (
                (_sl0_ref > 0 and _frs_peak >= _sl0_ref)
                or POSITION_PROTECTION_MAP.get(ticket) == "TRAILING"
            )
            cancel_tp = False
            if _frs_armed and _sl0_ref > 0:
                _frs_atr = float((pos_exits or {}).get("entry_atr_pips", 0.0) or 0.0)
                if _frs_atr <= 0:
                    _frs_atr = float(POSITION_ENTRY_ATR_PIPS.get(ticket, 0.0) or 0.0)
                _frs_mult = _chand_mult_now if _chand_mult_now > 0 else 1.0
                _frs_gap = (_frs_mult * _frs_atr) if _frs_atr > 0 else (0.5 * _sl0_ref)
                _frs_gap = max(_frs_gap, 0.4 * _sl0_ref)
                lock_pips = max(0.1 * _sl0_ref, round(_frs_peak - _frs_gap, 2))
                if direction == "BUY":
                    tr_sl = round(entry_p + (lock_pips * pip_size), digits)
                    if tr_sl > cur_sl and tr_sl < cur_p:
                        target_sl = tr_sl
                else:
                    tr_sl = round(entry_p - (lock_pips * pip_size), digits)
                    if (cur_sl == 0.0 or tr_sl < cur_sl) and tr_sl > cur_p:
                        target_sl = tr_sl
                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                if cur_tp > 0:
                    cancel_tp = True
        else:
            # Piyasa gürültüsü ve broker toleransı için dinamik nefes payı (headroom)
            # Erken boğulmayı engeller, fiyatın kâra doğru rahatça koşmasını sağlar
            min_headroom_pips = 4.0 if ("XAU" in sym or "GOLD" in sym) else (25.0 if "BTC" in sym else 3.5)

            # 1. BREAKEVEN (Başabaş / Net Kâr Kilidi) — yalnızca breakeven_enabled=True iken çalışır
            be_triggered = False
            if be_enabled:
                is_gold_sym = ("XAU" in sym or "GOLD" in sym)
                is_crypto_sym = any(k in sym.upper() for k in ("BTC", "ETH", "SOL", "BNB", "XRP", "LNK", "LINK", "UNI", "AVX", "AVAX", "ADA", "XTZ", "DATA"))
                # 2026-10-14 (Kol A — canlı↔replay paritesi): replay `pnl_extreme_pips` (bar tepesi)
                # kullanır, canlı `pnl_pips` (poll anı). Aynı formül canlıda sistematik olarak DAHA
                # SIKI kilit üretiyordu → replay'in ölçülmüş pozitifi canlıya taşınmıyordu. Açıkken
                # tetik ve kilit aynı tepeden (MFE) okunur. Kapalıyken davranış BİREBİR eski hâli.
                _be_from_mfe = bool(CURRENT_SETTINGS.get("be_lock_from_mfe", False))
                _mfe_now = float(POSITION_MFE_PIPS.get(ticket, 0.0) or 0.0)
                ref_pips = max(pnl_pips, _mfe_now) if _be_from_mfe else pnl_pips
                min_trigger_pips = pips_for_1usd + min_headroom_pips
                if eff_be_pips > 0:
                    min_trigger_pips = min(min_trigger_pips, eff_be_pips)

                _be_trig_atr = float(CURRENT_SETTINGS.get("be_trigger_atr_mult", 0.0) or 0.0)
                _be_trig_r = float(CURRENT_SETTINGS.get("be_trigger_r_mult", 0.0) or 0.0)
                _be_trig_atr_fam = (
                    float(CURRENT_SETTINGS.get("be_trigger_atr_mult_gold", 0.0) or 0.0) if is_gold_sym
                    else (float(CURRENT_SETTINGS.get("be_trigger_atr_mult_crypto", 0.0) or 0.0)
                          if is_crypto_sym else 0.0)
                )
                _atr_ref = float((POSITION_EXITS.get(ticket, {}) or {}).get("entry_atr_pips", 0.0) or 0.0)
                if _atr_ref <= 0:
                    _atr_ref = float(POSITION_ENTRY_ATR_PIPS.get(ticket, 0.0) or 0.0)
                _mult_atr = max(_be_trig_atr, _be_trig_atr_fam)
                if _mult_atr > 0 and _atr_ref > 0:
                    min_trigger_pips = max(min_trigger_pips, _mult_atr * _atr_ref)
                if _be_trig_r > 0 and _sl0_ref > 0:
                    min_trigger_pips = max(min_trigger_pips, _be_trig_r * _sl0_ref)
                # Nefes alma tabanı: _sl0_ref biliniyorsa 0.8R öncesinde asla boğma
                if _sl0_ref > 0:
                    min_trigger_pips = max(min_trigger_pips, 0.8 * _sl0_ref)

                if ref_pips >= min_trigger_pips:
                    be_triggered = True
                    # Kilitlenecek kâr mesafesi: Asla 1$ (pips_for_1usd) altına inmez; fiyata nefes payı bırakır.
                    if _sl0_ref > 0:
                        locked_pips = max(pips_for_1usd, round(_sl0_ref * 0.15, 1))
                    else:
                        locked_pips = max(pips_for_1usd, round(ref_pips * 0.25, 1))
                    if direction == "BUY":
                        be_sl = round(entry_p + (locked_pips * pip_size), digits)
                        if cur_sl < be_sl and be_sl < cur_p:
                            target_sl = be_sl
                            if POSITION_PROTECTION_MAP.get(ticket) != "TRAILING":
                                POSITION_PROTECTION_MAP[ticket] = "BREAKEVEN"
                    else:
                        be_sl = round(entry_p - (locked_pips * pip_size), digits)
                        if (cur_sl == 0.0 or cur_sl > be_sl) and be_sl > cur_p:
                            target_sl = be_sl
                            if POSITION_PROTECTION_MAP.get(ticket) != "TRAILING":
                                POSITION_PROTECTION_MAP[ticket] = "BREAKEVEN"

            # 1.5 HİBRİT KISMİ KÂR AL (TP1: 1.5R'de %65 Kârı Cebe Al, Kalan %35 Runner)
            # 2026-11-25: Sadece trailing'de yüzen kârın %40-50'si geri veriliyordu.
            # 1.5R'ye ulaşınca hacmin %65'ini anında realize et (sıfır geri verme),
            # kalan %35'i risksiz başabaş+$1 ile trailing runner olarak koştur.
            _ptp_already_done = (isinstance(partial_cfg, dict) and bool(partial_cfg.get("done"))) or (partial_cfg is True)
            if (
                not _ptp_already_done
                and _sl0_ref > 0
                and pnl_pips >= (1.5 * _sl0_ref)
                and float(getattr(p, "volume", 0.0) or 0.0) >= 0.02
            ):
                _cur_vol = float(p.volume)
                _close_vol = round(_cur_vol * 0.65, 2)
                _close_vol = max(0.01, min(_close_vol, round(_cur_vol - 0.01, 2)))
                if 0.01 <= _close_vol < _cur_vol:
                    _ptp_res = execute_close_partial({"ticket": ticket, "volume": _close_vol})
                    if _ptp_res.get("status") == "unknown":
                        PARTIAL_TP_MAP[ticket] = {"target_pips": round(1.5 * _sl0_ref, 1), "done": True, "confirmed": False}
                    if _ptp_res.get("success"):
                        PARTIAL_TP_MAP[ticket] = {"target_pips": round(1.5 * _sl0_ref, 1), "done": True}
                        print(
                            f"  💰 [HİBRİT TP1 · %65 REALİZE]: {sym} #{ticket} "
                            f"{_close_vol:.2f}/{_cur_vol:.2f} lot kapatıldı (+{pnl_pips:.1f}p ≥ 1.5R). "
                            f"Kalan {_cur_vol - _close_vol:.2f} lot risksiz runner."
                        )
                        # Kalan %35 runner için SL'yi en az başabaş+$1 seviyesine çek
                        if direction == "BUY":
                            _r_sl = round(entry_p + (pips_for_1usd * pip_size), digits)
                            if _r_sl < cur_p and (cur_sl == 0.0 or _r_sl > cur_sl):
                                target_sl = _r_sl if target_sl is None else max(target_sl, _r_sl)
                                POSITION_PROTECTION_MAP[ticket] = "BREAKEVEN"
                        else:
                            _r_sl = round(entry_p - (pips_for_1usd * pip_size), digits)
                            if _r_sl > cur_p and (cur_sl == 0.0 or _r_sl < cur_sl):
                                target_sl = _r_sl if target_sl is None else min(target_sl, _r_sl)
                                POSITION_PROTECTION_MAP[ticket] = "BREAKEVEN"

            # 2. TRAILING STOP (İz Süren Stop + 5 Kademeli Progressive Profit Ratchet)
            # BE kilitliyse (be_enabled ve >= 0.8R) VEYA pnl_pips >= max(eff_trail_pips, _sl0_ref) (en az 1.0R)
            chand_mult = float(CURRENT_SETTINGS.get("chandelier_atr_mult", 0.0) or 0.0)
            entry_atr = float(POSITION_ENTRY_ATR_PIPS.get(ticket, 0.0) or 0.0)
            mfe = float(POSITION_MFE_PIPS.get(ticket, 0.0) or 0.0)
            use_chandelier = chand_mult > 0 and entry_atr > 0 and mfe > 0

            # 5 Kademeli Progressive Profit Ratchet: kâr arttıkça takip mesafesi daralır.
            # Alt güvenlik tabanı: max(spread_pips * 2.5, 0.35 * entry_atr) — 1m fitilde erken stop koruması.
            _ratchet_mult = 1.0
            _ratchet_mfe_cap = None
            if _sl0_ref > 0:
                _r_peak = max(mfe, pnl_pips) / _sl0_ref
                if _r_peak >= 4.0:
                    _ratchet_mult, _ratchet_mfe_cap = 0.30, 0.18
                elif _r_peak >= 3.0:
                    _ratchet_mult, _ratchet_mfe_cap = 0.45, 0.25
                elif _r_peak >= 2.0:
                    _ratchet_mult, _ratchet_mfe_cap = 0.60, 0.35
                elif _r_peak >= 1.5:
                    _ratchet_mult, _ratchet_mfe_cap = 0.80, 0.45

            _cur_spread_pips = ((s_info.spread * s_info.point) / pip_size) if (s_info and pip_size > 0) else 0.0
            _min_trail_floor_pips = max(_cur_spread_pips * 2.5, (0.35 * entry_atr) if entry_atr > 0 else 0.0, 2.0)

            # Hıza Duyarlı (Velocity-Adaptive) Trailing: son 60 sn lehimize ivmelenme
            _now_vel = time.time()
            _vh = POSITION_VELOCITY_HISTORY.setdefault(ticket, [])
            _vh.append((_now_vel, pnl_pips))
            _cutoff_60s = _now_vel - 60.0
            while len(_vh) > 2 and _vh[0][0] < _cutoff_60s:
                _vh.pop(0)
            _vel_mult = 1.0
            if len(_vh) >= 2 and pnl_pips > 0:
                _vel_gain_60s = pnl_pips - _vh[0][1]
                _vel_ref = entry_atr if entry_atr > 0 else (_sl0_ref if _sl0_ref > 0 else 10.0)
                if _vel_ref > 0:
                    if _vel_gain_60s >= 1.2 * _vel_ref:
                        _vel_mult = 0.55  # Parabolik sıçrama: fitil tepesini hızla kilitle
                    elif _vel_gain_60s >= 0.7 * _vel_ref:
                        _vel_mult = 0.75  # Hızlı ivme: mesafeyi %25 daralt

            _hurst_reg = str((pos_exits or {}).get("hurst_regime") or "UNKNOWN")
            _hmm_reg = str((pos_exits or {}).get("hmm_regime") or "UNKNOWN")
            _regime_trail_mult = 0.80 if (_hurst_reg == "MEAN_REVERT" or _hmm_reg == "LOW_VOL_RANGE") else 1.0
            eff_chand_mult = chand_mult * _ratchet_mult * _vel_mult * _regime_trail_mult
            chand_dist_pips = eff_chand_mult * entry_atr
            if use_chandelier and _ratchet_mfe_cap is not None and mfe > 0:
                chand_dist_pips = min(chand_dist_pips, mfe * _ratchet_mfe_cap)
            if use_chandelier:
                chand_dist_pips = max(chand_dist_pips, _min_trail_floor_pips)
            chand_cand_pips = (mfe - chand_dist_pips) if use_chandelier else 0.0
            _trail_arm_threshold = max(eff_trail_pips, _sl0_ref)
            _trail_active = (
                POSITION_PROTECTION_MAP.get(ticket) == "BREAKEVEN"
                or pnl_pips >= _trail_arm_threshold
            )
            _chand_indep_armed = (
                bool(CURRENT_SETTINGS.get("chandelier_gate_independent", False))
                and use_chandelier and chand_cand_pips > 0 and _trail_active
            )
            if use_chandelier:
                _trail_gate = _trail_active or _chand_indep_armed
            else:
                _trail_gate = (eff_trail_pips > 0 and _trail_active)
            if _trail_gate:
                if use_chandelier:
                    if direction == "BUY":
                        # Tepe-çapalı kilit: SL = entry + (MFE - mult*ATR) pips
                        cand_sl = round(entry_p + (chand_cand_pips * pip_size), digits)
                        # Kilit asla 1$ Breakeven'in (pips_for_1usd) altına düşmez!
                        min_safe_sl = round(entry_p + (pips_for_1usd * pip_size), digits)
                        cand_sl = max(cand_sl, min_safe_sl)
                        if cand_sl > entry_p and cand_sl < cur_p:
                            if target_sl is None and cand_sl > cur_sl:
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                            elif target_sl is not None and cand_sl > target_sl:
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                    else:
                        cand_sl = round(entry_p - (chand_cand_pips * pip_size), digits)
                        # Kilit asla 1$ Breakeven'in (pips_for_1usd) üstüne çıkmaz!
                        min_safe_sl = round(entry_p - (pips_for_1usd * pip_size), digits)
                        cand_sl = min(cand_sl, min_safe_sl)
                        if cand_sl < entry_p and cand_sl > cur_p:
                            if target_sl is None and (cur_sl == 0.0 or cand_sl < cur_sl):
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                            elif target_sl is not None and cand_sl < target_sl:
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                else:
                    _fixed_trail_pips = eff_trail_pips * _ratchet_mult * _vel_mult
                    if _ratchet_mfe_cap is not None and mfe > 0:
                        _fixed_trail_pips = min(_fixed_trail_pips, mfe * _ratchet_mfe_cap)
                    _fixed_trail_pips = max(_fixed_trail_pips, _min_trail_floor_pips)
                    trail_dist = _fixed_trail_pips * pip_size
                    if direction == "BUY":
                        cand_sl = round(cur_p - trail_dist, digits)
                        # Trailing SL asla 1$ Breakeven seviyesinin altına düşmez!
                        min_safe_sl = round(entry_p + (pips_for_1usd * pip_size), digits)
                        cand_sl = max(cand_sl, min_safe_sl)
                        if cand_sl > entry_p:
                            if target_sl is None and cand_sl > cur_sl:
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                            elif target_sl is not None and cand_sl > target_sl:
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                    else:
                        cand_sl = round(cur_p + trail_dist, digits)
                        # Trailing SL asla 1$ Breakeven seviyesinin üstüne çıkmaz!
                        min_safe_sl = round(entry_p - (pips_for_1usd * pip_size), digits)
                        cand_sl = min(cand_sl, min_safe_sl)
                        if cand_sl < entry_p:
                            if target_sl is None and (cur_sl == 0.0 or cand_sl < cur_sl):
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"
                            elif target_sl is not None and cand_sl < target_sl:
                                target_sl = cand_sl
                                POSITION_PROTECTION_MAP[ticket] = "TRAILING"

            # TP İPTALİ (`tp_cancel_on_trail`): pozisyon bazlı geçersiz kılma (None -> CURRENT_SETTINGS).
            sl_in_profit = (cur_sl > entry_p) if direction == "BUY" else (cur_sl > 0 and cur_sl < entry_p)
            protection_active = (
                POSITION_PROTECTION_MAP.get(ticket) in ("BREAKEVEN", "TRAILING")
                or sl_in_profit                    # SL zaten başabaş üstü (trailing başlamış)
                or be_triggered                    # BE/koruma eşiği aşıldı (be_enabled=True iken)
            )
            pos_tp_cancel = (pos_exits or {}).get("tp_cancel_on_trail")
            _hybrid_runner_ready = (
                partial_cfg is True
                or (isinstance(partial_cfg, dict) and partial_cfg.get("done") and partial_cfg.get("confirmed", True))
                or (
                    float(getattr(p, "volume", 0.0) or 0.0) < 0.02
                    and _sl0_ref > 0
                    and pnl_pips >= (2.0 * _sl0_ref)
                )
            )
            tp_cancel_allowed = (
                (
                    bool(pos_tp_cancel) if pos_tp_cancel is not None
                    else bool(CURRENT_SETTINGS.get("tp_cancel_on_trail", False))
                )
                and _hybrid_runner_ready
            )
            cancel_tp = (
                protection_active
                and tp_cancel_allowed
                and cur_tp > 0
            )

        # Eğer yeni bir SL seviyesi belirlendiyse ve mevcut SL'den farklıysa emri MT5'e gönder
        if (target_sl is not None and abs(target_sl - cur_sl) >= (0.3 * pip_size)) or cancel_tp:
            req = {
                "action": mt5.TRADE_ACTION_SLTP,
                "position": ticket,
                "symbol": sym,
                "sl": target_sl if target_sl is not None else cur_sl,
                "tp": 0.0 if cancel_tp else cur_tp,
            }
            res = mt5.order_send(req)
            if res and res.retcode == mt5.TRADE_RETCODE_DONE:
                if cancel_tp:
                    print(f"  🎯 [TP İPTAL EDİLDİ]: Bilet #{ticket} ({sym} {direction}) — trailing aktif "
                          f"(+{pnl_pips:.1f}p), sabit TP kaldırıldı, kazanç trailing kilidiyle taşınacak")
                else:
                    label = "İz Süren Stop" if POSITION_PROTECTION_MAP.get(ticket) == "TRAILING" else "Başabaş (BE)"
                    print(f"  🛡️ [{label.upper()} KİLİTLENDİ]: Bilet #{ticket} ({sym} {direction}) | Yeni SL: {target_sl} (Kâr: +{pnl_pips:.1f}p)")


def _validate_command(cmd: dict, settings: dict) -> dict | None:
    opening = cmd.get("action") == "OPEN_ORDER"
    origin = cmd.get("origin")
    reason = None
    if opening or cmd.get("account_login") is not None:
        account = mt5.account_info()
        if (not account or str(account.login) != str(cmd.get("account_login", ""))
                or (cmd.get("account_server") and cmd["account_server"] != account.server)):
            reason = "Emir hesabı geçerli değil"
    if opening or cmd.get("expires_at") is not None:
        try:
            expires_at = float(cmd.get("expires_at"))
        except (TypeError, ValueError):
            expires_at = 0.0
        if not math.isfinite(expires_at) or expires_at <= time.time():
            reason = "Emir süresi doldu"
    if opening:
        if settings.get("positions_valid") is not True:
            reason = "Pozisyon görüntüsü doğrulanamadı"
        elif origin not in ("auto", "manual"):
            reason = "Emir kaynağı geçerli değil"
        elif not settings.get("generation") or cmd.get("generation") != settings["generation"]:
            reason = "Otomasyon nesli değişti"
        elif origin == "auto" and settings.get("auto_trade") is not True:
            reason = "Otomatik giriş kapalı"
    if reason:
        return {"success": False, "status": "rejected", "error": reason}
    return None


def execute_command(cmd: dict, settings: dict) -> dict:
    """Claim the command durably before the broker call and replay its result."""
    action = cmd.get("action")
    command_id = cmd.get("id")
    handlers = {
        "OPEN_ORDER": execute_market_order, "CLOSE_ORDER": execute_close_order,
        "CLOSE_PARTIAL": execute_close_partial, "CLOSE_ALL": execute_close_all,
        "MODIFY_SLTP": execute_modify_sltp,
    }
    if action not in handlers or not isinstance(command_id, str) or not command_id:
        return {"success": False, "status": "rejected", "error": "Emir kimliği veya türü eksik"}
    if action == "OPEN_ORDER":
        try:
            command_id = str(uuid.UUID(command_id))
        except ValueError:
            return {"success": False, "status": "rejected", "error": "Açılış için UUID gerekli"}
    unknown = {"success": False, "status": "unknown", "error": "Broker sonucu uzlaştırma bekliyor"}
    connection = None
    try:
        COMMAND_JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(COMMAND_JOURNAL)
        connection.execute("PRAGMA synchronous = FULL")
        with connection:
            connection.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, result TEXT)")
            claimed = connection.execute(
                "INSERT OR IGNORE INTO commands (id, result) VALUES (?, NULL)", (command_id,)
            ).rowcount
        if not claimed:
            cached = connection.execute("SELECT result FROM commands WHERE id = ?", (command_id,)).fetchone()
            return json.loads(cached[0]) if cached and cached[0] is not None else unknown

        try:
            result = _validate_command(cmd, settings)
            if result is None:
                result = (execute_market_order(cmd, settings=settings) if action == "OPEN_ORDER"
                          else handlers[action](cmd))
        except Exception as exc:
            result = dict(unknown, error=f"Emir sonucu belirsiz: {exc}")
        result.setdefault("status", "filled" if result.get("success") else "rejected")
        with connection:
            connection.execute("UPDATE commands SET result = ? WHERE id = ?", (json.dumps(result), command_id))
        return result
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return dict(unknown, error="Emir günlüğü okunamadı veya yazılamadı")
    finally:
        if connection is not None:
            connection.close()


def record_command_result(cmd: dict, res: "dict | None", error: "str | None" = None):
    """Bir emrin sonucunu (başarı/başarısızlık + retcode) sonraki sync'e kuyruklar.

    2026-10-10 P0-1: backend bu kanal olmadan reddedilen emri "açıldı" sanıyordu.
    """
    try:
        ok = bool(res.get("success")) if isinstance(res, dict) else False
        entry = {
            "id": cmd.get("id"),
            "cmd_id": cmd.get("id"),
            "action": str(cmd.get("action", "")).upper(),
            "symbol": str(cmd.get("symbol", "")).upper(),
            "ticket": cmd.get("ticket"),
            "success": ok,
            "retcode": (res or {}).get("retcode") if isinstance(res, dict) else None,
            "error": error or ((res or {}).get("error") if isinstance(res, dict) else None),
            "ts": time.time(),
        }
        # 2026-10-28 kayma ölçümü: OPEN_ORDER'da istek/fill fiyatı, icra spread'i ve
        # gecikme köprüden; sinyal alanları motorun komutundan aynen yankılanır
        # (backend `_record_slippage` → GET /api/forex/slippage).
        if isinstance(res, dict):
            for k in ("ticket", "fill_price", "req_price", "spread_pips_exec", "latency_ms", "exec_ts", "price",
                      "status", "protected", "filled_volume", "remaining_volume", "broker_order",
                      "broker_deal", "already_closed", "closed_count", "target_tickets", "remaining_positions", "outcomes"):
                if res.get(k) is not None:
                    entry[k] = res.get(k)
            if entry.get("ticket") is None and res.get("ticket") is not None:
                entry["ticket"] = res.get("ticket")
        for k in ("direction", "lots", "entry_source", "strategy_tag", "signal_price",
                  "signal_bar_time", "spread_pips_signal", "created_ts"):
            if cmd.get(k) is not None:
                entry[k] = cmd.get(k)
    except Exception as e:  # pragma: no cover - savunmacı
        entry = {
            "id": cmd.get("id") if isinstance(cmd, dict) else None,
            "cmd_id": cmd.get("id") if isinstance(cmd, dict) else None,
            "action": "UNKNOWN",
            "symbol": "",
            "success": False,
            "error": f"sonuç paketlenemedi: {e}",
            "ts": time.time(),
        }
    _COMMAND_RESULTS.append(entry)
    if len(_COMMAND_RESULTS) > _COMMAND_RESULT_CAP:
        # Backend'e ulaşamayan çok eski sonuçları düşür (yeni olanlar önemli)
        del _COMMAND_RESULTS[:-_COMMAND_RESULT_CAP]
    return entry


_POSITIONS_OBSERVED_AT: dict[tuple[str, str], float] = {}


def _exit_charges(history):
    """Allocate entry commission and fees once, prorated to each closing fill."""
    inventory = {}
    charges = {}
    for d in sorted(history, key=lambda row: (row.time_msc, row.ticket)):
        if d.entry not in (mt5.DEAL_ENTRY_IN, mt5.DEAL_ENTRY_OUT) or not d.position_id:
            continue
        volume, cents = inventory.get(d.position_id, (0.0, 0))
        cost = round((d.commission + getattr(d, "fee", 0.0)) * 100)
        if d.entry == mt5.DEAL_ENTRY_IN:
            inventory[d.position_id] = (volume + d.volume, cents + cost)
            continue
        # The entry may predate the terminal history window. Never invent a fee.
        allocated = round(cents * min(1.0, d.volume / volume)) if volume > 0 else 0
        charges[d.ticket] = (allocated + cost) / 100
        inventory[d.position_id] = (max(0.0, volume - d.volume), cents - allocated)
    return charges


def sync_with_server(api_base: str):
    """MT5 durumunu web sunucusuna raporlar ve bekleyen komutları çeker."""
    acc = mt5.account_info()
    if not acc:
        return False, [], {}, "MT5 hesabı bağlı değil"
    _ensure_active_account_context(acc.login, getattr(acc, "server", None))

    account_data = {
        "login": acc.login,
        "name": acc.name,
        "server": acc.server,
        "balance": acc.balance,
        "equity": acc.equity,
        "margin": acc.margin,
        "free_margin": acc.margin_free,
        "leverage": acc.leverage,
        "currency": acc.currency,
    }

    # Açık Pozisyonlar (Dinamik Koruma ve Rozet Bilgileri Dahil)
    positions = []
    be_threshold = float(CURRENT_SETTINGS.get("breakeven_pips", 10.0))
    trail_threshold = float(CURRENT_SETTINGS.get("trailing_stop_pips", 16.0))
    server_offset = _get_server_utc_offset()

    broker_positions = mt5.positions_get()
    account_key = (str(acc.server), str(acc.login))
    if broker_positions is not None:
        _POSITIONS_OBSERVED_AT[account_key] = time.time()
    for p in broker_positions or ():
        ticket = p.ticket
        sym = p.symbol
        s_info = mt5.symbol_info(sym)
        spec = get_symbol_trading_specs(sym, base_be=be_threshold, base_trail=trail_threshold)
        digits = s_info.digits if s_info else spec["digits"]
        pip_size = spec["pip_size"]
        eff_be_pips = spec["be_pips"]
        eff_trail_pips = spec["trail_pips"]

        direction = "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"
        entry_p = p.price_open
        cur_p = p.price_current
        cur_sl = p.sl
        cur_tp = p.tp

        if direction == "BUY":
            pnl_pips = round((cur_p - entry_p) / pip_size, 1)
        else:
            pnl_pips = round((entry_p - cur_p) / pip_size, 1)

        # Koruma Durumunu (Rozet) Belirle
        prot = POSITION_PROTECTION_MAP.get(ticket, "NORMAL")

        # Gerçek Stop Seviyesine Göre Doğrulama
        if cur_sl > 0:
            if direction == "BUY":
                if cur_sl >= round(entry_p + 1.0 * pip_size, digits):
                    prot = "TRAILING"
                elif cur_sl >= round(entry_p - 0.2 * pip_size, digits) and prot != "TRAILING":
                    prot = "BREAKEVEN"
            else:
                if cur_sl <= round(entry_p - 1.0 * pip_size, digits):
                    prot = "TRAILING"
                elif cur_sl <= round(entry_p + 0.2 * pip_size, digits) and prot != "TRAILING":
                    prot = "BREAKEVEN"

        # Kâr Pip Değerine Göre Doğrulama
        if prot == "NORMAL":
            if eff_trail_pips > 0 and pnl_pips >= eff_trail_pips:
                prot = "TRAILING"
            elif eff_be_pips > 0 and pnl_pips >= eff_be_pips:
                prot = "BREAKEVEN"

        prot_label = (
            "İz Süren Stop (Trailing)" if prot == "TRAILING"
            else ("Başabaş (BE)" if prot == "BREAKEVEN" else "Sabit SL")
        )

        # 2026-10-10 denetim P2-7: sonekli broker sembolü (BTCUSD.m) tam-eşitlik
        # yollarını kırmasın → uygulama sembolüne normalize edilir.
        mapped_sym = to_app_symbol(sym)
        pos_open_ts = int(p.time)
        # t13 Görev 3: pozisyon bazlı çıkış planı sync yüküne taşınır (POSITION_EXITS
        # cmd'den doldurulur; alan yoksa 0.0 → backend spec fallback, davranış değişmez).
        _pos_exit_meta = POSITION_EXITS.get(ticket, {})
        positions.append({
            "ticket": ticket,
            "magic": getattr(p, "magic", None),
            "symbol": mapped_sym,
            "mt5_symbol": sym,
            "direction": direction,
            "lots": p.volume,
            "entry_price": entry_p,
            "current_price": cur_p,
            "sl_price": cur_sl,
            "tp_price": cur_tp,
            "pnl_usd": round(p.profit, 2),
            "pnl_pips": pnl_pips,
            "protection": prot,
            "protection_label": prot_label,
            "breakeven_activated": (prot in ("BREAKEVEN", "TRAILING")),
            "trailing_activated": (prot == "TRAILING"),
            "open_time": datetime.datetime.fromtimestamp(pos_open_ts, datetime.timezone.utc).strftime("%H:%M:%S"),
            "open_ts": pos_open_ts,
            "open_ts_utc": pos_open_ts - server_offset,
            "be_pips": float(_pos_exit_meta.get("be_pips") or 0.0),
            "trail_pips": float(_pos_exit_meta.get("trail_pips") or 0.0),
            "s3_signal_atr_pips": float(_pos_exit_meta.get("s3_signal_atr_pips") or 0.0),
            # Açık pozisyonun strateji etiketi (emir açılışındaki yorum; panel rozet için)
            "strategy_tag": _original_position_tag(p),
        })

    # Kapanan işlem geçmişi (Broker zaman dilimi farkını tolere etmek için +2 gün buffer)
    deals = []
    now = datetime.datetime.now()
    from_date = now - datetime.timedelta(days=30)
    to_date = now + datetime.timedelta(days=2)
    history = mt5.history_deals_get(from_date, to_date) or []

    # Sadece kapanış (OUT) işlemlerini filtrele
    out_deals = [d for d in history if d.entry == mt5.DEAL_ENTRY_OUT]
    charges = _exit_charges(history)
    # Açılış (IN) işlemlerini pozisyon bazında hızlı erişim için indexle
    in_deals_by_pos = {cand.position_id: cand for cand in history if cand.entry == mt5.DEAL_ENTRY_IN}
    # En son 300 kapanmış işlemi dahil et
    for d in reversed(out_deals[-300:]):
        pos_id = d.position_id
        # Pozisyonun açılış biletini bul (in_deal)
        in_deal = in_deals_by_pos.get(pos_id)

        entry_p = in_deal.price if in_deal else d.price
        in_deal_ts = int(in_deal.time) if in_deal else None
        close_ts = int(d.time)
        open_time_str = datetime.datetime.fromtimestamp(in_deal_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if in_deal_ts else "-"
        close_time_str = datetime.datetime.fromtimestamp(close_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        direction = "BUY" if in_deal and in_deal.type == mt5.DEAL_TYPE_BUY else ("SELL" if d.type == mt5.DEAL_TYPE_BUY else "BUY")

        # Strateji etiketi: emir AÇILIRKEN yazılan `comment` giriş (IN) deal'inde durur
        # (kapanış deal'inde MT5 onu "[tp ...]/[sl ...]" ile ezer). Panelde/reportta
        # işlemin hangi algoritmayla açıldığı bu alandan okunur (2026-10-08).
        strategy_tag = str(in_deal.comment or "").strip() if in_deal else ""

        comment = str(d.comment or "")
        comment_l = comment.lower()
        d_reason_code = getattr(d, "reason", -1)
        reason = "IC Markets MT5"
        if "[tp" in comment_l or "tp " in comment_l or d_reason_code == getattr(mt5, "DEAL_REASON_TP", 5):
            reason = "🎯 Kâr Al (TP)"
        elif "[sl" in comment_l or "sl " in comment_l or d_reason_code == getattr(mt5, "DEAL_REASON_SL", 4):
            reason = "🛑 Zarar Durdur (SL)"
        elif "[be" in comment_l or "be " in comment_l:
            reason = "🛡️ Başabaş (BE)"
        elif d_reason_code == getattr(mt5, "DEAL_REASON_SO", 6):
            reason = "🛑 Stop Out (SO)"
        elif d.profit < -0.01 and "scalper close" not in comment_l:
            reason = f"🛑 Zarar ({comment if comment else 'SL/Piyasa'})"
        elif comment:
            reason = comment

        dur_sec = max(1, d.time - (in_deal.time if in_deal else d.time))
        dur_human = f"{dur_sec // 60} dk {dur_sec % 60} sn" if dur_sec >= 60 else f"{dur_sec} sn"

        # PnL Pip hesabı
        pips = 0.0
        spec = get_symbol_trading_specs(d.symbol)
        pip_size = spec["pip_size"]
        if direction == "BUY":
            pips = round((d.price - entry_p) / pip_size, 1)
        else:
            pips = round((entry_p - d.price) / pip_size, 1)

        # P2-7: kapanan deal'in sembolü de normalize edilir (seri-SL / EV / rapor yolları
        # `sym == "BTCUSD"` gibi tam-eşitlik kullanır; sonekli ad korumayı düşürürdü).
        mapped_deal_sym = to_app_symbol(d.symbol)
        deals.append({
            "id": f"MT5-{pos_id}",
            "ticket": pos_id,
            "symbol": mapped_deal_sym,
            "mt5_symbol": d.symbol,
            "display": mapped_deal_sym,
            "direction": direction,
            "lots": d.volume,
            "entry_price": entry_p,
            "exit_price": d.price,
            "profit": round(d.profit, 2),
            "pnl_usd": round(d.profit, 2),
            "pnl_pips": pips,
            "commission": charges.get(d.ticket, round(d.commission, 2)),
            "swap": round(d.swap, 2),
            "open_time": open_time_str,
            "exit_time": close_time_str,
            "time": close_ts,
            "closed_at_ts": close_ts,
            "duration_sec": dur_sec,
            "duration_human": dur_human,
            "exit_reason": reason,
            "exit_reason_title": reason,
            "outcome": "WIN" if d.profit + charges.get(d.ticket, d.commission) + d.swap >= 0 else "LOSS",
            # Emir açılışında yazılan strateji etiketi ("EAP-M5", "DONCH", "RADAR"...)
            # Broker yorumu 31 kr; backend bunu tam strateji adına çevirir.
            "strategy_tag": strategy_tag,
        })

    # Altın ve BTC kapanışlarını takip et (İlk startta geçmiş deals kalkanı tetiklemez!)
    global LAST_GOLD_EXIT_TIME, LAST_BTC_EXIT_TIME, INITIALIZED_DEALS, KNOWN_DEAL_TICKETS
    if not INITIALIZED_DEALS:
        for d in out_deals:
            KNOWN_DEAL_TICKETS.add(d.ticket)
        INITIALIZED_DEALS = True
        LAST_GOLD_EXIT_TIME = 0.0  # İlk start verildiğinde kalkan dikkate alınmaz
        LAST_BTC_EXIT_TIME = 0.0
    else:
        for d in out_deals:
            if d.ticket not in KNOWN_DEAL_TICKETS:
                KNOWN_DEAL_TICKETS.add(d.ticket)
                d_sym = str(d.symbol).upper()
                if "XAU" in d_sym or "GOLD" in d_sym:
                    # Canlı çalışma sırasında yeni bir altın pozisyonu kapandı: yerel zaman damgası
                    LAST_GOLD_EXIT_TIME = time.time()
                if "BTC" in d_sym:
                    # Canlı çalışma sırasında yeni bir BTC pozisyonu kapandı: yerel zaman damgası (60s kuralı)
                    LAST_BTC_EXIT_TIME = time.time()

    # MT5 Terminalinden anlık canlı fiyatları topla
    ticks_data = {}
    # ETHUSD 2026-10-07'de forex evreninden çıkarıldı — burada da kotasyon istenmez.
    check_syms = [
        # Majors (7)
        "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD",
        # Commodities / Crypto / Indices (4)
        "XAUUSD", "BTCUSD", "NAS100", "US30",
        # 7/24 & Hafta Sonu Kriptoları (10)
        "ETHUSD", "SOLUSD", "BNBUSD", "XRPUSD", "LNKUSD", "UNIUSD", "AVXUSD", "ADAUSD", "XTZUSD", "DATAUSD",
        # JPY Crosses (6)
        "GBPJPY", "EURJPY", "CHFJPY", "CADJPY", "AUDJPY", "NZDJPY",
        # EUR Crosses (5)
        "EURGBP", "EURCHF", "EURCAD", "EURAUD", "EURNZD",
        # GBP Crosses (4)
        "GBPCHF", "GBPAUD", "GBPCAD", "GBPNZD",
        # Other Crosses (5)
        "AUDCAD", "AUDNZD", "AUDCHF", "NZDCHF", "CADCHF",
        # USD Index
        "DXY",
    ]
    for s_check in check_syms:
        res_sym = resolve_mt5_symbol(s_check)
        t = mt5.symbol_info_tick(res_sym)
        if not t or t.bid <= 0:
            try:
                mt5.symbol_select(res_sym, True)
                t = mt5.symbol_info_tick(res_sym)
            except Exception:
                pass
        if t and t.bid > 0:
            ask_p = float(t.ask if t.ask > 0 else t.bid)
            last_p = float(t.last if t.last > 0 else ask_p)
            t_obj = {"bid": float(t.bid), "ask": ask_p, "last": last_p}
            ticks_data[s_check] = t_obj
            if res_sym != s_check:
                ticks_data[res_sym] = t_obj
        elif s_check == "DXY":
            # Vadeli DXY kontratında (DXY_Z6 vb.) anlık tick bid=0 dönebilir; son M5 bar kapanışını kullan
            try:
                rates = mt5.copy_rates_from_pos(res_sym, mt5.TIMEFRAME_M5, 0, 1)
                if rates is not None and len(rates) > 0:
                    close_p = float(rates[-1]["close"])
                    if close_p > 0:
                        t_obj = {"bid": close_p, "ask": close_p, "last": close_p}
                        ticks_data["DXY"] = t_obj
                        if res_sym != "DXY":
                            ticks_data[res_sym] = t_obj
            except Exception:
                pass

    payload = {
        "protocol_version": 2,
        "account": account_data,
        "positions": positions,
        "positions_valid": broker_positions is not None,
        "positions_observed_at": _POSITIONS_OBSERVED_AT.get(account_key),
        "deals": deals,
        "swaps": _swap_catalog(ticks_data.keys()),
        "ticks": ticks_data,
        "candles": _next_watch_candles(),
        "version": "1.0.2",
        # 2026-10-10 P0-1: önceki turda çalıştırılan emirlerin sonuçları.
        # Backend başarısız OPEN_ORDER'da soğumayı geri açar → hayalet pozisyon yok.
        "command_results": list(_COMMAND_RESULTS),
    }

    req_url = f"{api_base.rstrip('/')}/api/forex/mt5/sync"
    headers = {"Content-Type": "application/json", "User-Agent": "ScalperMT5Bridge/1.0"}
    bridge_token = (
        os.environ.get("MT5_BRIDGE_TOKEN", "").strip()
        or os.environ.get("FOREX_MT5_SYNC_TOKEN", "").strip()
        or os.environ.get("BINANCE_TR_BRIDGE_SECRET", "").strip()
    )
    if not bridge_token and os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as reg_key:
                for env_name in ("MT5_BRIDGE_TOKEN", "FOREX_MT5_SYNC_TOKEN", "BINANCE_TR_BRIDGE_SECRET"):
                    try:
                        val, _ = winreg.QueryValueEx(reg_key, env_name)
                        if val and str(val).strip():
                            bridge_token = str(val).strip()
                            os.environ[env_name] = bridge_token
                            break
                    except FileNotFoundError:
                        continue
        except Exception:
            pass
    if bridge_token:
        headers["X-Bridge-Token"] = bridge_token
    req = urllib.request.Request(
        req_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            # Backend "panelde şu mumlar bakılıyor" der → sonraki senkronda broker'dan çekilir
            watch = data.get("candle_watch")
            if isinstance(watch, list):
                was_empty = len(CANDLE_WATCH) == 0
                CANDLE_WATCH.clear()
                CANDLE_WATCH.extend(watch)
                if was_empty and CANDLE_WATCH:
                    global _CANDLE_TICK
                    _CANDLE_TICK = _CANDLE_PUSH_EVERY - 1
            # Sunucu sonuçları aldı → kuyruğu boşalt (yoksa her turda tekrar gönderilir)
            _COMMAND_RESULTS.clear()
            settings = dict(data.get("settings", {}))
            settings.update(auto_trade=data.get("auto_trade") is True,
                            generation=data.get("generation"),
                            positions_valid=broker_positions is not None)
            return True, data.get("commands", []), settings, None
    except urllib.error.HTTPError as he:
        return False, [], {}, f"HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, [], {}, str(e)


def main():
    parser = argparse.ArgumentParser(description="Scalper Agent IC Markets MT5 Bridge")
    parser.add_argument("--login", type=int, default=DEFAULT_LOGIN, help="MT5 Demo Hesap No")
    parser.add_argument("--password", type=str, default=DEFAULT_PASSWORD, help="MT5 Şifre")
    parser.add_argument("--server", type=str, default=DEFAULT_SERVER, help="MT5 Sunucu Adı")
    parser.add_argument("--terminal", type=str, default=DEFAULT_TERMINAL_PATH, help="MT5 terminal64.exe yolu")
    parser.add_argument("--api", type=str, default=DEFAULT_API_URL, help="Scalper Agent Web API adresi")
    args = parser.parse_args()

    print_banner()
    print(f"[*] API Sunucusu : {args.api}")
    print(f"[*] MT5 Hesabı   : {args.login} ({args.server})")
    print(f"[*] Terminal Yolu: {args.terminal}")
    print("-" * 70)

    if not connect_mt5(args.terminal, args.login, args.password, args.server):
        print("\n[ÇIKIŞ] Bağlantı kurulamadı. MT5'in açık ve Otomatik İşlem (Algo Trading) butonunun yeşil olduğundan emin olun.")
        sys.exit(1)

    print("\n[✓] Canlı Köprü Dinleme Döngüsü Başlatıldı. Çıkmak için Ctrl+C'ye basın.\n")

    # t20 P1 Görev 3: köprü restart'ında pozisyon bazlı çıkış planları (BE/Trail)
    # geri yüklenir — yalnız CANLI pozisyon ticket'larına uyan kayıtlar (stale
    # filtresi). Alan yoksa dynamic exits mevcut spec fallback'ine düşer (fail-open).
    try:
        _live_tickets = {p.ticket for p in (mt5.positions_get() or [])}
    except Exception:  # noqa: BLE001
        _live_tickets = None
    _restored = load_exit_profiles(_live_tickets)
    if _restored:
        print(f"[*] 📥 Çıkış planı geri yüklendi: {_restored} pozisyon ({exit_profiles_path().name})")

    sync_counter = 0
    last_err_time = 0.0
    first_sync = True

    while True:
        try:
            be_pips = float(CURRENT_SETTINGS.get("breakeven_pips", 10.0))
            trail_pips = float(CURRENT_SETTINGS.get("trailing_stop_pips", 16.0))
            # Her açık MT5 pozisyonu için yerel Dinamik Başabaş (BE) ve İz Süren Stop (Trailing) uygula
            check_and_apply_dynamic_exits(be_pips, trail_pips)

            success, commands, settings, err_msg = sync_with_server(args.api)

            if success:
                sync_counter += 1
                CURRENT_SETTINGS.update(settings)
                be_pips = float(CURRENT_SETTINGS.get("breakeven_pips", 10.0))
                trail_pips = float(CURRENT_SETTINGS.get("trailing_stop_pips", 16.0))

                if first_sync or sync_counter % 15 == 0:
                    first_sync = False
                    acc = mt5.account_info()
                    pos_count = len(mt5.positions_get() or [])
                    if acc:
                        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 🟢 Web Paneliyle Senkronize: Bakiye=${acc.balance:.2f} | Equity=${acc.equity:.2f} | Açık MT5 Pozisyon: {pos_count} (BE: {be_pips}p, Trail: {trail_pips}p)")
            else:
                now_t = time.time()
                if now_t - last_err_time > 10.0:
                    last_err_time = now_t
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] ⚠️ Sunucu senkronizasyon uyarısı: {err_msg}")

            for cmd in commands:
                action = cmd.get("action")
                print(f"\n⚡ [WEB SİNYALİ ALINDI]: {action} -> {cmd}")
                res = execute_command(cmd, settings)
                if not res.get("success"):
                    print(f"  ❌ [İŞLEM İPTAL/HATA]: {res.get('error')}")
                record_command_result(cmd, res)

            time.sleep(1.5)

        except KeyboardInterrupt:
            print("\n[DURDURULDU] Kullanıcı tarafından çıkış yapıldı.")
            break
        except Exception as e:
            print(f"[UYARI] Döngü hatası: {e}")
            time.sleep(3.0)

    mt5.shutdown()
    print("[KAPATILDI] MT5 bağlantısı güvenle kapatıldı.")


if __name__ == "__main__":
    main()
