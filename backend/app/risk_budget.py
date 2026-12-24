"""Ortak risk bütçe modülü — COZUMLER.md P0 Görev B (GÖLGE MOD).

Amaç
    FRS / RADAR / S3 / EAP kanallarının bugün ayrı ayrı (ve bazıları hiç)
    uyguladığı risk denetimlerini tek, saf ve kanal-bağımsız bir noktada
    toplar:

      1. Atomik bütçe rezervi  — eşzamanlı iki istek toplam limiti aşamaz
         (thread-safe: `threading.Lock`).
      2. Ortak para-yönü küme tavanı (USD-LONG / USD-SHORT / XAU / BTC / IDX
         ... kümesi) — `forex.py` sembol tablosundaki base/quote ayrışımını
         birebir yansıtır.
      3. Lot aşağı yuvarlama (floor(step)) + minimum lot kalan bütçeyi
         aşıyorsa aday reddi (`min_lot_over_budget`).
      4. Eksik fiyat/stop/sembol/pip değeri için AÇIK ret nedeni
         (`missing_fields` listesi + reason_code).
      5. Kanal bazlı günlük kayıp freni — gün sınırı parametrelenebilir
         (UTC veya broker-offset) ve kanal filtresi parametreli.
      6. `simulate(...)` — 23 Ara gibi bir giriş akışını kronolojik besleyip
         risk_timeline.csv satırlarını üretir (her satırda: önceki durum,
         istek, karar, engellenen zarar).

GÖLGE MOD
    Bu modül karar DÖNDÜRÜR, canlıya hiçbir şey uygulamaz. Canlı bağlantı
    (forex.py `open_scan_position` / `_forex_auto_paper_loop`, mt5_bridge)
    birleşik risk denetimini YALNIZ `risk_budget_shadow` bayrağı açıldığında
    ve yalnız merge ajanının yapacağı wiring ile devreye girecektir.
    Şu an hiçbir canlı çağrı yolu bu modülü kullanmaz (bilinçli).

Saf oynaklık
    Modül `app.routers.forex`'i import etmez; çekirdek karar fonksiyonları
    saf kalır (test edilebilirlik + wiring gerilimi azaltmak için).
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "SHADOW_MODE",
    "RISK_HARD_MULT",
    "DEFAULT_MAX_DAY_LOSS_USD",
    "DEFAULT_MAX_SYM_SL",
    "DEFAULT_MAX_SYM_LOSS_USD",
    "day_key",
    "cluster_keys",
    "floor_lots",
    "RiskRequest",
    "ReserveResult",
    "RiskBudgetManager",
    "evaluate_day_loss_breaker",
    "simulate",
]

#: Gölge mod — bu modül kararları yalnız raporlar; canlı akışı değiştirmez.
SHADOW_MODE = True

#: forex.py `RISK_HARD_MULT` ile aynı sabit (tek kaynak orada; burada yalnız
#: min-lot / bütçe karşılaştırmasında referans olarak kullanılır).
RISK_HARD_MULT = 2.0

#: Günlük realize zarar freni varsayılanı (forex.py `evaluate_intraday_circuit_breaker`
#: çağrısındaki sabit değerle aynı: -75.0 USD).
DEFAULT_MAX_DAY_LOSS_USD = -75.0
DEFAULT_MAX_SYM_SL = 2
DEFAULT_MAX_SYM_LOSS_USD = -85.0

_END_OF_CIVIL_TIME = float("inf")


# --------------------------------------------------------------------------- gün sınırı

def day_key(ts: float, mode: str = "utc", broker_utc_offset_hours: float = 0.0) -> int:
    """Gün kimliği. `mode="utc"`: UTC günü (forex.py `cur_day_id = now_ts // 86400`
    ile aynı). `mode="broker"`: broker günü — UTC'ye `broker_utc_offset_hours`
    eklenip gün sarmalanır (ör. New York broker için -5/-4; sunucu +2/+3)."""
    shifted = float(ts) + (float(broker_utc_offset_hours) * 3600.0 if mode == "broker" else 0.0)
    return int(shifted // 86400)


# --------------------------------------------------------------------------- küme haritası

_INDEX_PREFIXES = ("US30", "USTEC", "NAS100", "US100", "SPX", "JP225", "UK100", "US2000", "DE40")
_QUOTE_PIP = ("CAD", "CHF", "GBP", "NZD", "AUD", "EUR")


def cluster_keys(symbol: str, direction: str) -> Tuple[str, ...]:
    """Sembol+yön → ortak para-yönü küme anahtarları (forex.py base/quote ayrışımıyla uyumlu).

    - 6 haneli FX: BUY → base-LONG + quote-SHORT; SELL → base-SHORT + quote-LONG.
      USDJPY BUY = ("USD-LONG", "JPY-SHORT"); EURUSD SELL = ("EUR-SHORT", "USD-LONG")
      → ikisi de USD-LONG kümesine düşer (23 Ara gözlemlenen yoğunlaşma tam bu).
    - XAUUSD: altın USD karşıtı kabul edilir → USD tarafına *gölge* katılır:
      BUY → ("XAU-LONG", "USD-SHORT~"), SELL → ("XAU-SHORT", "USD-LONG~")
      ("~" soneki: bu küme USD tavanına tam katılmaz; raporlama ayrı tutulur).
    - BTCUSD / endeksler → ("BTC-<dir>",) / ("IDX-<dir>",) + gölge USD karşıtlığı.
    """
    sym = str(symbol or "").upper().replace("/", "").split(".")[0].split("+")[0]
    d = str(direction or "").upper()
    if d not in ("BUY", "SELL"):
        return ()
    long_suf, short_suf = "LONG", "SHORT"
    is_buy = d == "BUY"

    if sym.startswith("XAU") or "GOLD" in sym:
        gold = f"XAU-{long_suf if is_buy else short_suf}"
        usd = f"USD-{short_suf if is_buy else long_suf}~"
        return (gold, usd)
    if any(sym.startswith(p) or p in sym for p in ("BTC", "ETH", "SOL", "XRP")):
        return (f"CRYPTO-{long_suf if is_buy else short_suf}",)
    if any(p in sym for p in _INDEX_PREFIXES):
        # Endeks USD karşıtı kabul edilir (get_usd_bias ile aynı mantık).
        idx = f"IDX-{long_suf if is_buy else short_suf}"
        usd = f"USD-{short_suf if is_buy else long_suf}~"
        return (idx, usd)
    if len(sym) == 6 and sym.isalpha():
        base, quote = sym[:3], sym[3:6]
        b = f"{base}-{long_suf if is_buy else short_suf}"
        q = f"{quote}-{short_suf if is_buy else long_suf}"
        keys = [b, q]
        if base == "USD":
            keys.append(f"USD-{long_suf if is_buy else short_suf}")
        elif quote == "USD":
            keys.append(f"USD-{long_suf if is_buy else short_suf}")
        return tuple(keys)
    return (f"{sym}-{d}",)


# --------------------------------------------------------------------------- lot yardımcıları

def floor_lots(lots: float, volume_step: float = 0.01, min_lot: float = 0.01) -> float:
    """Lotu adıma AŞAĞI yuvarla (asla yukarı değil — risk asla planlananın üstüne çıkmaz)."""
    step = max(1e-8, float(volume_step))
    if lots <= 0:
        return 0.0
    return math.floor(float(lots) / step + 1e-9) * step


# --------------------------------------------------------------------------- veri sözleşmeleri

@dataclass
class RiskRequest:
    """Bir giriş (OPEN) adayının risk istegi. Eksik alan → açık ret nedeni."""

    symbol: Optional[str] = None
    direction: Optional[str] = None            # BUY / SELL
    balance: Optional[float] = None            # işlem anındaki hesap bakiyesi (USD)
    channel: str = "?"                          # FRS / RADAR / S3 / EAP-M5 ...
    ts: Optional[float] = None                 # giriş anı (epoch saniye)
    sl_pips: Optional[float] = None            # planlanan stop mesafesi (pip)
    pip_val: Optional[float] = None            # 1 lot × 1 pip USD değeri
    entry_price: Optional[float] = None
    sl_price: Optional[float] = None
    lots_planned: Optional[float] = None       # üst katın hesapladığı lot (None → bütçeden hesaplanır)
    risk_budget_usd: Optional[float] = None    # işlem başına hedef risk (None → balance×risk_pct)
    volume_step: float = 0.01
    min_lot: float = 0.01
    commission_per_lot: float = 0.0
    day_mode: str = "utc"
    broker_utc_offset_hours: float = 0.0


@dataclass
class ReserveResult:
    """Rezerv kararı. `ok=False` iken `reason_code` / `missing_fields` AÇIK ret nedeni taşır."""

    ok: bool
    reason_code: str                            # OK | MISSING_* | CLUSTER_CAP | DAY_CAP |
                                                # MIN_LOT_OVER_BUDGET | DAY_BREAKER | NO_BUDGET
    reason_detail: str = ""
    lots: float = 0.0
    planned_risk_usd: float = 0.0               # floor sonrası onaylanan (veya reddedilen) risk
    cluster_keys: Tuple[str, ...] = ()
    missing_fields: List[str] = field(default_factory=list)
    blocked_loss_usd: float = 0.0               # simulate() doldurur: ret olsaydı engellenen zarar
    missed_gain_usd: float = 0.0                # simulate() doldurur: ret olsaydı kaçan kazanç
    reserve_id: Optional[str] = None
    shadow: bool = SHADOW_MODE

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "reason_code": self.reason_code, "reason_detail": self.reason_detail,
            "lots": self.lots, "planned_risk_usd": self.planned_risk_usd,
            "cluster_keys": list(self.cluster_keys), "missing_fields": list(self.missing_fields),
            "blocked_loss_usd": self.blocked_loss_usd, "missed_gain_usd": self.missed_gain_usd,
            "reserve_id": self.reserve_id, "shadow": self.shadow,
        }


# --------------------------------------------------------------------------- günlük kayıp freni

def evaluate_day_loss_breaker(
    symbol: str,
    sym_day_sl: int,
    sym_day_pnl: float,
    day_realized_pnl: float,
    *,
    is_crypto: bool = False,
    channel: str = "?",
    channels: Optional[Sequence[str]] = None,      # None → tüm kanallar
    max_sym_sl: int = DEFAULT_MAX_SYM_SL,
    max_sym_loss_usd: float = DEFAULT_MAX_SYM_LOSS_USD,
    max_day_loss_usd: float = DEFAULT_MAX_DAY_LOSS_USD,
) -> Tuple[bool, str]:
    """Kanal-bazlı günlük kayıp freni (forex.py `evaluate_intraday_circuit_breaker`
    ile AYNI eşikler; ek olarak kanal filtresi ve aynı eşiklerin parametrik olması).

    Mevcut kodda −75 gün / −85 sembol-gün / 2 SL (kripto 3) sabitidir; gölge
    simülasyonunda "−150" aday eşiği `max_day_loss_usd=-150.0` ile denenir.
    """
    if channels is not None and str(channel) not in set(channels):
        return False, ""
    sym_u = str(symbol or "").upper()
    if max_day_loss_usd < 0 and day_realized_pnl <= max_day_loss_usd:
        return True, (
            f"Günlük Zarar Devre Kesici: ${day_realized_pnl:+.2f} <= ${max_day_loss_usd:+.2f}"
        )
    if not is_crypto:
        if max_sym_sl > 0 and sym_day_sl >= max_sym_sl:
            return True, f"Sembol Gün İçi Devre Kesici: {sym_u} {sym_day_sl} SL (limit {max_sym_sl})"
        if max_sym_loss_usd < 0 and sym_day_pnl <= max_sym_loss_usd:
            return True, f"Sembol Gün İçi Zarar Kalkanı: {sym_u} ${sym_day_pnl:+.2f} (limit ${max_sym_loss_usd:+.2f})"
    else:
        if max_sym_sl > 0 and sym_day_sl >= (max_sym_sl + 1):
            return True, f"Kripto Gün İçi Devre Kesici: {sym_u} {sym_day_sl} SL (limit {max_sym_sl + 1})"
        crypto_loss_cap = max_sym_loss_usd * 1.5
        if max_sym_loss_usd < 0 and sym_day_pnl <= crypto_loss_cap:
            return True, f"Kripto Gün İçi Zarar Kalkanı: {sym_u} ${sym_day_pnl:+.2f} (limit ${crypto_loss_cap:+.2f})"
    return False, ""


# --------------------------------------------------------------------------- rezerv yöneticisi

@dataclass
class _Reserve:
    req: RiskRequest
    lots: float
    risk_usd: float
    clusters: Tuple[str, ...]
    day: int


class RiskBudgetManager:
    """Thread-safe ortak risk bütçesi (gölge).

    Kullanım (canlı wiring'te önerilen desen — bugün yalnız simülasyon):
        mgr = RiskBudgetManager(cluster_caps={"USD-LONG": 0.03})   # bakiyenin %3'ü
        res = mgr.reserve_budget({"balance": 758.24, "day_realized": -40.0}, req)
        if res.ok: ... emri yaz ...; emir dolduğunda mgr.release(res.reserve_id)
        # iptal/kısmi dolum/restart sonrası: mgr.reconcile(open_positions) →
        # rezervler gerçek açık pozisyonlardan yeniden kurulur.

    Koruyucu çıkışlar (CLOSE/REDUCE) rezerv TÜKETMEZ; daima çalışır.
    """

    def __init__(
        self,
        cluster_caps: Optional[Dict[str, float]] = None,   # küme → bakiyenin yüzdesi (0.03 = %3)
        total_cap_pct: Optional[float] = None,             # tüm kümeler toplamı → bakiye yüzdesi
        default_risk_pct: float = 1.0,                     # risk_budget_usd verilmezse işlem-başı hedef risk
        min_lot_over_budget_hard_mult: float = RISK_HARD_MULT,
        breaker: Optional[Dict[str, Any]] = None,          # evaluate_day_loss_breaker kwargs
    ) -> None:
        self._lock = threading.RLock()
        self._reserves: Dict[str, _Reserve] = {}
        self._cluster_caps = dict(cluster_caps or {})
        self._total_cap_pct = total_cap_pct
        self._default_risk_pct = float(default_risk_pct)
        self._hard_mult = float(min_lot_over_budget_hard_mult)
        self._breaker_kwargs = dict(breaker or {})

    # -- yardımcılar ---------------------------------------------------------

    @staticmethod
    def missing_fields(req: RiskRequest) -> List[str]:
        """Açık ret için eksik zorunlu alan listesi."""
        need = []
        if not str(req.symbol or "").strip():
            need.append("symbol")
        if req.direction not in ("BUY", "SELL"):
            need.append("direction")
        if req.balance is None or float(req.balance) <= 0:
            need.append("balance")
        if req.sl_pips is None or float(req.sl_pips) <= 0:
            need.append("sl_pips")
        if req.pip_val is None or float(req.pip_val) <= 0:
            need.append("pip_val")
        if req.entry_price is not None and req.entry_price <= 0:
            need.append("entry_price")
        if req.sl_price is not None and req.sl_price <= 0:
            need.append("sl_price")
        if req.ts is None:
            need.append("ts")
        return need

    def _cluster_usage(self, day: int, clusters: Iterable[str]) -> float:
        tot = 0.0
        for r in self._reserves.values():
            if r.day != day:
                continue
            if any(c in clusters for c in r.clusters):
                tot += r.risk_usd
        return tot

    def _total_usage(self, day: int) -> float:
        return sum(r.risk_usd for r in self._reserves.values() if r.day == day)

    def cluster_usage(self, day: int, cluster: str) -> float:
        with self._lock:
            return self._cluster_usage(day, (cluster,))

    def total_usage(self, day: int) -> float:
        with self._lock:
            return self._total_usage(day)

    # -- ana karar -----------------------------------------------------------

    def reserve_budget(self, balances: Dict[str, float], req: RiskRequest) -> ReserveResult:
        """Atomik bütçe rezervi. `balances`: {"balance": bakiye, "day_realized": gün realize (ops.)}.

        İki eşzamanlı istek toplamı limiti aşamaz (kilit içinde karar + rezerv).
        Bilgi eksikse AÇIK ret; koruyucu çıkışlara (CLOSE/REDUCE) bu yol hizmet vermez.
        """
        miss = self.missing_fields(req)
        if miss:
            return ReserveResult(ok=False, reason_code="MISSING_" + miss[0].upper(),
                                 reason_detail="eksik zorunlu alan(lar): " + ", ".join(miss),
                                 missing_fields=miss, cluster_keys=cluster_keys(req.symbol or "", req.direction or ""))
        clusters = cluster_keys(req.symbol, req.direction)
        with self._lock:
            day = day_key(req.ts, req.day_mode, req.broker_utc_offset_hours)
            # bakiye: çağrının verdiği anlık durum (balances) kaynak; yoksa istek alanı
            balance = float(balances.get("balance") if balances.get("balance") is not None else req.balance or 0.0)
            budget = float(req.risk_budget_usd) if req.risk_budget_usd is not None \
                else balance * self._default_risk_pct / 100.0
            lots = float(req.lots_planned) if req.lots_planned is not None else \
                budget / max(1e-9, (float(req.sl_pips) * float(req.pip_val) + float(req.commission_per_lot)))
            lots = floor_lots(lots, req.volume_step, req.min_lot)
            min_lot_risk = req.min_lot * float(req.sl_pips) * float(req.pip_val) + req.min_lot * float(req.commission_per_lot)

            # 1) Bilgi eksik / lot üretilemedi
            if lots < req.min_lot:
                if min_lot_risk > budget * self._hard_mult:
                    return ReserveResult(
                        ok=False, reason_code="MIN_LOT_OVER_BUDGET",
                        reason_detail=(f"taban {req.min_lot} lot bile risk bütçesini "
                                       f"${min_lot_risk:.2f} ile aşıyor (bütçe ${budget:.2f})"),
                        lots=req.min_lot, planned_risk_usd=min_lot_risk, cluster_keys=clusters,
                    )
                lots = req.min_lot

            planned_risk = lots * float(req.sl_pips) * float(req.pip_val) + lots * float(req.commission_per_lot)

            # 1b) Planlanan lotun riski bütçenin sert tavanını (RISK_HARD_MULT) aşıyorsa açık ret
            if planned_risk > budget * self._hard_mult + 1e-9:
                code = "MIN_LOT_OVER_BUDGET" if lots <= req.min_lot + 1e-9 else "RISK_OVER_HARD_LIMIT"
                return ReserveResult(
                    ok=False, reason_code=code,
                    reason_detail=(f"planlanan risk ${planned_risk:.2f} > bütçe sert tavanı "
                                   f"${budget * self._hard_mult:.2f} (bütçe ${budget:.2f})"),
                    lots=lots, planned_risk_usd=planned_risk, cluster_keys=clusters,
                )

            # 2) Toplam bütçe tavanı (atomik: usage + istek ≤ cap)
            total_cap = self._total_cap_pct * balance if self._total_cap_pct is not None else None
            if total_cap is not None and self._total_usage(day) + planned_risk > total_cap:
                return ReserveResult(
                    ok=False, reason_code="DAY_CAP",
                    reason_detail=(f"toplam açık risk ${self._total_usage(day):.2f} + istek "
                                   f"${planned_risk:.2f} > tavan ${total_cap:.2f}"),
                    lots=lots, planned_risk_usd=planned_risk, cluster_keys=clusters,
                )

            # 3) Küme tavanları
            hard = self._cluster_caps.get("_hard_mult", self._hard_mult)
            for ck in clusters:
                is_shadow_usd = ck.endswith("~")
                cap_pct = self._cluster_caps.get(ck.rstrip("~"), self._cluster_caps.get("USD", None)) \
                    if is_shadow_usd else self._cluster_caps.get(ck)
                if cap_pct is None:
                    continue
                cap_usd = float(cap_pct) * balance
                used = self._cluster_usage(day, (ck.rstrip("~") if is_shadow_usd else ck,))
                if used + planned_risk > cap_usd * (hard if is_shadow_usd else 1.0):
                    return ReserveResult(
                        ok=False, reason_code="CLUSTER_CAP",
                        reason_detail=(f"küme {ck}: açık ${used:.2f} + istek ${planned_risk:.2f} > "
                                       f"tavan ${cap_usd:.2f} (bakiye %{cap_pct * 100:.1f})"),
                        lots=lots, planned_risk_usd=planned_risk, cluster_keys=clusters,
                    )

            # 4) Günlük kayıp freni (kanal filtresi kwargs'tan)
            sym_day_sl = int(balances.get("sym_day_sl", 0) or 0)
            sym_day_pnl = float(balances.get("sym_day_pnl", 0.0) or 0.0)
            day_realized = float(balances.get("day_realized", 0.0) or 0.0)
            blocked, msg = evaluate_day_loss_breaker(
                req.symbol, sym_day_sl, sym_day_pnl, day_realized,
                is_crypto=any(ck.startswith("CRYPTO") for ck in clusters),
                channel=req.channel, **self._breaker_kwargs,
            )
            if blocked:
                return ReserveResult(
                    ok=False, reason_code="DAY_BREAKER", reason_detail=msg,
                    lots=lots, planned_risk_usd=planned_risk, cluster_keys=clusters,
                )

            rid = uuid.uuid4().hex[:12]
            self._reserves[rid] = _Reserve(req=req, lots=lots, risk_usd=planned_risk, clusters=clusters, day=day)
            return ReserveResult(ok=True, reason_code="OK", lots=lots, planned_risk_usd=planned_risk,
                                 cluster_keys=clusters, reserve_id=rid)

    def release(self, reserve_id: str) -> bool:
        """Rezervi bırak (emir reddedildi / iptal edildi / kapandı)."""
        with self._lock:
            return self._reserves.pop(str(reserve_id), None) is not None

    def reconcile(self, open_positions: Sequence[Dict[str, Any]], now_ts: Optional[float] = None,
                  day_mode: str = "utc", broker_utc_offset_hours: float = 0.0) -> int:
        """Yeniden başlama / kısmi dolum sonrası uzlaştırma: rezerv defterini SIFIRLA,
        gerçek açık pozisyonlardan yeniden kur. Dönen: kurulan rezerv sayısı."""
        with self._lock:
            self._reserves.clear()
            n = 0
            for p in open_positions or []:
                try:
                    req = RiskRequest(
                        symbol=str(p.get("symbol") or ""),
                        direction=str(p.get("direction") or "").upper(),
                        balance=float(p.get("balance") or 0.0),
                        channel=str(p.get("channel") or "?"),
                        ts=float(p.get("ts") or now_ts or time.time()),
                        sl_pips=float(p.get("sl_pips") or 0.0),
                        pip_val=float(p.get("pip_val") or 0.0),
                        lots_planned=float(p.get("lots") or 0.0),
                        day_mode=day_mode, broker_utc_offset_hours=broker_utc_offset_hours,
                    )
                except (TypeError, ValueError):
                    continue
                miss = self.missing_fields(req)
                if miss:
                    continue
                clusters = cluster_keys(req.symbol, req.direction)
                risk = req.lots_planned * req.sl_pips * req.pip_val
                rid = uuid.uuid4().hex[:12]
                self._reserves[rid] = _Reserve(req=req, lots=req.lots_planned, risk_usd=risk,
                                               clusters=clusters,
                                               day=day_key(req.ts, day_mode, broker_utc_offset_hours))
                n += 1
            return n


# --------------------------------------------------------------------------- simülasyon arayüzü

def simulate(
    events: Sequence[Dict[str, Any]],
    *,
    cluster_caps: Optional[Dict[str, float]] = None,
    total_cap_pct: Optional[float] = None,
    breaker: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Kronolojik olay akışını (ENTRY/CLOSE) gölge bütçe yöneticisinden geçirir.

    Her `event`:
      ENTRY: {kind:"ENTRY", ts, symbol, direction, channel, balance, day_realized,
              sym_day_sl, sym_day_pnl, sl_pips, pip_val, entry_price, sl_price,
              commission_per_lot, volume_step, min_lot, lots_planned?}
      CLOSE: {kind:"CLOSE", ts, symbol, pnl_usd}   (rezerv serbest bırakılır;
              ENTRY kararsız kalan rezervlerin blocked_loss/missed_gain'i burada
              gerçekleşen sonuçla eşleşmez — birinci derece yaklaşım: ret edilen
              adayın GERÇEKLEŞEN sonucu olay akışından ayrı beslenir, bkz.
              `outcome_usd` alanı.)
      ENTRY üzerinde `outcome_usd` verildiyse (gerçekleşen net sonuç), ret
      kararına göre blocked_loss (negatif sonuç) veya missed_gain (pozitif sonuç)
      satıra yazılır.

    Dönüş: her ENTRY için karar satırları (risk_timeline.csv'ye yazılacak).
    """
    mgr = RiskBudgetManager(cluster_caps=cluster_caps, total_cap_pct=total_cap_pct, breaker=breaker)
    rows: List[Dict[str, Any]] = []
    for ev in events:
        kind = str(ev.get("kind") or "").upper()
        if kind == "CLOSE":
            rid = ev.get("reserve_id")
            if rid:
                mgr.release(rid)
            rows.append({
                "kind": "CLOSE", "ts": ev.get("ts"), "symbol": ev.get("symbol"),
                "pnl_usd": ev.get("pnl_usd"), "decision": "RELEASE",
                "blocked_loss_usd": 0.0, "missed_gain_usd": 0.0,
            })
            continue
        if kind != "ENTRY":
            continue
        req = RiskRequest(
            symbol=ev.get("symbol"), direction=ev.get("direction"), balance=ev.get("balance"),
            channel=str(ev.get("channel") or "?"), ts=ev.get("ts"),
            sl_pips=ev.get("sl_pips"), pip_val=ev.get("pip_val"),
            entry_price=ev.get("entry_price"), sl_price=ev.get("sl_price"),
            lots_planned=ev.get("lots_planned"),
            commission_per_lot=float(ev.get("commission_per_lot") or 0.0),
            volume_step=float(ev.get("volume_step") or 0.01),
            min_lot=float(ev.get("min_lot") or 0.01),
            day_mode=str(ev.get("day_mode") or "utc"),
            broker_utc_offset_hours=float(ev.get("broker_utc_offset_hours") or 0.0),
        )
        balances = {
            "day_realized": ev.get("day_realized", 0.0),
            "sym_day_sl": ev.get("sym_day_sl", 0),
            "sym_day_pnl": ev.get("sym_day_pnl", 0.0),
        }
        res = mgr.reserve_budget(balances, req)
        outcome = float(ev.get("outcome_usd") or 0.0)
        if not res.ok and outcome < 0:
            res.blocked_loss_usd = -outcome
        if not res.ok and outcome > 0:
            res.missed_gain_usd = outcome
        rows.append({
            "kind": "ENTRY", "ts": ev.get("ts"), "symbol": ev.get("symbol"),
            "direction": ev.get("direction"), "channel": req.channel,
            "balance": ev.get("balance"), "day_realized": balances["day_realized"],
            "cluster_keys": list(res.cluster_keys), "decision": res.reason_code,
            "reason_detail": res.reason_detail, "lots": res.lots,
            "planned_risk_usd": res.planned_risk_usd,
            "blocked_loss_usd": round(res.blocked_loss_usd, 2),
            "missed_gain_usd": round(res.missed_gain_usd, 2),
            "outcome_usd": ev.get("outcome_usd"),
        })
    return rows
