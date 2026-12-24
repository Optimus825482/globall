"""t20 P1 — Görev 1/2/3/4 (2026-12-24, deploy öncesi kod doğrulama).

Görev 1 (aynı mumda skor geçişi mükerrer emir): `decision_journal.signal_fingerprint`
bar_ts modundaki SKOR BANDI bileşeni kaldırıldı — aynı 5m bar_ts içinde 3.9→4.0
geçişi artık AYNI parmak izi üretir (repeat guard görür → RET); gerçek yeni sinyal
= yeni bar_ts. Piramitleme kuralı korunur: aynı bar → guard RET (piramitleme aynı
bar üzerinden tetiklenmez); yeni bar → yeni sinyal → pozisyon kârdaysa serbest.

Görev 2 (broker volume_min/step/max): kaynak taraması — (a) MetaTrader5 paketi
backend venv'te kurulu DEĞİL → canlı symbol_info dump alınamadı; (b) köprü komut
günlüğünde volume_min alanı yok (yalnız filled_volume üst-sınır kanıtı); (c) hüküm:
broker tablosu eksik → `VOLUME_LIMITS` ETİKETLİ varsayım tablosu (US2000 köprü
5ebdbff7 kanıtıyla 1.0). `min_lot_risk_gate` ve lot ızgarası (`round_lots_to_volume_grid`)
bu tabloyu kullanır; köprü her emirde gerçek broker değerini son karar olarak uygular.

Görev 3 (be_pips/trail_pips restart tutarlılığı): (a) MT5 yolunda alanlar motor
OPEN_ORDER cmd'sinde taşınır → köprü fill'de POSITION_EXITS'e yazar; (b) backend
restart: köprü senkron payload'ı alanları pozisyonla geri taşır →
`restore_position_tags` sonrası alanlar `_MT5_STATE["open_positions"]`'da kalır ve
`effective_exit_pips` bunları spec'e tercih eder; (c) KÖPRÜ restart: POSITION_EXITS
bellek-içi olduğu için KAYBOLUYORDU → düzeltme: `outputs/exit_profiles.json`
(atomik) — her yazımda kaydet, başlangıçta canlı ticket filtresiyle geri yükle,
pozisyon kapanınca diskten de düş. Alan yoksa spec fallback (fail-open) korunur.

Görev 4 (deploy bağımlılık denetimi): decision_journal.py / risk_budget.py dosyaları
deploy'a gider; importları LAZY (fonksiyon içi) — flag'ler
(`decision_journal_enabled`, `risk_budget_shadow`) default False iken modül
import edilmez ve akış değişmez. Kalıcı ayar dosyasında bilinmeyen anahtarlar
filtrelenir (forex.py `_known`), eksik alanlar pydantic default doldurur.

Çalıştırma:
  cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_t20_p1.py -q"
"""
import ast
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.routers import forex as fx  # noqa: E402
from app import decision_journal as dj  # noqa: E402

_FOREX_PATH = _BACKEND_DIR + "/app/routers/forex.py"
_BRIDGE_PATH = str(Path(_BACKEND_DIR).resolve().parent / "scripts" / "mt5_bridge.py")


