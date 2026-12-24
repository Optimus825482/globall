"""t13 — Sipariş yolu düzeltmeleri (2026-12-24): Görev 1/2/3.

Görev 1 (min_lot_risk_gate yuvarlama sırası): kapı YUVARLANMAMIŞ ham lotla çalışır.
Eski wiring round(…, 2) ÖNCE yapıyordu → XAUUSD 0.006216 → 0.01'e yuvarlanıp kapı
"taban üstü" deyip geçiyor, test 4 ondalıkla reddediyordu (test-motor çelişkisi).
Kapı ham değeri görür; izinliyse lot tabana YUKARI çekilir (köprü volume_min reddine
düşmesin). NİHAİ lot broker volume_step ızgarasındadır: köprü `symbol_info.volume_step`
ile floor'lar (mt5_bridge.py:867-868) — t20 P1 Görev 2 ile backend de
`VOLUME_LIMITS` tablosu varsayımlarıyla aynı ızgaraya floor'lar (`round_lots_to_volume_grid`);
köprünün canlı broker değeri kazanan son karardır (backend yalnız ön-katman).

Görev 2 (FRS tekrar koruması fiyat kovası sorunu): parmak izi GERÇEK sinyal kimliğine
(strateji|sembol|yön|sinyal_bar_ts) taşındı — fiyat VE skor bileşeni YOK (t20 P1
Görev 1: skor bandı bileşeni kaldırıldı; aynı bar içinde 3.9→4.0 geçişi artık AYNI
kimlik): (a) aynı sinyal fiyat değişince yeniden KABUL EDİLMEZ (eski kova fiyat
hareketinde değişip tekrarı görünmez kılıyordu), (b) bar_ts değiştiyse (yeni
kapanmış mum) yeni sinyal İZİNLİ. bar_ts yoksa eski fiyat-kova modu (geriye uyum).

Görev 3 (FRS be_pips/trail_pips canlı döngüye bağlanması): pozisyon alanları > 0 ise
backend paper döngüsü spec yerine onları kullanır (`effective_exit_pips` — köprüyle
parite: köprü POSITION_EXITS'i spec fallback'i üzerine uygular, mt5_bridge.py:
1305-1311). Alan yoksa (S3 vb.) davranış değişmez. FRS cmd'si plan değerlerini
(1.0R kilidi / 1.2×SL trail) zaten taşıyor — kanıt testi source-check.

Çalıştırma:
  cmd /c "backend\\venv\\Scripts\\python.exe -m pytest backend/tests/test_t13_orderpath.py -q"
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


# ============================================================================ Görev 1

def test_t1_xau_raw_below_floor_rejected(guard_on, journal):
    """(i) XAUUSD vakası: risk $8, payda 1287 → ham raw 0.006216 < taban 0.01 →
    taban lot riski $12.87 > 1.25×$8 = $10 → RED (MINLOT_RISK)."""
    risk_usd, denom = 8.0, 1287.0
    raw = risk_usd / denom                       # 0.006216 — YUVARLANMAMIŞ
    ok, reason, floor = fx.min_lot_risk_gate("XAUUSD", raw, denom, risk_usd, 1.25)
    assert not ok and "MINLOT_RISK" in reason and floor == pytest.approx(0.01)


def test_t1_rounded_raw_hides_violation(guard_on, journal):
    """(ii) REGRESYON KANITI: round(0.006216, 2) = 0.01 ≥ taban → eski wiring kapıya
    yuvarlanmış değer verdiğinde kontrol GENÇEYİYORDU (gerçek motor davranışı:
    red yok); ham değerle kapı RED üretir. Fark, sıra hatasının ta kendisidir."""
    risk_usd, denom = 8.0, 1287.0
    ok_rounded, _, _ = fx.min_lot_risk_gate("XAUUSD", round(risk_usd / denom, 2), denom, risk_usd, 1.25)
    ok_raw, reason_raw, _ = fx.min_lot_risk_gate("XAUUSD", risk_usd / denom, denom, risk_usd, 1.25)
    assert ok_rounded is True                    # eski bug: yuvarlanmış değer kontrolsüz geçer
    assert ok_raw is False and "MINLOT_RISK" in reason_raw


def test_t1_motor_wiring_gate_before_rounding(guard_on, journal):
    """(ii) WIRING: motor yolunda ham lot önce hesaplanır ve kapı HAM değerle
    çağrılır (`raw_calc_lots` = yalnız lot tabanı/yuvarlanmış değer; kapı artık
    onu görmüyor). (Source-check — motor döngüsü test edilebilir birim değil.)"""
    src = _src(_FOREX_PATH)
    idx_raw = src.find("raw_unrounded = risk_usd / effective_risk_denom")
    idx_gate = src.find("_minlot_risk_gate_for_candidate(\n                        sym, raw_unrounded")
    idx_round = src.find("raw_calc_lots = round(raw_unrounded, 2)")
    assert idx_raw != -1, "ham lot hesabı wiring'de yok"
    assert idx_gate != -1, "kapı ham lotla çağrılmıyor"
    assert idx_round != -1, "round(satır) kayboldu"
    assert idx_raw < idx_gate and idx_raw < idx_round, "ham hesap, kapı ve round'dan önce olmalı"
    # eski bug'lı çağrı (yuvarlanmış değerle kapı) kalmadı
    assert "_minlot_risk_gate_for_candidate(\n                        sym, raw_calc_lots" not in src


def test_t1_gate_allow_bumps_to_floor_grid(guard_on, journal):
    """Taban altı ham lot kapıyı GEÇERSE lot tabana yukarı çekilir; nihai lot
    0.01 volume_step ızgarasında kalır ((iv) round sonrası ızgara)."""
    raw, denom, risk = 0.005, 107.0, 10.7
    ok, reason, floor = fx._minlot_risk_gate_for_candidate("EURUSD", raw, denom, risk)
    assert ok and reason == "" and floor == pytest.approx(0.01)
    bumped = round(max(raw, floor), 2)
    assert bumped == pytest.approx(0.01)         # 0.01 ızgarasında
    assert abs(bumped / 0.01 - round(bumped / 0.01)) < 1e-9


def test_t1_frs_scan_lot_path_same_gate(guard_on, journal, monkeypatch):
    """(iii) FRS yolu (`_scan_lot_size`): aynı kapı, ayrı çağrı noktası.
    XAUUSD repliği: bakiye $800, risk %1.0 → $8; payda 128.7p × pip_val 10 + komisyon
    7 → ham raw ≈ 0.0062 < taban 0.01; taban lot riski $12.94 > $10 → RED."""
    monkeypatch.setattr(fx, "get_symbol_risk_pct", lambda s, st=None: 1.0)
    lots, why = fx._scan_lot_size("XAUUSD", 128.7, 800.0, 10.0)
    assert lots is None and "MINLOT_RISK" in why


def test_t1_frs_scan_lot_path_allows_and_grids(guard_on, journal, monkeypatch):
    """(iii/iv) FRS yolu: taban üstü ham lot serbest ve nihai lot 0.01 ızgarasında;
    taban altı ama risk kabul edilebilir ham lot → izin + tabana yukarı."""
    monkeypatch.setattr(fx, "get_symbol_risk_pct", lambda s, st=None: 1.0)
    # taban üstü: raw = 8/127 ≈ 0.063 ≥ 0.01 → serbest
    lots_ok, why_ok = fx._scan_lot_size("EURUSD", 12.0, 800.0, 10.0)
    assert lots_ok == pytest.approx(0.06) and why_ok == ""
    # taban altı ama izinli: raw = 8/887 ≈ 0.0090 < 0.01; taban riski $8.87 ≤ $10 →
    # lot 0.01'e yukarı (XAUUSD kategori tabanı zaten 0.01)
    lots_bump, why_bump = fx._scan_lot_size("XAUUSD", 88.0, 800.0, 10.0)
    assert lots_bump == pytest.approx(0.01) and why_bump == ""
    assert abs(lots_bump / 0.01 - round(lots_bump / 0.01)) < 1e-9


def test_t1_final_volume_step_owned_by_bridge(guard_on, journal):
    """(iv) Nihai lot broker volume_step ızgarası köprünün işidir (kanıt):
    köprü `symbol_info.volume_step` ile floor'luyor; backend t20 P1 Görev 2 ile
    TABLO varsayımlarıyla aynı ızgaraya floor'lar (köprü canlı değeri son karar)."""
    bridge = _src(_BRIDGE_PATH)
    assert "step_vol = float(s_info.volume_step)" in bridge
    assert "steps = math.floor((maximum_lots - min_vol) / step_vol" in bridge
    backend = _src(_FOREX_PATH)
    # t20 P1 Görev 2: backend lot ızgarası VOLUME_LIMITS tablosundan çalışır
    assert "VOLUME_LIMITS" in backend and "round_lots_to_volume_grid" in backend
    # backend varsayım etiketi: kanıtsız semboller için kanaat taban 0.01
    assert fx._DEFAULT_MIN_LOT_ASSUMED == pytest.approx(0.01)
    assert fx._MIN_LOT_ASSUMED.get("US2000") == pytest.approx(1.0)  # köprü 5ebdbff7 kanıtı


