"""Görev 2/3/5 kod düzeltmeleri (2026-12-24) — FRS tekrar koruması (ENFORCE),
piramitleme eşigi `<= 0`, işlem bazlı min-lot risk floor guard.

Görev 2 (frs_repeat_guard_minutes): pencere içinde aynı (strateji+sembol+yön+fiyat-kovası)
tetik parmak izi tekrar teklif edilirse plan ÜRETİLMEZ (`repeat_guard`); yeni bağımsız
sinyaller serbest; pencere gün değişiminde sıfırlanmaz; kalıcı kayıt yalnız
decision_journal_enabled açıkken JSONL'e yazılır.
NOT: guard, pytest ortamında otomatik ASKIDA (testler arası bellek-içi durum sızıntısı
önlenir — forex.py PYTEST_CURRENT_TEST deseni); testler `fx._FRS_REPEAT_GUARD_FORCE=True`
ile askıyı geçip tam davranışı sınar.

Görev 3 (pyramid <= 0): başabaş toplam da ekleme için yeterli değil (detaylı kapsam
test_pyramid_guard_fix.py'de; burada yalnız katman-parite kontrolü).

Görev 5 (min_lot_risk_guard): raw lot broker tabanının altındaysa taban lot riski
bütçenin `min_lot_risk_mult` katını aşıyorsa aday red (`MINLOT_RISK`). 2026-12-24
Görev 5 kalan kararı: eşik katı `ev_loss_risk_mult` (3.0) yerine özel ayar
`min_lot_risk_mult` (default 1.25) — XAUUSD 23 Ara vakası 1.61× → 1.25× ile engellenir.
US2000 volume_min=1.0 köprü `5ebdbff7` kanıtı; diğerleri kanaat (vendor tablosu eklenecek).

Çalıştırma:
  cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_t235_fixes.py -q"
"""
import asyncio
import importlib.util
import sys
import time
from pathlib import Path

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.routers import forex as fx  # noqa: E402
from app import decision_journal as dj  # noqa: E402
from app import opportunity_trades as ot  # noqa: E402


@pytest.fixture
def guard_on(monkeypatch):
    """Guard askısını geçersiz kıl + bellek-içi durumu izole et."""
    monkeypatch.setattr(fx, "_FRS_REPEAT_GUARD_FORCE", True)
    monkeypatch.setattr(fx, "_FRS_REPEAT_SEEN", {})
    return guard_on


@pytest.fixture
def journal(monkeypatch, tmp_path):
    j = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", j)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)
    return j


# ============================================================================ Görev 2

def test_task2_settings_defaults():
    s = fx.ForexAutoPaperSettings()
    assert s.frs_repeat_guard_minutes == 30
    assert 0 <= s.frs_repeat_guard_minutes <= 240
    # 2026-12-24 kullanıcı onayı: journal varsayılan AÇIK (yalnız kayıt);
    # risk_budget_shadow kapalı kalır (ortak portföy risk yönetimi yok).
    assert s.decision_journal_enabled is True and s.risk_budget_shadow is False


def test_repeat_guard_first_trigger_allowed_second_blocked(guard_on, journal):
    """İlk tetik İZİN, pencere içinde aynı parmak izi RET (`repeat_guard`)."""
    fp_price, pip = 4000.0, 0.1
    ok1, r1, fp1 = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=fp_price, pip_size=pip)
    assert ok1 is False and r1 == "" and fp1
    ok2, r2, fp2 = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=fp_price, pip_size=pip)
    assert ok2 is True and r2 == "repeat_guard" and fp2 == fp1
    # journal kapalıyken kalıcı kayıt YAZILMAZ (bellek-içi sözlük yeter)
    assert journal.read_all() == []


def test_repeat_guard_price_bucket_similarity(guard_on, journal):
    """Sinyal-benzerliği: aynı fiyat kovasındaki mikro kayma AYNI tetik sayılır;
    farklı fiyat kovası yeni bağımsız sinyaldir."""
    pip = 0.1  # XAUUSD: kova genişliği 2.0 pip × 0.1 = 0.2 fiyat birimi
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.05, pip_size=pip)
    ok_in, r_in, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.10, pip_size=pip)
    assert ok_in and r_in == "repeat_guard"            # aynı kova (4000.0–4000.2)
    ok_new, r_new, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4001.00, pip_size=pip)
    assert not ok_new and r_new == ""                  # farklı kova → yeni sinyal serbest


