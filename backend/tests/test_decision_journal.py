"""P0 Görev C — decision_journal testleri (COZUMLER C.3 kalıcılık).

Kapsam:
  * append/okuma roundtrip (alanlar bozulmadan döner)
  * tekrar tespiti (is_repeat + record'un otomatik tekrar_bayragi seti)
  * eşzamanlı yazma (2 thread, kayıp yok, satır başına tek JSON)
  * bozuk JSON satırı okumada atlanır
  * rotasyon parametresi
  * mask_id yardımcı fonksiyonu
"""
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

# Kabul komutu repo kökünden çalışır (`backend\venv\Scripts\python.exe -m pytest
# backend/tests/test_decision_journal.py -q`); `app` paketi backend/ altında.
# Normal akış (cwd=backend) bu ek adımı değiştirmez.
_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.decision_journal import (  # noqa: E402
    DecisionJournal,
    DecisionRecord,
    mask_id,
    signal_fingerprint,
)


@pytest.fixture
def journal(tmp_path):
    j = DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    yield j


def _entry(**over) -> DecisionRecord:
    base = dict(
        utc_ts=time.time(),
        sinyal_id=signal_fingerprint("FRS 3", "USDCHF", "BUY", 0.86616),
        cmd_id=str(uuid.uuid4()),
        strateji="FRS 3",
        surum="p0c-shadow",
        sembol="USDCHF",
        yon="BUY",
        fiyat=0.86616,
        mevcut_kar=2.99,
        sl=12.1,
        lot=0.07,
        risk_bakiyesi=758.24,
        ret_nedeni=None,
        dolum="filled",
        cikis=None,
        tekrar_bayragi="new",
        ekstra={},
    )
    base.update(over)
    return DecisionRecord(**base)


# ------------------------------------------------------------------ roundtrip
def test_append_and_read_roundtrip(journal):
    e1 = _entry(mevcut_kar=2.99, ret_nedeni=None)
    e2 = _entry(strateji="FRS 2", sembol="USDCHF", mevcut_kar=None,
                ret_nedeni="mevcut pozisyon henüz yeterli kârda değil ($-7.74 < +$2.00)",
                dolum="rejected")
    journal.record(e1)
    journal.record(e2)

    rows = journal.read_all()
    assert len(rows) == 2
    r1, r2 = rows
    assert r1.sinyal_id == e1.sinyal_id
    assert r1.sembol == "USDCHF" and r1.yon == "BUY"
    assert r1.mevcut_kar == pytest.approx(2.99)
    assert r1.fiyat == pytest.approx(0.86616)
    assert r1.dolum == "filled"
    assert r1.tekrar_bayragi == "new"
    assert r2.ret_nedeni and "yeterli kârda değil" in r2.ret_nedeni
    assert r2.mevcut_kar is None  # None alanlar bozulmadan korunur
    # Dosya gerçekten JSONL: her satır bağımsız JSON
    with open(journal.path, encoding="utf-8") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0])["strateji"] == "FRS 3"


def test_record_persists_after_reopen(tmp_path):
    path = tmp_path / "journal.jsonl"
    j1 = DecisionJournal(path=path, rotation_bytes=0)
    e = _entry(cmd_id="11111111-1111-1111-1111-111111111111")
    j1.record(e)
    j2 = DecisionJournal(path=path, rotation_bytes=0)
    rows = j2.read_all()
    assert len(rows) == 1
    assert rows[0].cmd_id == e.cmd_id
    assert rows[0].strateji == "FRS 3"


# ------------------------------------------------------------ tekrar tespiti
def test_is_repeat_within_window(journal):
    now = time.time()
    fp = signal_fingerprint("FRS 4", "USDJPY", "BUY", 161.741, pip_size=0.01)
    journal.record(_entry(sinyal_id=fp, utc_ts=now - 600.0, sembol="USDJPY"))
    assert journal.is_repeat(fp, now_ts=now) is True


def test_is_new_after_window_expiry(journal):
    now = time.time()
    fp = signal_fingerprint("FRS 4", "USDJPY", "BUY", 161.741, pip_size=0.01)
    journal.record(_entry(sinyal_id=fp, utc_ts=now - 1800.0))
    assert journal.is_repeat(fp, now_ts=now) is False


def test_is_repeat_window_param_overrides(journal):
    now = time.time()
    fp = signal_fingerprint("FRS 4", "USDJPY", "BUY", 161.741, pip_size=0.01)
    journal.record(_entry(sinyal_id=fp, utc_ts=now - 600.0))
    # varsayılan pencere (900) içinde → repeat; pencere 60 sn'ye inince → yeni
    assert journal.is_repeat(fp, now_ts=now) is True
    assert journal.is_repeat(fp, now_ts=now, window_sec=60.0) is False