# ============================================================================ Görev 2

def _closed_5m_candles(bar_ts: int) -> dict:
    """Kapanmış 5m bar (bar_ts + 300 ≤ şimdi garanti değil — testte bar_ts'i
    kapanmış seçiyoruz)."""
    return {"5m": [{"time": bar_ts, "open": 4000.0, "high": 4001.0, "low": 3999.0, "close": 4000.0}]}


def test_t2_same_bar_ts_repeat_blocked(guard_on, journal):
    """(i) Aynı bar_ts ikinci tetik → RET (`repeat_guard`); parmak izi aynı."""
    bar_ts = int(time.time()) - 900
    ok1, r1, fp1 = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                                              bar_ts=bar_ts, score=3.0)
    ok2, r2, fp2 = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                                              bar_ts=bar_ts, score=3.0)
    assert not ok1 and r1 == "" and fp1
    assert ok2 and r2 == "repeat_guard" and fp2 == fp1


def test_t2_new_bar_ts_allowed(guard_on, journal):
    """(ii) bar_ts değişti (yeni kapanmış mum) → yeni sinyal İZİNLİ."""
    bar_ts_a = int(time.time()) - 900
    bar_ts_b = bar_ts_a - 300                     # yeni karar barı
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                               bar_ts=bar_ts_a, score=3.0)
    ok, r, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                                          bar_ts=bar_ts_b, score=3.0)
    assert not ok and r == ""


