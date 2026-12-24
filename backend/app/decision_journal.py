"""P0 Görev C — yerel karar günlüğü (COZUMLER C.3 kalıcılık gereksinimi).

GÖLGE MODÜL: Hiçbir router/tehdit yoluna bağlanmadı (wiring merge ajanında).
Bu dosya `backend/app/routers/forex.py`, `backend/app/opportunity_trades.py`
veya `scripts/mt5_bridge.py` tarafından import EDİLMEZ; yalnızca test edilir.

Amaç: her piramitleme/giriş kararını (izin VE ret) append-only JSONL olarak
kayıt altına almak, ki 13:27 tipi kesitlerden geriye dönük "karar anında mevcut
pozisyon kârdaydı mı?" sorusu proxy'siz cevaplanabilsin.

Alan sözleşmesi (DecisionRecord):
  utc_ts        : karar anı (unix, UTC)
   sinyal_id     : tetik parmak izi (fingerprint) — bar_ts modunda strateji_tag + sembol + yön + sinyal barı; eski modda strateji_tag + sembol + yön + fiyat kovası
  cmd_id        : motor emir kimliği (varsa)
  strateji      : strategy_tag (örn "FRS -3", "RADAR 99", "EAP-M5 81")
  surum         : motor/kural sürümü (serbest metin)
  sembol        : normalize sembol (USDJPY)
  yon           : BUY / SELL
  fiyat         : karar anı talep/giriş fiyatı
  mevcut_kar    : same_pnl — aynı sembol+yönde açık pozisyonların TOPLAM pnl'i ($)
  sl            : yeni emrin stop mesafesi (pip) veya mutlak SL fiyatı
  lot           : hacim
  risk_bakiyesi : karar anındaki risk bütçesi / bakiye ($)
  ret_nedeni    : ret gerekçesi (izinliyse boş/None)
  dolum         : "filled" / "rejected" / "pending" / None (karar anında bilinmiyorsa)
  cikis         : pozisyonun kapanış bilgisi (sonradan zenginleştirilebilir)
  tekrar_bayragi: "repeat" | "new" — aynı tetik tekrarı mı, yeni sinyal mi

Dosya: JSONL, append-only, satır başına bir JSON nesnesi. Thread-safe (kilit).
Bozuk satırlar okumada atlanır (tolerans); rotasyon parametreli.

Hesap/işlem kimlikleri `mask_id` ile maskelenir (rapor/günlük paylaşımında
login/ticket gibi kimlikler tam değer olarak yazılmaz).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_JOURNAL_PATH = os.path.join("outputs", "decision_journal.jsonl")
DEFAULT_ROTATION_BYTES = 5 * 1024 * 1024  # 5 MB
_DEFAULT_LOCK = threading.Lock()

# Tekrar tespiti: aynı sinyal parmak izi bu pencere içinde tekrarlandıysa "repeat".
DEFAULT_REPEAT_WINDOW_SEC = 900.0

# Fiyat kovası: parmak izinde fiyatı bu pip-kovasına yuvarla, ki mikro kaymalar
# aynı tetiği farklı sinyal sanmasın.
FINGERPRINT_PRICE_BUCKET_PIPS = 2.0


@dataclass
class DecisionRecord:
    """Bir giriş/piramitleme kararının kaydı (yalnız veri)."""

    utc_ts: float
    sinyal_id: str
    cmd_id: Optional[str] = None
    strateji: Optional[str] = None
    surum: Optional[str] = None
    sembol: str = ""
    yon: str = ""
    fiyat: Optional[float] = None
    mevcut_kar: Optional[float] = None  # same_pnl ($)
    sl: Optional[float] = None
    lot: Optional[float] = None
    risk_bakiyesi: Optional[float] = None
    ret_nedeni: Optional[str] = None
    dolum: Optional[str] = None
    cikis: Optional[Dict[str, Any]] = None
    tekrar_bayragi: str = "new"
    ekstra: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, default=str)

    @classmethod
    def from_json(cls, line: str) -> "DecisionRecord":
        d = json.loads(line)
        return cls(
            utc_ts=float(d.get("utc_ts", 0.0)),
            sinyal_id=str(d.get("sinyal_id", "")),
            cmd_id=d.get("cmd_id"),
            strateji=d.get("strateji"),
            surum=d.get("surum"),
            sembol=str(d.get("sembol", "")),
            yon=str(d.get("yon", "")),
            fiyat=None if d.get("fiyat") is None else float(d["fiyat"]),
            mevcut_kar=None if d.get("mevcut_kar") is None else float(d["mevcut_kar"]),
            sl=None if d.get("sl") is None else float(d["sl"]),
            lot=None if d.get("lot") is None else float(d["lot"]),
            risk_bakiyesi=None if d.get("risk_bakiyesi") is None else float(d["risk_bakiyesi"]),
            ret_nedeni=d.get("ret_nedeni"),
            dolum=d.get("dolum"),
            cikis=d.get("cikis"),
            tekrar_bayragi=str(d.get("tekrar_bayragi", "new")),
            ekstra=dict(d.get("ekstra") or {}),
        )


def _git_sha_candidates() -> List[Tuple[str, str]]:
    """Sürüm kanıtı adaylarını (sha, kaynak) öncelik sırasıyla üretir.

    1. SOURCE_COMMIT / GIT_COMMIT_SHA — Coolify runtime enjeksiyonu (her
       dağıtımda OTOMATİK güncel; "unknown" değeri kanıt sayılmaz).
    2. BACKEND_GIT_SHA — manuel env (yedek; otomatik kaynak yoksa devreye girer).
    3. Pişirilmiş .git_sha dosyası (build anında ARG ile yazılmışsa).
    4. `git rev-parse HEAD` (yerel çalışma ağacı).
    """
    cands: List[Tuple[str, str]] = []
    for key in ("SOURCE_COMMIT", "GIT_COMMIT_SHA"):
        v = str(os.environ.get(key, "") or "").strip()
        if v and v.lower() != "unknown":
            cands.append((v[:16], "env_auto:" + key))
    v = str(os.environ.get("BACKEND_GIT_SHA", "") or "").strip()
    if v and v.lower() != "unknown":
        cands.append((v[:16], "env:BACKEND_GIT_SHA"))
    try:
        from pathlib import Path

        for p in (Path("/app/.git_sha"), Path(os.getcwd()) / ".git_sha"):
            try:
                if p.exists():
                    baked = p.read_text(encoding="utf-8").strip()
                    if baked and baked.lower() != "unknown":
                        cands.append((baked[:16], "baked:" + str(p)))
                        break
            except OSError:
                continue
    except Exception:  # noqa: BLE001 — dosya okuması kanıtı engellemez
        pass
    try:
        import subprocess

        out = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0:
            s = (out.stdout or "").strip()
            if s:
                cands.append((s[:16], "git"))
    except Exception:  # noqa: BLE001 — kanıt yoksa sessizce None
        pass
    return cands


def backend_git_sha_with_source() -> Tuple[Optional[str], str]:
    """(sha, kaynak) döner; kaynak: env_auto:SOURCE_COMMIT | env:BACKEND_GIT_SHA
    | baked:<dosya> | git | none. Hiçbir durumda hata fırlatmaz."""
    try:
        for sha, src in _git_sha_candidates():
            return sha, src
    except Exception:  # noqa: BLE001 — kanıt hatası akışı etkilemez
        pass
    return None, "none"


def backend_git_sha() -> Optional[str]:
    """Çalışan backend sürüm kanıtı (salt-okunur, ASLA hata fırlatmaz).

    Öncelik: 1) `SOURCE_COMMIT` / `GIT_COMMIT_SHA` (Coolify runtime enjeksiyonu
    — her dağıtımda OTOMATİK güncel, elle bakım gerektirmez), 2) `BACKEND_GIT_SHA`
    env (manuel yedek), 3) pişirilmiş `.git_sha` dosyası, 4) yerel `git rev-parse
    HEAD`. health-200 yanıtı ve commit saati tek başına dağıtım kanıtı değildir;
    bu işlev yalnız KİMLİKLİ SHA döndürür. Karar/journal akışını hiç etkilemez.
    """
    return backend_git_sha_with_source()[0]


def mask_id(value: Any, keep: int = 4) -> str:
    """Hesap/işlem kimliğini maskeler: ilk `keep` karakter + son 4 hex of SHA256.

    Boş/None → boş string. Amaç: günlük paylaşıldığında gerçek hesap login'i
    veya broker ticket'ı tam değer olarak görünmesin; yine de aynı kimliğin
    iki kayıtta aynı maskeye düşmesi korelasyona imkân verir.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[-4:].upper()
    head = raw[: max(1, keep)]
    if len(raw) <= keep:
        head = raw
    return f"{head}…{digest}"