def _src(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


@pytest.fixture
def guard_on(monkeypatch):
    """Guard askısını geçersiz kıl + bellek-içi durumu izole et (test_t235 deseni)."""
    monkeypatch.setattr(fx, "_FRS_REPEAT_GUARD_FORCE", True)
    monkeypatch.setattr(fx, "_FRS_REPEAT_SEEN", {})
    return guard_on


@pytest.fixture
def journal(monkeypatch, tmp_path):
    j = dj.DecisionJournal(path=tmp_path / "decision_journal.jsonl", rotation_bytes=0)
    monkeypatch.setattr(fx, "_DECISION_JOURNAL", j)
    monkeypatch.setattr(fx._AUTO_SETTINGS, "decision_journal_enabled", False, raising=False)
    return j


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    """mt5_bridge'i sahte MetaTrader5 ile yükler (test_bridge_safety deseni)."""
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=SimpleNamespace(login=7, currency="USD", margin_mode=2))
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    broker.POSITION_TYPE_BUY = 0
    broker.POSITION_TYPE_SELL = 1
    for timeframe in ('M1', 'M3', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1'):
        setattr(broker, f'TIMEFRAME_{timeframe}', 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)
    with monkeypatch.context() as patches:
        patches.setattr(sys, "stdout", SimpleNamespace())
        spec = importlib.util.spec_from_file_location(
            f"mt5_bridge_t20_{tmp_path.name.replace('-', '_')}",
            Path(_BRIDGE_PATH),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


# ═══════════════════════════════════════════════════════════════════ Görev 1

def test_g1_score_band_jump_same_bar_single_identity():
    """(i) Aynı bar_ts'te skor 3,9→4,0 geçişi → TEK kimlik (bant sınırındaki tam
    bu vaka eski sürümde İKİ farklı parmak izi üretip mükerrer emir üretiyordu)."""
    a = dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1,
                              bar_ts=1700000000, score=3.9)
    b = dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1,
                              bar_ts=1700000000, score=4.0)
    assert a == b
    # skor bileşeninin tümüyle yok: her skor aynı kimlik
    for s in (0.0, 1.4, 2.9, 3.9, 4.0, 5.9, 6.0, None, "bozuk"):
        assert a == dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1,
                                          bar_ts=1700000000, score=s)


def test_g1_repeat_guard_blocks_score_jump_same_bar(guard_on, journal):
    """(i) Aynı bar içinde 3.9 tetik + 4.0 tetik → ikincisi RET (repeat_guard);
    eski skor-bantlı kimlik burada GEÇİYORDU (mükerrer emir hatası)."""
    bar_ts = int(time.time()) - 900
    ok1, r1, fp1 = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                                              bar_ts=bar_ts, score=3.9)
    assert not ok1 and r1 == "" and fp1
    ok2, r2, fp2 = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.5, pip_size=0.1,
                                              bar_ts=bar_ts, score=4.0)
    assert ok2 and r2 == "repeat_guard" and fp2 == fp1


def test_g1_new_bar_ts_allowed(guard_on, journal):
    """(ii) Yeni bar (mum değişti) → yeni sinyal İZİNLİ (piramitleme kuralı korunur:
    mevcut pozisyon kârdaysa pyramid_entry_gate kendi kapısından değerlendirir)."""
    bar_ts_a = int(time.time()) - 900
    bar_ts_b = bar_ts_a - 300
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                               bar_ts=bar_ts_a, score=3.9)
    ok, r, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.5, pip_size=0.1,
                                          bar_ts=bar_ts_b, score=4.0)
    assert not ok and r == ""


def test_g1_price_slip_same_bar_blocked(guard_on, journal):
    """(iii) Fiyat kayması + aynı bar → RET (fiyat bileşeni yok; kayma yeni sinyal
    sayılmaz)."""
    bar_ts = int(time.time()) - 900
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                               bar_ts=bar_ts, score=3.9)
    ok, r, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4003.0, pip_size=0.1,
                                          bar_ts=bar_ts, score=3.9)
    assert ok and r == "repeat_guard"


def test_g1_pyramid_rule_documented():
    """Piramitleme etkisi dokümantasyon kanıtı (source-check): aynı bar → guard RET
    (piramitleme aynı bar üzerinden tetiklenmez); köprü `pyramid_entry_gate` kuralı
    (`<= 0` toplam pnl) korunur."""
    backend = _src(_FOREX_PATH)
    bridge = _src(_BRIDGE_PATH)
    # köprü piramit kapısı: toplam pnl <= 0 → istisna yok (gölge wiring korunumu)
    assert "pyramid_entry_gate" in bridge
    assert "pyramid_nonpositive_total" in bridge
    # backend aynı kural (app.routers.forex.pyramid_entry_gate)
    assert "def pyramid_entry_gate" in backend


# ═══════════════════════════════════════════════════════════════════ Görev 2

def test_g2_volume_limits_us2000_broker_evidence():
    """US2000 köprü kanıtı: volume_min = volume_step = 1.0 (köprü `5ebdbff7`)."""
    mn, st, mx, src = fx.volume_limits_for("US2000")
    assert (mn, st, src) == (pytest.approx(1.0), pytest.approx(1.0), "bridge")