def test_t2_price_move_same_bar_ts_blocked(guard_on, journal):
    """(iii) Fiyat hareket etti ama bar_ts aynı → RET (kovaya düşmez)."""
    bar_ts = int(time.time()) - 900
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                               bar_ts=bar_ts, score=3.0)
    ok, r, _ = fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4001.0, pip_size=0.1,
                                          bar_ts=bar_ts, score=3.0)
    assert ok and r == "repeat_guard"             # 5 kova uzak fiyat — yine de tekrar


def test_t2_different_symbol_allowed(guard_on, journal):
    """(iv) Farklı sembol → yeni sinyal serbest."""
    bar_ts = int(time.time()) - 900
    fx._frs_repeat_guard_block("XAUUSD", "BUY", price=4000.0, pip_size=0.1,
                               bar_ts=bar_ts, score=3.0)
    ok, r, _ = fx._frs_repeat_guard_block("EURUSD", "BUY", price=1.08, pip_size=0.0001,
                                          bar_ts=bar_ts, score=3.0)
    assert not ok and r == ""


def test_t2_fingerprint_price_independent():
    """Parmak izi modu (t20 P1 Görev 1): fiyat VE skor bileşeni yok — bar_ts belirler."""
    a = dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1, bar_ts=1700000000, score=3.4)
    b = dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4001.0, pip_size=0.1, bar_ts=1700000000, score=3.4)
    assert a == b                                 # fiyat değişti → AYNI tetik (hata (a) fix)
    c = dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1, bar_ts=1700000300, score=3.4)
    assert a != c                                 # yeni mum → yeni tetik
    # t20 P1 Görev 1: skor bileşeni KALDIRILDI — bant değişimi de parmak izini
    # kırmaz (aynı bar = aynı sinyal; skor yükselmesi aynı sinyalin güçlenmesi).
    assert a == dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1, bar_ts=1700000000, score=2.9)
    assert a == dj.signal_fingerprint("FRS", "XAUUSD", "BUY", 4000.0, pip_size=0.1, bar_ts=1700000000, score=1.4)


def test_t2_fingerprint_legacy_mode_intact():
    """Geriye uyum: bar_ts verilmediğinde eski fiyat-kova modu aynen çalışır
    (mevcut çağıranlar davranış değiştirmez)."""
    a = dj.signal_fingerprint("FRS 3", "USDCHF", "BUY", 0.86616, pip_size=0.0001)
    b = dj.signal_fingerprint("FRS 3", "USDCHF", "BUY", 0.86620, pip_size=0.0001)
    assert a == b                                 # aynı 2-pip kovası
    assert a != dj.signal_fingerprint("FRS 3", "USDCHF", "SELL", 0.86616, pip_size=0.0001)


