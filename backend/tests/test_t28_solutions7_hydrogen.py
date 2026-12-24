"""COZUMLER7 — Gemini Hydrogen Regresyon ve Kapsamlı Doğrulama Testleri (t28).

Görev 2: `scripts/mt5_bridge.py` — Çalışan köprüde hesap ve sunucu kimliğine
  göre bellek-içi tüm bilet bazlı durum haritaları (POSITION_EXITS,
  POSITION_MFE_PIPS, POSITION_PROTECTION_MAP, PARTIAL_TP_MAP,
  POSITION_ENTRY_ATR_PIPS, POSITION_VELOCITY_HISTORY) ve disk izolasyonu.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

_ROOT_DIR = Path(__file__).resolve().parents[2]


def _load_bridge_with_mock_mt5(monkeypatch, account_obj=None, positions=None):
    """`scripts/mt5_bridge.py` modülünü sahte MetaTrader5 adaptörüyle izole yükler."""
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=account_obj)
    broker.positions_get = Mock(return_value=positions if positions is not None else [])
    broker.symbol_info = Mock(return_value=None)
    broker.symbol_info_tick = Mock(return_value=None)
    broker.history_deals_get = Mock(return_value=[])
    broker.copy_rates_from_pos = Mock(return_value=None)
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    broker.POSITION_TYPE_BUY = 0
    broker.POSITION_TYPE_SELL = 1
    broker.DEAL_ENTRY_IN = 0
    broker.DEAL_ENTRY_OUT = 1
    broker.DEAL_TYPE_BUY = 0
    broker.DEAL_TYPE_SELL = 1
    for tf in ("M1", "M3", "M5", "M15", "M30", "H1", "H4", "D1"):
        setattr(broker, f"TIMEFRAME_{tf}", 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)

    bridge_path = _ROOT_DIR / "scripts" / "mt5_bridge.py"
    spec = importlib.util.spec_from_file_location("mt5_bridge_t28_test", str(bridge_path))
    mod = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", SimpleNamespace(write=lambda *a, **kw: None, flush=lambda: None))
        spec.loader.exec_module(mod)
    return mod, broker


def test_codex_counterexample_in_memory_leak_on_account_switch(tmp_path, monkeypatch):
    """ZORUNLU KARŞI ÖRNEK (Görev 1):
    - A hesabında bilet 42 için be_pips=10 kaydet.
    - Süreci yeniden başlatmadan ve POSITION_EXITS'i elle temizlemeden B hesabına geç.
    - B'de bilet 99 için be_pips=20 ekle ve kaydet.
    - Belleği temizleyip B altında {42, 99} yükle.
    - Beklenen: YALNIZ 99 yüklenmeli, B'deki 42 numaralı bilet A'nın ayarlarını almamalı!
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=100042, server="BrokerA-Live"),
    )
    br.POSITION_EXITS.clear()
    br.POSITION_EXITS[42] = {"be_pips": 10.0}
    assert br.save_exit_profiles() is True

    # Süreci yeniden başlatmadan ve POSITION_EXITS'i elle temizlemeden B hesabına geç
    broker.account_info.return_value = SimpleNamespace(login=200099, server="BrokerA-Live")
    br.POSITION_EXITS[99] = {"be_pips": 20.0}
    assert br.save_exit_profiles() is True

    # Belleği temizle ve B altında {42, 99} yükle
    br.POSITION_EXITS.clear()
    loaded = br.load_exit_profiles({42, 99})
    assert loaded == 1, f"Yalnız 99 yüklenmeliydi, {loaded} kayıt yüklendi: {br.POSITION_EXITS}"
    assert 42 not in br.POSITION_EXITS, "A hesabının #42 profili B hesabına sızdı!"
    assert br.POSITION_EXITS[99]["be_pips"] == pytest.approx(20.0)