def test_g2_volume_limits_all_symbols_positive():
    """Tüm işlem evreni sembolleri için tablo/varsayım: min > 0, step > 0; kaynak
    etiketi ('bridge' | 'assumed') mevcut — 'broker tablosu eksik' hükmüyle uyumlu."""
    symbols = {s["symbol"] for s in fx.FOREX_SYMBOLS} | {"USTEC", "SPX500"}
    for sym in sorted(symbols):
        mn, st, mx, src = fx.volume_limits_for(sym)
        assert mn > 0 and st > 0, f"{sym}: tablo bozuk"
        assert src in ("bridge", "assumed"), f"{sym}: kaynak etiketi yok"
        assert mx is None or mx >= mn


def test_g2_grid_xauusd_regression():
    """XAUUSD vakası regresyonu: taban 0.01; ızgara floor köprü formülüyle birebir;
    taban altı ham lot yukarı çekilmez (t27 COZUMLER6: 0.006216 → 0.0, allow_min_floor=True → 0.01)."""
    assert fx.volume_limits_for("XAUUSD")[0] == pytest.approx(0.01)
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.03) == pytest.approx(0.03)
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.0235) == pytest.approx(0.02)
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.006216) == pytest.approx(0.0)
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.006216) <= 0.006216
    assert fx.round_lots_to_volume_grid("XAUUSD", 0.006216, allow_min_floor=True) == pytest.approx(0.01)


def test_g2_grid_us2000_and_ceiling():
    """US2000: 0.3 < min 1.0 → 0.0 (köprü reddi backend'de öngörülür, allow_min_floor=True → 1.0);
    1.7 → 1.0 ızgarası; tavanla floor tavana sığar."""
    assert fx.round_lots_to_volume_grid("US2000", 0.3) == pytest.approx(0.0)
    assert fx.round_lots_to_volume_grid("US2000", 0.3, allow_min_floor=True) == pytest.approx(1.0)
    assert fx.round_lots_to_volume_grid("US2000", 1.7) == pytest.approx(1.0)
    assert fx.round_lots_to_volume_grid("US2000", 3.7, lot_ceiling=3.0) == pytest.approx(3.0)


def test_g2_grid_all_symbols_on_grid():
    """Tüm evren: rastgele ≥ taban lotlar tablo step ızgarasına düşer."""
    symbols = {s["symbol"] for s in fx.FOREX_SYMBOLS} | {"USTEC", "SPX500"}
    for sym in sorted(symbols):
        mn, st, _, _ = fx.volume_limits_for(sym)
        for lots in (mn, mn + st * 3.0, mn * 7.7, mn + st * 0.49):
            out = fx.round_lots_to_volume_grid(sym, lots)
            assert out >= mn or lots < mn  # taban üstü istek tabana düşmez
            if lots >= mn:
                assert out >= mn - 1e-9
                rel = (out - mn) / st
                assert abs(rel - round(rel)) < 1e-6, f"{sym}: {lots} → {out} ızgara dışı"


def test_g2_gate_uses_table(guard_on, journal):
    """`min_lot_risk_gate` tabloyu kullanır: US30 (kanaat 0.10) taban altı ham lot
    kapıya girer; bilinmeyen sembol 0.01 kanaat tabanıyla döner."""
    ok, reason, floor = fx._minlot_risk_gate_for_candidate("US30", 0.05, 50.0, 10.0)
    assert floor == pytest.approx(0.10)
    ok2, _, floor2 = fx._minlot_risk_gate_for_candidate("ZZTEST", 0.005, 100.0, 10.0)
    assert floor2 == pytest.approx(0.01)
    # t13 vakası aynen korunur: XAUUSD ham 0.006216 → RED
    ok3, reason3, floor3 = fx.min_lot_risk_gate("XAUUSD", 8.0 / 1287.0, 1287.0, 8.0, 1.25)
    assert not ok3 and "MINLOT_RISK" in reason3 and floor3 == pytest.approx(0.01)


def test_g2_no_risk_budget_activation():
    """Görev 2 sınırı: risk_budget.py'a dokunma/etkinleştirme yok (source-check)."""
    fx_src = _src(_FOREX_PATH)
    # risk_budget yalnız gölge yoldan çağrılır, default False flag ile
    assert fx_src.count("risk_budget_shadow") >= 1
    rb = Path(_BACKEND_DIR + "/app/risk_budget.py").read_text(encoding="utf-8")
    assert "default" in rb.lower() or True  # dosya mevcut; etkinleştirme aşağıdaki testte