def test_repeat_guard_different_direction_or_symbol_free(guard_on, journal):
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    for sym, dirn in [("XAUUSD", "SELL"), ("EURUSD", "BUY")]:
        ok, r, _ = fx._frs_repeat_guard_block(sym, dirn, price=4000.0, pip_size=0.1)
        assert not ok and r == ""


def test_repeat_guard_window_expiry_and_no_day_reset(guard_on, journal, monkeypatch):
    """Pencere dışı tetik yeniden serbest; UTC günü değişimi sıfırlama YAPMAZ
    (yalnız pencere süresi belirler — 29 dk önceki kayıt yeni günde de bloklar)."""
    ok1, _, fp = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    assert not ok1
    # 29 dk önce kaydedilmiş gibi: pencere (30 dk) içinde → yeni günde de BLOK
    monkeypatch.setitem(fx._FRS_REPEAT_SEEN, fp, time.time() - 29 * 60.0)
    ok2, r2, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    assert ok2 and r2 == "repeat_guard"
    # 31 dk önce: pencere dışı → serbest
    monkeypatch.setitem(fx._FRS_REPEAT_SEEN, fp, time.time() - 31 * 60.0)
    ok3, r3, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    assert not ok3 and r3 == ""


def test_repeat_guard_zero_minutes_disables(guard_on, journal, monkeypatch):
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_repeat_guard_minutes", 0, raising=False)
    for _ in range(3):
        ok, r, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
        assert not ok and r == ""


def test_repeat_guard_journal_persisted_when_enabled(guard_on, journal, monkeypatch):
    """decision_journal_enabled=True: izinli tetik JSONL'e yazılır; ikinci tetik hem
    bellek-içi hem kalıcı geçmişle (`is_repeat`) RET edilir ve `repeat_guard` kaydı düşer."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", True, raising=False)
    ok1, _, fp = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    assert not ok1
    # izinli tetik henüz kayıt yazmaz (yazma _open_verified/6b gölge bloğundadır);
    # simüle etmek için izinli kararı elle journal'e yaz:
    journal.record(dj.DecisionRecord(utc_ts=time.time(), sinyal_id=fp, sembol="XAUUSD", yon="BUY"))
    ok2, r2, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    assert ok2 and r2 == "repeat_guard"
    recs = journal.read_all()
    assert recs[-1].ret_nedeni == "repeat_guard" and recs[-1].ekstra.get("repeat_guard") is True


def test_repeat_guard_paused_under_pytest_by_default(journal):
    """Test izolasyonu: force bayrağı olmadan pytest ortamında guard ASKIDA (fail-open);
    üretimde (PYTEST env yok) aktif — settings default 30 dk."""
    monkey_free = not fx._FRS_REPEAT_GUARD_FORCE
    assert monkey_free
    ok, r, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1)
    assert not ok and r == ""


def _patch_gates(monkeypatch):
    """_open_verified ön kapılarını izole eder (test_opportunity_trades deseni)."""
    calls = []

    async def fake_open(sym, direction, sl, tp, atr, score, note, **kwargs):
        calls.append((sym, direction))
        return {"ok": True, "cmd_id": "CMD-1", "lots": 0.02, "risk_usd": 10.0}

    monkeypatch.setattr(fx, "open_scan_position", fake_open)
    monkeypatch.setattr(fx, "scan_lot_estimate", lambda *a, **k: None)
    monkeypatch.setattr(fx, "get_symbol_trading_specs", lambda sym, **k: {"pip_size": 0.1, "pip_val": 10.0})
    monkeypatch.setattr(fx, "_LIVE_SPREAD_PIPS", {})
    monkeypatch.setattr(fx._AUTO_SETTINGS, "dxy_filter_enabled", False, raising=False)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "correlation_guard", False, raising=False)
    monkeypatch.setattr(fx, "_RADAR_CACHE", None)
    return calls


def _gold_buy_analysis(**kw):
    base = {
        "symbol": "XAUUSD", "ok": True, "bias": "BUY", "score": 3.4, "price": 4000.0, "price_source": "mt5_tick",
        "atr": 8.0, "frames": {"1h": {"atr": 4.0, "score": 3.0}, "1d": {"atr": 30.0, "score": 2.0}},
        "levels": {"resistances": [{"price": 4020.0}], "supports": [{"price": 3980.0}]}, "sources": {"1h": "mt5"},
    }
    base.update(kw)
    return base


_GOLD_SCAN = {"symbol": "XAUUSD", "direction": "BUY", "average": 0.6, "agreement": 1.0, "summary": "AL"}


def test_repeat_guard_enforced_in_plan_generation(guard_on, journal, monkeypatch):
    """BÜTÜNLEŞME (Görev 2): FRS plan üretiminde aynı tetik 2. kez teklif edilirse
    plan üretilmez — skipped nedeni `repeat_guard`, open_scan_position çağrılmaz."""
    calls = _patch_gates(monkeypatch)
    res1 = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert len(res1["opened"]) == 1 and calls == [("XAUUSD", "BUY")]
    res2 = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
    assert not res2["opened"]
    assert res2["skipped"] and res2["skipped"][0]["reason"].startswith("repeat_guard")
    assert len(calls) == 1  # ikinci plan emre dönüşmedi
    # farklı yön: yeni bağımsız sinyal serbest
    sell_a = _gold_buy_analysis(bias="SELL", score=-3.4)
    sell_scan = {**_GOLD_SCAN, "direction": "SELL", "average": -0.6, "summary": "SAT"}
    res3 = asyncio.run(ot.open_from_scan({"XAUUSD": sell_a}, {"all": [sell_scan]}, None))
    assert len(res3["opened"]) == 1 and calls == [("XAUUSD", "BUY"), ("XAUUSD", "SELL")]


def test_repeat_guard_inert_when_setting_zero_in_plan_generation(guard_on, journal, monkeypatch):
    """frs_repeat_guard_minutes=0 → plan üretimi engellenmez (eski davranış)."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "frs_repeat_guard_minutes", 0, raising=False)
    calls = _patch_gates(monkeypatch)
    for _ in range(2):
        res = asyncio.run(ot.open_from_scan({"XAUUSD": _gold_buy_analysis()}, {"all": [_GOLD_SCAN]}, None))
        assert len(res["opened"]) == 1
    assert len(calls) == 2