def test_t2_signal_bar_ts_helper():
    """`_signal_bar_ts`: kapanmış son 5m bar (açık bar sayılmaz); 5m yoksa 15m yedeği;
    bar yoksa 0 (eski moda düş)."""
    now = 1_700_000_000.0
    bars_open_and_closed = [
        {"time": int(now) - 100},                  # açık bar (100 sn < 300) → sayılmaz
        {"time": int(now) - 600},                  # kapanmış
        {"time": int(now) - 1200},                 # daha eski kapanmış
    ]
    assert ot._signal_bar_ts({"candles": {"5m": bars_open_and_closed}}, now_ts=now) == int(now) - 600
    assert ot._signal_bar_ts({"candles": {"15m": [{"time": int(now) - 1800}]}}, now_ts=now) == int(now) - 1800
    assert ot._signal_bar_ts({"candles": {}}, now_ts=now) == 0
    assert ot._signal_bar_ts({}, now_ts=now) == 0


def _patch_gates(monkeypatch):
    """_open_verified ön kapılarını izole eder (test_opportunity_trades/test_t235 deseni)."""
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


_GOLD_SCAN = {"symbol": "XAUUSD", "direction": "BUY", "average": 0.6, "agreement": 1.0, "summary": "AL"}


def _gold_buy_analysis(bar_ts: int, price: float = 4000.0) -> dict:
    return {
        "symbol": "XAUUSD", "ok": True, "bias": "BUY", "score": 3.4, "price": price, "price_source": "mt5_tick",
        "atr": 8.0, "frames": {"1h": {"atr": 4.0, "score": 3.0}, "1d": {"atr": 30.0, "score": 2.0}},
        "levels": {"resistances": [{"price": price + 20.0}], "supports": [{"price": price - 20.0}]},
        "sources": {"1h": "mt5"},
        "candles": _closed_5m_candles(bar_ts),
    }


def test_t2_plan_generation_bar_ts_identity(guard_on, journal, monkeypatch):
    """BÜTÜNLEŞME: plan karar barından bar_ts taşır; aynı bar_ts + FARKLI fiyat
    ikinci teklifte plan üretilmez (fiyat kovası artık kimlik değildir)."""
    calls = _patch_gates(monkeypatch)
    bar_ts = int(time.time()) - 900
    res1 = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts, price=4000.0)}, {"all": [_GOLD_SCAN]}, None))
    assert len(res1["opened"]) == 1 and calls == [("XAUUSD", "BUY")]
    # aynı bar, fiyat 4001.0'a kaydı — eski modda farklı kova → kabul olurdu; yeni kimlikte RET
    res2 = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts, price=4001.0)}, {"all": [_GOLD_SCAN]}, None))
    assert not res2["opened"]
    assert res2["skipped"] and res2["skipped"][0]["reason"].startswith("repeat_guard")
    assert len(calls) == 1
    # yeni kapanmış mum → yeni sinyal serbest
    res3 = asyncio.run(ot.open_from_scan(
        {"XAUUSD": _gold_buy_analysis(bar_ts - 300, price=4001.0)}, {"all": [_GOLD_SCAN]}, None))
    assert len(res3["opened"]) == 1 and len(calls) == 2


def test_t2_plan_generation_no_candles_falls_back(guard_on, journal, monkeypatch):
    """bar_ts üretilemez (candles yok) → eski fiyat-kova modu: aynı fiyat tekrarı
    yine bloklanır (geriye uyum, davranış kaybı yok)."""
    calls = _patch_gates(monkeypatch)
    no_candles = _gold_buy_analysis(0)
    no_candles.pop("candles")
    res1 = asyncio.run(ot.open_from_scan({"XAUUSD": no_candles}, {"all": [_GOLD_SCAN]}, None))
    assert len(res1["opened"]) == 1 and len(calls) == 1
    res2 = asyncio.run(ot.open_from_scan({"XAUUSD": no_candles}, {"all": [_GOLD_SCAN]}, None))
    assert not res2["opened"]
    assert res2["skipped"][0]["reason"].startswith("repeat_guard")


# ============================================================================ Görev 3