def test_all_ticket_state_maps_isolated_in_memory_and_disk_on_switch(tmp_path, monkeypatch):
    """POSITION_EXITS, POSITION_MFE_PIPS, POSITION_PROTECTION_MAP, PARTIAL_TP_MAP,
    POSITION_ENTRY_ATR_PIPS ve POSITION_VELOCITY_HISTORY hesap geçişinde bellek + disk
    düzeyinde izole edilir.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=100042, server="BrokerA-Live"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 15.0}
    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"target_pips": 12.0, "done": True}
    br.POSITION_ENTRY_ATR_PIPS[42] = 9.2
    br.POSITION_VELOCITY_HISTORY[42] = [1.2, 2.3]
    assert br.save_exit_profiles() is True

    # B hesabına geç, elle temizlik yapmadan yeni bilet #99 ekle ve kaydet
    broker.account_info.return_value = SimpleNamespace(login=200099, server="BrokerA-Live")
    br.POSITION_EXITS[99] = {"be_pips": 20.0, "trail_pips": 25.0}
    br.POSITION_MFE_PIPS[99] = 5.0
    br.POSITION_PROTECTION_MAP[99] = "BREAKEVEN"
    br.PARTIAL_TP_MAP[99] = {"target_pips": 18.0, "done": False}
    br.POSITION_ENTRY_ATR_PIPS[99] = 11.0
    br.POSITION_VELOCITY_HISTORY[99] = [0.5]
    assert br.save_exit_profiles() is True

    # Bellek doğrulaması: A'nın #42 kayıtları tüm haritalardan temizlenmiş olmalı; #99 korunmalı
    for state_map in (
        br.POSITION_EXITS,
        br.POSITION_MFE_PIPS,
        br.POSITION_PROTECTION_MAP,
        br.PARTIAL_TP_MAP,
        br.POSITION_ENTRY_ATR_PIPS,
        br.POSITION_VELOCITY_HISTORY,
    ):
        assert 42 not in state_map
        assert 99 in state_map

    # Disk doğrulaması: aktif B hesabı altında yalnız #99 yazılı olmalı
    disk_data = json.loads(prof_file.read_text(encoding="utf-8"))
    assert "99" in disk_data["exits"]
    assert "42" not in disk_data["exits"]


def test_a_to_none_to_a_preserves_disk_and_memory_plans(tmp_path, monkeypatch):
    """A → kimlik belirsiz (None) → A:
    Kimlik belirsizken dosya ezilmez, başka hesaba profil uygulanmaz,
    doğru hesap A geri geldiğinde planları korunur.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=300042, server="BrokerA-Live"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 16.0}
    br.POSITION_MFE_PIPS[42] = 14.0
    br.POSITION_PROTECTION_MAP[42] = "BREAKEVEN"
    assert br.save_exit_profiles() is True
    raw_before = prof_file.read_text(encoding="utf-8")

    # Kimlik belirsiz (None)
    broker.account_info.return_value = None
    assert br.save_exit_profiles() is False
    assert prof_file.read_text(encoding="utf-8") == raw_before
    assert br.load_exit_profiles({42}) == 0
    assert prof_file.read_text(encoding="utf-8") == raw_before

    # Kimlik belirsizken dynamic exits çalışsa bile A'nın bellekteki planını silmemeli ve emir atmamalı
    broker.positions_get.return_value = []
    br.check_and_apply_dynamic_exits(14.0, 20.0)
    broker.order_send.assert_not_called()
    assert 42 in br.POSITION_EXITS
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(14.0)
    assert br.POSITION_PROTECTION_MAP[42] == "BREAKEVEN"

    # A geri geldiğinde diskteki ve bellekteki planlar korunur
    broker.account_info.return_value = SimpleNamespace(login=300042, server="BrokerA-Live")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42}) == 1
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(10.0)


def test_a_to_b_to_a_no_cross_leak_and_first_profile_preserved(tmp_path, monkeypatch):
    """A → B → A:
    A'nın disk/bellek durumu B tarafından bozulmaz; B'nin #99'u A'ya sızmaz;
    B'de eklenen ilk profil #99 kaybolmaz.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=400042, server="BrokerA-Live"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 15.0}
    assert br.save_exit_profiles() is True

    # B hesabına geç, ilk profil #99 ekle ve kaydet
    broker.account_info.return_value = SimpleNamespace(login=500099, server="BrokerA-Live")
    br.POSITION_EXITS[99] = {"be_pips": 20.0, "trail_pips": 25.0}
    assert br.save_exit_profiles() is True
    assert 99 in br.POSITION_EXITS and 42 not in br.POSITION_EXITS

    # A hesabına geri dön
    broker.account_info.return_value = SimpleNamespace(login=400042, server="BrokerA-Live")
    loaded_a = br.load_exit_profiles({42, 99})
    assert loaded_a == 1
    assert 42 in br.POSITION_EXITS
    assert 99 not in br.POSITION_EXITS
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(10.0)

    # B'ye tekrar geçildiğinde de B'nin #99 profili korunmuş olmalı
    broker.account_info.return_value = SimpleNamespace(login=500099, server="BrokerA-Live")
    loaded_b = br.load_exit_profiles({42, 99})
    assert loaded_b == 1
    assert 99 in br.POSITION_EXITS
    assert 42 not in br.POSITION_EXITS
    assert br.POSITION_EXITS[99]["be_pips"] == pytest.approx(20.0)


def test_same_login_different_server_same_ticket_isolated(tmp_path, monkeypatch):
    """Aynı login (123456), farklı broker sunucusu ('BrokerA-Live' vs 'BrokerB-Demo')
    ve aynı bilet numarası (42): bellek ve diskte tam izolasyon.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=123456, server="BrokerA-Live"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10.0, "trail_pips": 15.0}
    br.POSITION_MFE_PIPS[42] = 22.0
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"target_pips": 12.0, "done": True}
    assert br.save_exit_profiles() is True

    # Aynı login, farklı broker server, aynı bilet #42
    broker.account_info.return_value = SimpleNamespace(login=123456, server="BrokerB-Demo")
    assert br.load_exit_profiles({42}) == 0
    assert 42 not in br.POSITION_EXITS
    assert 42 not in br.POSITION_MFE_PIPS
    assert 42 not in br.POSITION_PROTECTION_MAP
    assert 42 not in br.PARTIAL_TP_MAP

    # BrokerB-Demo altında #42 için kendi profilini yaz
    br.POSITION_EXITS[42] = {"be_pips": 30.0, "trail_pips": 40.0}
    assert br.save_exit_profiles() is True

    # BrokerA-Live'a geri dönünce BrokerA'nın #42 (be=10.0) profili yüklenmeli
    broker.account_info.return_value = SimpleNamespace(login=123456, server="BrokerA-Live")
    assert br.load_exit_profiles({42}) == 1
    assert br.POSITION_EXITS[42]["be_pips"] == pytest.approx(10.0)