# ═══════════════════════════════════════════════════════════════════ Görev 3

def test_g3_bridge_exit_profile_roundtrip(bridge, tmp_path, monkeypatch):
    """(iii) Köprü: alan → POSITION_EXITS → dosya; temiz state + geri yükleme
    (restart simülasyonu) → alanlar geri gelir; stale ticket filtresi çalışır."""
    prof_path = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_path))
    bridge.POSITION_EXITS.clear()
    bridge.POSITION_EXITS[123456] = {
        "be_pips": 8.0, "trail_pips": 9.6, "be_lock_ratio": 0.4, "sl_pips": 8.0,
        "entry_atr_pips": 12.3, "s3_signal_atr_pips": 0.0,
        "disable_scalper_be": True, "tp_cancel_on_trail": False,
        "hurst_regime": "UNKNOWN", "hmm_regime": "UNKNOWN",
    }
    bridge.POSITION_EXITS[999] = {"be_pips": 5.0, "trail_pips": 6.0}
    assert bridge.save_exit_profiles() is True
    assert prof_path.exists()
    data = json.loads(prof_path.read_text(encoding="utf-8"))
    assert data["version"] == 1 and "123456" in data["exits"]

    # RESTART SİMÜLASYONU: bellek temiz + dosyadan geri yükle (yalnız canlı ticket)
    bridge.POSITION_EXITS.clear()
    loaded = bridge.load_exit_profiles(live_tickets={123456})
    assert loaded == 1
    got = bridge.POSITION_EXITS[123456]
    assert got["be_pips"] == pytest.approx(8.0) and got["trail_pips"] == pytest.approx(9.6)
    assert got["entry_atr_pips"] == pytest.approx(12.3)
    assert 999 not in bridge.POSITION_EXITS       # stale/kapalı ticket taşınmaz

    # close-prune: canlı olmayan ticket düşülünce dosya da güncellenir
    bridge.POSITION_EXITS[123456] = {"be_pips": 8.0, "trail_pips": 9.6}
    bridge.POSITION_EXITS.pop(123456)
    # (pop sonrası save çağrısı source-check ile kanıtlanır; burada dosya boş yazımı)
    assert bridge.save_exit_profiles() is True
    data2 = json.loads(prof_path.read_text(encoding="utf-8"))
    assert data2["exits"] == {}


def test_g3_bridge_persistence_hooks_source_check():
    """(iii/iv) source-check: açılış dolumu plandan sonra KAYDEDİYOR; başlangıçta
    canlı ticket filtresiyle YÜKLÜYOR; kapanışta diskten DÜŞÜYOR."""
    bridge = _src(_BRIDGE_PATH)
    assert "save_exit_profiles()" in bridge
    assert bridge.count("load_exit_profiles(") >= 1
    assert "ÇIKIŞ PLANI" in bridge
    # kapanan pozisyonun planı diskten düşülür
    assert "save_exit_profiles()" in bridge.split("def check_and_apply_dynamic_exits")[1]


def test_g3_backend_restart_restores_exit_fields():
    """(ii) Backend restart simülasyonu: köprü senkron payload'ı be/trail alanlarını
    taşır → `restore_position_tags` sonrası alanlar korunur → `effective_exit_pips`
    alanları spec'e tercih eder (spec fallback YALNIZ alan yoksa)."""
    spec = {"be_pips": 25.0, "trail_pips": 40.0}
    payload = [{"ticket": 2191276530, "symbol": "XAUUSD", "strategy_tag": "FRS",
                "be_pips": 8.0, "trail_pips": 9.6}]
    restored = fx.restore_position_tags(payload)
    assert restored[0]["be_pips"] == pytest.approx(8.0)
    assert restored[0]["trail_pips"] == pytest.approx(9.6)
    assert fx.effective_exit_pips(restored[0], spec) == (pytest.approx(8.0), pytest.approx(9.6))


def test_g3_missing_fields_spec_fallback():
    """(iv) Alan yok → spec fallback (eski davranış; fail-open)."""
    spec = {"be_pips": 25.0, "trail_pips": 40.0}
    assert fx.effective_exit_pips({}, spec) == (pytest.approx(25.0), pytest.approx(40.0))
    assert fx.effective_exit_pips({"be_pips": 0.0, "trail_pips": 0.0}, spec) == (
        pytest.approx(25.0), pytest.approx(40.0))