# ============================================================================ Görev 3

def _load_bridge(modname: str):
    """mt5_bridge.py'yi saf yükler (MetaTrader5 stub conftest'ten gelir)."""
    spec = importlib.util.spec_from_file_location(
        modname, Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 — MetaTrader5 paketi yoksa köprü saf kuralı forex tarafında testli
        pytest.skip("mt5_bridge saf import edilemedi")
    return mod


def test_pyramid_zero_total_rejected_parity_forex_vs_bridge():
    """Görev 3: başabaş (0) toplam her iki katmanda da RET; neden etiketi aynı."""
    mod = _load_bridge("mt5_bridge_t235")
    for pnl, prot in [(0.0, True), (0.0, False), (-1.0, True), (0.01, True), (2.0, False)]:
        assert mod.pyramid_entry_gate(pnl, prot) == fx.pyramid_entry_gate(pnl, prot), (pnl, prot)
    ok, reason = fx.pyramid_entry_gate(0.0, sl_protected_all=True)
    assert not ok and "pyramid_nonpositive_total" in reason


# ============================================================================ Görev 5

def test_task5_settings_defaults():
    s = fx.ForexAutoPaperSettings()
    assert s.min_lot_risk_guard is True
    assert s.min_lot_risk_mult == 1.25            # Görev 5 kalan kararı (2026-12-24)
    assert s.ev_loss_risk_mult == 3.0             # EV freninin kendi rolü — dokunulmaz


def test_minlot_us2000_evidence_floor(guard_on, journal):
    """Köprü `5ebdbff7` kanıtı: US2000 volume_min=1.0. İstek 0.26 lot (raw) tabanın
    altında; taban lot riski (1.0 × denom = 3.85× bütçe) min_lot_risk_mult (1.25×)
    eşiğini aşıyor → RED."""
    risk_usd = 5.0
    denom = risk_usd / 0.26                      # raw 0.26 lot üreten payda
    ok, reason, floor = fx._minlot_risk_gate_for_candidate("US2000", 0.26, denom, risk_usd)
    assert not ok and "MINLOT_RISK" in reason
    assert floor == pytest.approx(1.0)
    # eşik sınırı: raw ≥ 1/1.25 = 0.80 → taban riski 1.25× eşiğin altında; 0.85 istekte
    # taban riski 1.18× → izin (0.40 istekte 2.5× olurdu → artık O DA reddedilir)
    ok2, reason2, _ = fx._minlot_risk_gate_for_candidate("US2000", 0.85, risk_usd / 0.85, risk_usd)
    assert ok2 and reason2 == ""


def test_minlot_normal_fx_unaffected(guard_on, journal):
    """(ii) Normal FX (raw 0.63 lot) taban üstü → kontrol yok, izin."""
    ok, reason, floor = fx._minlot_risk_gate_for_candidate("EURUSD", 0.63, 107.0, 67.41)
    assert ok and reason == "" and floor == pytest.approx(0.01)
    # tabanın altı ama risk kabul edilebilir: lot tabana yukarı yuvarlanır (izin)
    ok2, reason2, _ = fx._minlot_risk_gate_for_candidate("EURUSD", 0.005, 107.0, 10.7)
    assert ok2 and reason2 == ""                 # 0.01 × 107 = $1.07 < 3 × $10.7


def test_minlot_xau_replica(guard_on, journal):
    """(i) 23 Ara XAUUSD vakası repliği (1.61×): bütçe $8.0 (%1.0 altın bütçesi),
    SL 128.7p (payda 1287 = 128.7 × pip_val 10), min lot 0.01 → taban lot riski
    $12.87 = bütçenin 1.61 katı. Görev 5 kalan kararı: `min_lot_risk_mult` 1.25
    (ceiling $10.0 < $12.87) bu vakayı RED eder; eski `ev_loss_risk_mult` 3.0 katı
    ($24.0 > $12.87) ise GEÇİRİRDİ (eski davranış — davranış değişikliği belgeli)."""
    risk_usd, denom = 8.0, 1287.0
    ok125, reason125, floor = fx.min_lot_risk_gate(
        "XAUUSD", round(risk_usd / denom, 4), denom, risk_usd, min_lot_risk_mult=1.25)
    assert not ok125 and "MINLOT_RISK" in reason125 and floor == pytest.approx(0.01)
    ok_old, reason_old, _ = fx.min_lot_risk_gate(
        "XAUUSD", round(risk_usd / denom, 4), denom, risk_usd, min_lot_risk_mult=3.0)
    assert ok_old and reason_old == ""           # $12.87 < $24.0 → eski davranış izin
    # ayar kapısı da default 1.25 ile aynı vakayı reddeder
    ok_set, reason_set, _ = fx._minlot_risk_gate_for_candidate("XAUUSD", round(risk_usd / denom, 4), denom, risk_usd)
    assert not ok_set and "MINLOT_RISK" in reason_set


def test_minlot_guard_setting_off_keeps_old_behavior(guard_on, journal, monkeypatch):
    """(iv) min_lot_risk_guard=False → ayar kapısı red üretmez (eski davranış)."""
    monkeypatch.setattr(fx._AUTO_SETTINGS, "min_lot_risk_guard", False, raising=False)
    ok, reason, _ = fx._minlot_risk_gate_for_candidate("US2000", 0.26, 5.0 / 0.26, 5.0)
    assert ok and reason == ""
    ok2, reason2, _ = fx._minlot_risk_gate_for_candidate("XAUUSD", 0.005, 1287.0, 8.8)
    assert ok2 and reason2 == ""
    # saf kapı ayarsızdır: ayar kapısı kapalıyken bile doğrudan çağrılırsa red üretir
    ok3, reason3, _ = fx.min_lot_risk_gate("US2000", 0.26, 5.0 / 0.26, 5.0, 3.0)
    assert not ok3 and "MINLOT_RISK" in reason3


def test_minlot_bad_inputs_fail_open(guard_on, journal):
    """Eksik/geçersiz girdi → yanlış blok yerine izin (eksik kanıt engellemez)."""
    for sym, raw, denom, risk in [("XAUUSD", 0.0, 0.0, 10.0), ("XAUUSD", 0.0, 100.0, 0.0),
                                  ("XAUUSD", 0.0, 100.0, -5.0)]:
        ok, reason, _ = fx.min_lot_risk_gate(sym, raw, denom, risk, 1.25)
        assert ok and reason == ""


# ============================================================================ köprü min-lot kanıtı (referans)

def test_bridge_min_lot_rejection_still_present():
    """Köprü `5ebdbff7` min-lot reddi yerinde kalır (backend guard ek katmandır):
    `raw_lots < min_vol` → emir reddi (istenen lot broker minimumunun altında)."""
    mod = _load_bridge("mt5_bridge_t235b")
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert "raw_lots < min_vol" in src and "broker minimumunun altında" in src