def test_dynamic_exits_and_sync_payload_do_not_leak_or_touch_broker_sl_tp(tmp_path, monkeypatch):
    """Dinamik çıkış döngüsü (check_and_apply_dynamic_exits) ve /sync payload'ı
    (sync_with_server) eski hesap profilini sızdırmaz ve broker SL/TP'sine dokunmaz.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(
            login=600042, name="AcctA", server="BrokerA-Live",
            balance=1000.0, equity=1000.0, margin=0.0, margin_free=1000.0,
            leverage=100, currency="USD",
        ),
    )
    # A hesabında #42 için sıkı BE=5.0 ve TRAILING durumu kaydet
    br.POSITION_EXITS[42] = {"be_pips": 5.0, "trail_pips": 8.0}
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.POSITION_MFE_PIPS[42] = 30.0
    assert br.save_exit_profiles() is True

    # B hesabına geç; B'de #42 açık pozisyon (+6 pip kârda: A'nın be=5.0 sızsa BE tetiklerdi)
    broker.account_info.return_value = SimpleNamespace(
        login=700042, name="AcctB", server="BrokerB-Demo",
        balance=2000.0, equity=2000.0, margin=0.0, margin_free=2000.0,
        leverage=100, currency="USD",
    )
    pos42_b = SimpleNamespace(
        ticket=42, symbol="EURUSD", type=0, volume=0.1,
        price_open=1.10000, price_current=1.10060,
        sl=1.09500, tp=1.10500, profit=6.0, time=1700000000,
        magic=br.BRIDGE_MAGIC if hasattr(br, "BRIDGE_MAGIC") else 0,
        comment="SYSB",
    )
    broker.positions_get.return_value = [pos42_b]
    broker.symbol_info.return_value = SimpleNamespace(
        digits=5, point=0.00001, spread=10, trade_tick_size=0.00001,
        bid=1.10060, ask=1.10070,
    )

    # 1) Dinamik çıkış döngüsü: A'nın be=5.0 ve MFE=30.0 profili sızmamalı, broker SL/TP'sine dokunulmamalı
    br.check_and_apply_dynamic_exits(14.0, 20.0)
    broker.order_send.assert_not_called()
    assert 42 not in br.POSITION_EXITS
    assert 42 not in br.POSITION_PROTECTION_MAP
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(6.0)

    # 2) /sync payload üretimi: A'nın be_pips/trail_pips/TRAILING rozeti B'ye sızmamalı
    captured_payloads = []

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=15.0):
        captured_payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp(b'{"commands": [], "settings": {}, "auto_trade": false}')

    monkeypatch.setattr(br.urllib.request, "urlopen", _fake_urlopen)
    ok, _cmds, _settings, err = br.sync_with_server("http://127.0.0.1:9999")
    assert ok is True and err is None
    assert len(captured_payloads) == 1
    pos_payload = captured_payloads[0]["positions"][0]
    assert pos_payload["ticket"] == 42
    assert pos_payload["be_pips"] == pytest.approx(0.0)
    assert pos_payload["trail_pips"] == pytest.approx(0.0)
    assert pos_payload["protection"] == "NORMAL"
    broker.order_send.assert_not_called()