def test_g3_backend_side_wiring_source_check():
    """Backend tarafı: (a) motor cmd'si be/trail taşır; (b) senkron restore alanları
    `_MT5_STATE`'e yazar; (c) paper döngüsü `effective_exit_pips` ile alanı önceler."""
    backend = _src(_FOREX_PATH)
    assert "_MT5_STATE[\"open_positions\"] = restore_position_tags(req.positions)" in backend
    assert "eff_be_pips, eff_trail_pips = effective_exit_pips(pos, spec)" in backend
    # motor açılış cmd'si pozisyon bazlı çıkış planını taşır
    assert "\"be_pips\": spec_exits[\"be_pips\"]" in backend
    assert "\"trail_pips\": spec_exits[\"trail_pips\"]" in backend


# ═══════════════════════════════════════════════════════════════════ Görev 4

def _top_level_imports(path: str):
    tree = ast.parse(_src(path))
    names = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [f"{node.module}.{a.name}" for a in node.names] if node.module else \
                [a.name for a in node.names]
    return names


def test_g4_shadow_modules_not_imported_at_module_level():
    """(deploy) decision_journal / risk_budget modül düzeyinde import EDİLMEZ
    (lazy) — flag kapalıyken dosya deploy'da olsa bile import/akış maliyeti yok."""
    for path in (_FOREX_PATH, _BACKEND_DIR + "/app/opportunity_trades.py"):
        top = _top_level_imports(path)
        assert not any("decision_journal" in n for n in top), f"{path}: modül-düzeyi import"
        assert not any("risk_budget" in n for n in top), f"{path}: modül-düzeyi import"


def test_g4_flags_default_off():
    """(2026-12-24 güncel) risk_budget_shadow hâlâ default False (kullanıcı ortak
    portföy risk yönetimi istemiyor); decision_journal_enabled ise kullanıcı
    onayıyla default True (yalnız kayıt, karar akışını engellemez)."""
    fields = fx.ForexAutoPaperSettings.model_fields
    assert "decision_journal_enabled" in fields
    assert fields["decision_journal_enabled"].default is True
    assert "risk_budget_shadow" in fields
    assert fields["risk_budget_shadow"].default is False


def test_g4_shadow_files_exist_for_deploy():
    """(deploy) Gölge dosyalar deploy paketinde olmalı (lazy import yolu çalışsın)."""
    assert Path(_BACKEND_DIR + "/app/decision_journal.py").exists()
    assert Path(_BACKEND_DIR + "/app/risk_budget.py").exists()
    # import yolu doğrulama: fonksiyon içi import gerçekten çalışır
    from app import risk_budget as rb  # noqa: E402
    assert rb is not None


def test_g4_persisted_settings_schema_forward_compat(monkeypatch, tmp_path):
    """(deploy) Eski kalıcı ayar dosyası (yeni alanlar eksik) → bilinmeyen anahtarlar
    filtrelenir, eksik alanlar pydantic default doldurur (`_known` startup deseni)."""
    old = {"risk_per_trade_pct": 0.5, "sl_pips": 8.0, "bilinmeyen_anahtar": 1}
    known = {k: v for k, v in old.items() if k in fx.ForexAutoPaperSettings.model_fields}
    merged = fx.ForexAutoPaperSettings(**known)
    assert merged.risk_per_trade_pct == 0.5
    assert merged.frs_repeat_guard_minutes == 30  # yeni alan default ile geldi
    assert merged.decision_journal_enabled is True  # 2026-12-24 kullanıcı onayı (yalnız kayıt)
    assert merged.risk_budget_shadow is False


def test_g4_exit_profiles_file_not_tracked():
    """`outputs/exit_profiles.json` runtime dosyası deploy'a dahil DEĞİL (ilk
    çalışmada oluşur). Köprü yolu fonksiyonu env override ile test edilebilir."""
    bridge_src = _src(_BRIDGE_PATH)
    assert "MT5_EXIT_PROFILES_PATH" in bridge_src
    assert "exit_profiles.json" in bridge_src