def signal_fingerprint(
    strategy_tag: str,
    symbol: str,
    direction: str,
    price: Optional[float] = None,
    price_bucket_pips: float = FINGERPRINT_PRICE_BUCKET_PIPS,
    pip_size: float = 0.0001,
    bar_ts: Optional[int] = None,
    score: Optional[float] = None,  # t20 P1 Görev 1: artık KULLANILMAZ (uyum için tutuldu)
) -> str:
    """Tetik parmak izi (t20 P1 Görev 1: bar_ts modu SKORSUZ iki mod):

    1) `bar_ts` verildiğinde (fiyat-ve-skor-bağımsız sinyal kimliği):
       hash(strateji|sembol|yön|sinyal_bar_ts). Fiyat VE skor bileşeni YOK:
       (a) aynı sinyal fiyat değişince yeniden kabul edilmiyor (eski fiyat kovası
       fiyat hareketinde kova değiştirip tekrarı görünmez kılıyordu), (b) kova
       genişliğine bağlı yanlış bloklar da kalkıyor — tekrar tanımı: aynı
       (sembol, yön, strateji, kapanmış sinyal barı) pencere içinde → tekrar;
       bar_ts farklıysa (mum değişti) yeni sinyal → izin. `sinyal_bar_ts`
       opportunity_trades planındaki kapanmış karar barının zamanıdır
       (`_signal_bar_ts`: kapanmış son 5m mum; 5m yoksa 15m/30m/1h yedeği).
       2026-12-24 hata: önceki sürümde SKOR BANTı bileşeni vardı (2 puanlık
       bant) → aynı 5m bar içinde skor 3.9→4.0 geçişi bant değiştirdiği için
       BİRBİRİNDEN FARKLI iki parmak izi üretiyordu → tekrar guard görmüyor,
       mükerrer emir üretiyordu. Skor yükselmesi AYNI sinyalin güçlenmesidir,
       yeni sinyal değildir → skor bileşeni kaldırıldı; gerçek yeni sinyal =
       yeni bar_ts (mum değişimi). Piramitleme etkisi: aynı bar içinde tekrar
       tetik → repeat guard RET (piramitleme aynı bar üzerinden tetiklenmez);
       yeni bar → yeni sinyal → mevcut pozisyon kârdaysa piramitleme serbest
       (pyramid_entry_gate kuralı korunur).
    2) `bar_ts` verilmediğinde (GERİYE UYUM — eski çağıranlar):
       strateji + sembol + yön + fiyat kovası (2 pip genişlik). Aynı kovada
       tekrar ateş aynı parmak izi üretir → `is_repeat` "repeat" sayar.
    """
    valid_bar_ts: Optional[int] = None
    if bar_ts is not None and not isinstance(bar_ts, bool):
        try:
            _bts = int(bar_ts)
            if _bts > 0:
                valid_bar_ts = _bts
        except (TypeError, ValueError):
            valid_bar_ts = None
    if valid_bar_ts is not None:
        raw = "|".join([
            str(strategy_tag or "").strip().upper(),
            str(symbol or "").strip().upper(),
            str(direction or "").strip().upper(),
            str(valid_bar_ts),
        ])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    bucket = ""
    if price is not None and price > 0 and price_bucket_pips > 0 and pip_size > 0:
        bucket_w = price_bucket_pips * pip_size
        bucket = str(int(round(price / bucket_w)))
    raw = "|".join([
        str(strategy_tag or "").strip().upper(),
        str(symbol or "").strip().upper(),
        str(direction or "").strip().upper(),
        bucket,
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class DecisionJournal:
    """JSONL append-only karar günlüğü (thread-safe, bozuk satır toleranslı)."""

    def __init__(
        self,
        path: str | os.PathLike = DEFAULT_JOURNAL_PATH,
        rotation_bytes: int = DEFAULT_ROTATION_BYTES,
        repeat_window_sec: float = DEFAULT_REPEAT_WINDOW_SEC,
    ):
        self.path = Path(path)
        self.rotation_bytes = max(0, int(rotation_bytes))
        self.repeat_window_sec = max(0.0, float(repeat_window_sec))
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ yaz
    def record(self, entry: DecisionRecord) -> None:
        """Kaydı append-only ekler; tekrar bayrağını güncel geçmişe göre set eder."""
        with _DEFAULT_LOCK:  # süreç-genel yazma sırası (çoklu journal örneği dahi)
            with self._lock:
                if entry.tekrar_bayragi == "new" and self.repeat_window_sec > 0:
                    if self._is_repeat_unlocked(entry.sinyal_id, entry.utc_ts):
                        entry.tekrar_bayragi = "repeat"
                if self._should_rotate_unlocked():
                    self._rotate_unlocked()
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(entry.to_json() + "\n")

    # ------------------------------------------------------------------ oku
    def read_all(self, limit: Optional[int] = None) -> List[DecisionRecord]:
        """Tüm kayıtları (bozuk JSON satırlarını atlayarak) döner."""
        records: List[DecisionRecord] = []
        if not self.path.exists():
            return records
        with self._lock:
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        records.append(DecisionRecord.from_json(line))
                    except (ValueError, TypeError, KeyError):
                        continue  # bozuk satır toleransı: sessizce atla
        if limit is not None and limit >= 0:
            records = records[-int(limit):]
        return records

    # ------------------------------------------------------- tekrar tespiti
    def _is_repeat_unlocked(self, sinyal_id: str, now_ts: float) -> bool:
        """(kilit alındı varsayımı) Pencere içinde aynı sinyal_id varsa True.

        Kayıt yoksa / sinyal_id boşsa yeni sinyal sayılır (yanlış 'repeat'
        etiketi en kötü davranış; eksik kanıt 'yeni'yi engellemez).
        """
        if not sinyal_id:
            return False
        cutoff = now_ts - self.repeat_window_sec
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    try:
                        if str(d.get("sinyal_id", "")) != sinyal_id:
                            continue
                        if float(d.get("utc_ts", 0.0)) >= cutoff:
                            return True
                    except (TypeError, ValueError):
                        continue
        except FileNotFoundError:
            return False
        return False

    def is_repeat(self, sinyal_id: str, now_ts: Optional[float] = None,
                  window_sec: Optional[float] = None) -> bool:
        """sinyal_id pencere içinde daha önce görüldü mü? (tekrar ≠ yeni sinyal)"""
        ts = float(now_ts if now_ts is not None else time.time())
        if window_sec is not None:
            saved, self.repeat_window_sec = self.repeat_window_sec, float(window_sec)
            try:
                with self._lock:
                    return self._is_repeat_unlocked(sinyal_id, ts)
            finally:
                self.repeat_window_sec = saved
        with self._lock:
            return self._is_repeat_unlocked(sinyal_id, ts)

    # ------------------------------------------------------------- rotasyon
    def _should_rotate_unlocked(self) -> bool:
        if self.rotation_bytes <= 0:
            return False
        try:
            return self.path.stat().st_size >= self.rotation_bytes
        except FileNotFoundError:
            return False

    def _rotate_unlocked(self) -> None:
        """Aktif dosyayı .1'e kaydırır (basit N=1 rotasyon; eski .1 ezilir)."""
        rotated = self.path.with_suffix(self.path.suffix + ".1")
        if rotated.exists():
            rotated.unlink()
        try:
            self.path.replace(rotated)
        except FileNotFoundError:
            pass