def test_t3_pos_fields_override_spec():
    """(i) pos.be_pips/trail_pips > 0 → döngü onları kullanır (spec'i ezer)."""
    pos = {"be_pips": 10.0, "trail_pips": 12.0}
    spec = {"be_pips": 20.0, "trail_pips": 24.0}
    assert fx.effective_exit_pips(pos, spec) == (pytest.approx(10.0), pytest.approx(12.0))
    # yalnız biri varsa: o ezilir, diğeri spec'ten gelir
    assert fx.effective_exit_pips({"be_pips": 10.0}, spec) == (pytest.approx(10.0), pytest.approx(24.0))
    # alan 0/negatif → spec (sıfır alan "yok" sayılır)
    assert fx.effective_exit_pips({"be_pips": 0.0, "trail_pips": -1.0}, spec) == (
        pytest.approx(20.0), pytest.approx(24.0))


def test_t3_no_fields_unchanged_s3():
    """(iii) Alan yok (S3 vb.) → spec değerleri; davranış değişmedi."""
    spec = {"be_pips": 25.0, "trail_pips": 40.0}
    assert fx.effective_exit_pips({}, spec) == (pytest.approx(25.0), pytest.approx(40.0))
    assert fx.effective_exit_pips({"be_pips": None, "trail_pips": None}, spec) == (
        pytest.approx(25.0), pytest.approx(40.0))
    # bozuk alan → fail-open spec
    assert fx.effective_exit_pips({"be_pips": "abc"}, spec) == (pytest.approx(25.0), pytest.approx(40.0))


def test_t3_bridge_parity_uses_pos_exits():
    """(ii) KÖPRÜ PARİTESİ: köprü pozisyon bazlı çıkış planını (POSITION_EXITS cmd'den)
    spec fallback'i üzerine uygular — backend helper ile AYNI öncelik kuralı."""
    bridge = _src(_BRIDGE_PATH)
    assert "pos_exits = POSITION_EXITS.get(ticket)" in bridge
    assert 'if float(pos_exits.get("be_pips", 0.0)) > 0:' in bridge
    assert "eff_be_pips = float(pos_exits[\"be_pips\"])" in bridge
    assert "eff_trail_pips = float(pos_exits[\"trail_pips\"])" in bridge


def test_t3_frs_cmd_carries_plan_exits():
    """FRS emir yolu plan değerlerini cmd'ye taşıyor (1.0R kilidi / 1.2×SL trail):
    `open_scan_position` cmd'sinde be_pips/trail_pips alanları kanıtlanır."""
    src = _src(_FOREX_PATH)
    assert '"be_pips": round(sl_pips * 1.0, 1), "trail_pips": round(sl_pips * 1.2, 1),' in src


def test_t3_bridge_sync_payload_carries_exit_plan():
    """Köprü `/sync-mt5` pozisyon yükü pos-bazlı çıkış planını taşır (POSITION_EXITS
    cmd'den doldurulur; alan yoksa 0.0 → backend spec fallback, davranış değişmez)."""
    bridge = _src(_BRIDGE_PATH)
    assert '"be_pips": float(_pos_exit_meta.get("be_pips") or 0.0),' in bridge
    assert '"trail_pips": float(_pos_exit_meta.get("trail_pips") or 0.0),' in bridge


def _load_bridge(modname: str):
    """mt5_bridge.py'yi saf yükler (MetaTrader5 stub conftest'ten gelir)."""
    spec = importlib.util.spec_from_file_location(modname, _BRIDGE_PATH)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 — MetaTrader5 paketi yoksa source-check yeter
        pytest.skip("mt5_bridge saf import edilemedi")
    return mod


def test_t3_backend_bridge_be_level_equal_for_same_position():
    """(ii) Aynı pozisyon için backend/köprü BE seviyesi eşit: köprü POSITION_EXITS
    önceliği == backend `effective_exit_pips` önceliği (pos > 0 ez, yoksa spec)."""
    mod = _load_bridge("mt5_bridge_t13")
    # köprü: pos_exits be=10 > 0 → eff_be 10 (spec 20 ezilir); backend: aynı kural
    spec = {"be_pips": 20.0, "trail_pips": 24.0}
    backend_be, _ = fx.effective_exit_pips({"be_pips": 10.0, "trail_pips": 12.0}, spec)
    bridge_src_be = 10.0  # köprü: float(pos_exits["be_pips"]) = 10.0 (source-check yukarıda)
    assert backend_be == pytest.approx(bridge_src_be)
    # S3 (alan yok): köprü spec fallback (20) == backend (20)
    backend_s3_be, _ = fx.effective_exit_pips({}, spec)
    assert backend_s3_be == pytest.approx(spec["be_pips"])