def test_record_flags_repeat_automatically(journal):
    fp = signal_fingerprint("FRS 4", "USDJPY", "BUY", 161.725, pip_size=0.01)
    now = time.time()
    journal.record(_entry(sinyal_id=fp, utc_ts=now))
    journal.record(_entry(sinyal_id=fp, utc_ts=now + 10.0, cmd_id="ikinci-emir"))
    rows = journal.read_all()
    assert rows[0].tekrar_bayragi == "new"
    assert rows[1].tekrar_bayragi == "repeat"
    # Boş sinyal_id asla repeat sayılmaz
    journal.record(_entry(sinyal_id="", utc_ts=now + 20.0))
    assert journal.read_all()[-1].tekrar_bayragi == "new"


def test_fingerprint_bucket_groups_near_prices():
    a = signal_fingerprint("FRS 3", "USDCHF", "BUY", 0.86616, pip_size=0.0001)
    b = signal_fingerprint("FRS 3", "USDCHF", "BUY", 0.86620, pip_size=0.0001)
    c = signal_fingerprint("FRS 3", "USDCHF", "BUY", 0.87000, pip_size=0.0001)
    assert a == b          # aynı 2-pip kovası → aynı tetik
    assert a != c          # uzak fiyat → farklı tetik
    assert signal_fingerprint("FRS 2", "USDCHF", "BUY", 0.86616) != a  # strateji ayırt eder
    assert signal_fingerprint("FRS 3", "USDCHF", "SELL", 0.86616) != a  # yön ayırt eder


# --------------------------------------------------------- eşzamanlı yazma
def test_concurrent_writers_no_loss(journal):
    n_threads, per_thread = 2, 50
    errors: list = []

    def worker(tag: str) -> None:
        try:
            for i in range(per_thread):
                journal.record(_entry(
                    sinyal_id=f"fp-{tag}-{i}",
                    cmd_id=f"{tag}-{i}",
                    strateji=tag,
                    sembol="USDJPY",
                ))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
    assert not errors

    rows = journal.read_all()
    assert len(rows) == n_threads * per_thread  # hiçbir satır kaybolmadı
    ids = {r.cmd_id for r in rows}
    assert len(ids) == n_threads * per_thread    # çift yazım yok


# ------------------------------------------------------------- bozuk satır
def test_corrupt_line_skipped(journal):
    journal.record(_entry())
    journal.record(_entry(cmd_id="good-2"))
    with open(journal.path, "a", encoding="utf-8") as f:
        f.write('{"utc_ts": "BOZUK", "yanlis):\n')     # geçersiz JSON
        f.write('\n')                                  # boş satır
        f.write(json.dumps({"utc_ts": "not-a-number", "sinyal_id": "x"}) + "\n")  # float hatası
    journal.record(_entry(cmd_id="good-3"))

    rows = journal.read_all()
    assert [r.cmd_id for r in rows] == [rows[0].cmd_id, "good-2", "good-3"]


# ----------------------------------------------------------------- rotasyon
def test_rotation_moves_file(tmp_path):
    path = tmp_path / "rot.jsonl"
    j = DecisionJournal(path=path, rotation_bytes=200)
    j.record(_entry())  # ~300 bayt → ilk yazım sonrası dosya eşik üstünde kalır
    # Bir sonraki record rotasyon tetiklemeli
    j.record(_entry(cmd_id="second"))
    rotated = path.with_suffix(".jsonl.1")
    assert rotated.exists()
    assert json.loads(rotated.read_text(encoding="utf-8").splitlines()[0])["strateji"] == "FRS 3"
    rows = j.read_all()
    assert len(rows) == 1 and rows[0].cmd_id == "second"


# ------------------------------------------------------------------ mask_id
def test_mask_id_masks_and_is_stable():
    m1 = mask_id("53077151")
    assert "53077151" not in m1
    assert m1.startswith("5307") and "…" in m1
    assert mask_id("53077151") == m1            # aynı kimlik → aynı maske
    assert mask_id("53077152") != m1            # farklı kimlik → farklı maske
    assert mask_id(None) == "" and mask_id("") == "" and mask_id("  ") == ""
    assert mask_id("abc") == "abc" or len(mask_id("abc")) >= 1  # kısa kimlik kaybolmaz
