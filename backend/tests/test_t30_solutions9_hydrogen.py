"""COZUMLER9 — Gemini Hydrogen Regresyon ve Kapsamlı Doğrulama Testleri (t30).

Kök neden: bağlantı kesintisinde (`mt5.account_info() is None`) veya ilk açılışta
(`_ACTIVE_ACCOUNT_HASH == ""`) kimlik belirsizken (`owner == ""`) yazılan bilet
durumlarının sonraki hesaba devredilmemesi, bilinen sağlam profilin üstüne
belirsiz veri yazılmaması ve 6 haritanın tamamının korunması/temizlenmesi.
"""

from __future__ import annotations

import importlib.util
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
    spec = importlib.util.spec_from_file_location("mt5_bridge_t30_test", str(bridge_path))
    mod = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", SimpleNamespace(write=lambda *a, **kw: None, flush=lambda: None))
        spec.loader.exec_module(mod)
    return mod, broker


def test_codex_counterexample_disconnect_writes_do_not_leak_to_account_b(tmp_path, monkeypatch):
    """ZORUNLU KARŞI ÖRNEK:
    A (555001@Srv1) -> bağlantı kesintisi (None) sırasında yazım -> B (555002@Srv1).
    Kesinti sırasında yazılan kayıtlar B hesabına devredilmemeli; 6 haritanın tamamından temizlenmeli.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=555001, server="Srv1"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br.POSITION_MFE_PIPS[42] = 1.2
    assert br.save_exit_profiles() is True
    br._ensure_active_account_context()

    # Bağlantı kesintisi
    broker.account_info.return_value = None

    # Kesinti sırasında yazım
    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"done": True}
    br.POSITION_ENTRY_ATR_PIPS[42] = 9.5
    br.POSITION_VELOCITY_HISTORY[42] = [1.0, 2.0]

    # Hesap B'ye geçiş
    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br._ensure_active_account_context(555002, "Srv1")

    assert 42 not in br.POSITION_MFE_PIPS
    assert 42 not in br.POSITION_PROTECTION_MAP
    assert 42 not in br.PARTIAL_TP_MAP
    assert 42 not in br.POSITION_EXITS
    assert 42 not in br.POSITION_ENTRY_ATR_PIPS
    assert 42 not in br.POSITION_VELOCITY_HISTORY


def test_initial_startup_unknown_identity_writes_not_assigned_to_first_account(tmp_path, monkeypatch):
    """İlk açılışta (_ACTIVE_ACCOUNT_HASH == '') kimlik belirsizken yazılan kayıtlar
    ilk gelen hesaba otomatik atanmamalı ve 6 haritadan temizlenmelidir.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(monkeypatch, account_obj=None)
    assert br._ACTIVE_ACCOUNT_HASH == ""

    # Kimlik belirsizken 6 haritaya yazım
    br.POSITION_EXITS[42] = {"be_pips": 99}
    br.POSITION_MFE_PIPS[42] = 31.4
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"done": True}
    br.POSITION_ENTRY_ATR_PIPS[42] = 11.1
    br.POSITION_VELOCITY_HISTORY[42] = [0.5, 1.5]
    assert br.save_exit_profiles() is False

    # İlk kez hesap A geldiğinde belirsiz kayıtlar devralınmamalı
    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv1")
    br._ensure_active_account_context(555001, "Srv1")

    for state_map in br._TICKET_STATE_MAPS:
        assert 42 not in state_map
    assert br.save_exit_profiles() is True
    data = json.loads(prof_file.read_text(encoding="utf-8"))
    assert data["exits"] == {}


def test_disconnect_write_does_not_corrupt_known_profile_and_a_to_none_to_a_preserves(
    tmp_path, monkeypatch
):
    """Bilinen sağlam profil (POSITION_EXITS[42], POSITION_MFE_PIPS[42], vb.) üstüne
    kimlik belirsizken yazma girişimi sağlam profili ve sahipliği bozmaz;
    A -> None -> A dönüşünde A'nın geçerli planları korunur.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=555001, server="Srv1"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10, "trail_pips": 18}
    br.POSITION_MFE_PIPS[42] = 1.2
    br.POSITION_PROTECTION_MAP[42] = "BREAKEVEN"
    assert br.save_exit_profiles() is True
    hash_a = br._ACTIVE_ACCOUNT_HASH

    # Bağlantı kesintisi sırasında mevcut sağlam kayıtların üstüne yazma girişimi
    broker.account_info.return_value = None
    br.POSITION_EXITS[42] = {"be_pips": 999}
    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    assert br.save_exit_profiles() is False

    # Sahiplik ve sağlam değerler bozulmamış olmalı
    assert br.POSITION_EXITS.owner_of(42) == hash_a
    assert br.POSITION_EXITS[42] == {"be_pips": 10, "trail_pips": 18}
    assert br.POSITION_MFE_PIPS.owner_of(42) == hash_a
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(1.2)
    assert br.POSITION_PROTECTION_MAP.owner_of(42) == hash_a
    assert br.POSITION_PROTECTION_MAP[42] == "BREAKEVEN"

    # A'ya geri dönüş (A -> None -> A): planlar ve disk sağlam kalmalı
    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv1")
    br._ensure_active_account_context()
    assert br.POSITION_EXITS[42] == {"be_pips": 10, "trail_pips": 18}
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(1.2)
    assert br.POSITION_PROTECTION_MAP[42] == "BREAKEVEN"


def test_account_b_new_profile_99_and_disk_preserved_after_disconnect_switch(tmp_path, monkeypatch):
    """A -> None (yazımlar) -> B sonrası B'de yeni oluşturulan #99 profili
    bellekte ve diskte doğru korunur; A'nın #42 diski de bozulmaz.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(login=555001, server="Srv1"),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br.POSITION_MFE_PIPS[42] = 1.2
    assert br.save_exit_profiles() is True

    # Bağlantı kesintisi ve kesinti sırasında yazımlar
    broker.account_info.return_value = None
    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"done": True}
    assert br.save_exit_profiles() is False

    # Hesap B'ye geçiş ve yeni #99 profili oluşturma
    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br._ensure_active_account_context(555002, "Srv1")
    br.POSITION_EXITS[99] = {"be_pips": 22, "trail_pips": 30}
    assert br.save_exit_profiles() is True

    assert 42 not in br.POSITION_EXITS
    assert 42 not in br.POSITION_MFE_PIPS
    assert 42 not in br.POSITION_PROTECTION_MAP
    assert 42 not in br.PARTIAL_TP_MAP
    assert br.POSITION_EXITS[99] == {"be_pips": 22, "trail_pips": 30}

    # Diskten B için yükleme: yalnız #99 gelmeli
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42, 99}) == 1
    assert 42 not in br.POSITION_EXITS
    assert br.POSITION_EXITS[99] == {"be_pips": 22, "trail_pips": 30}

    # A'ya geri dönünce diskten A'nın #42'si yüklenebilmeli
    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv1")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42, 99}) == 1
    assert br.POSITION_EXITS[42] == {"be_pips": 10}
    assert 99 not in br.POSITION_EXITS


def test_sync_with_server_clears_disconnect_writes_on_account_switch(tmp_path, monkeypatch):
    """sync_with_server() akışı üzerinden A -> None (yazımlar) -> B geçişinde
    bağlantı kesintisinde yazılan sahipsiz kayıtlar B'ye devredilmez.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch,
        account_obj=SimpleNamespace(
            login=555001,
            name="AcctA",
            server="Srv1",
            balance=10000.0,
            equity=10000.0,
            margin=0.0,
            margin_free=10000.0,
            leverage=100,
            currency="USD",
        ),
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br._ensure_active_account_context()

    # Kesinti sırasında yazım
    broker.account_info.return_value = None
    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"done": True}

    # B hesabıyla sync_with_server çağrısı (urllib.request.urlopen mock'lu)
    broker.account_info.return_value = SimpleNamespace(
        login=555002,
        name="AcctB",
        server="Srv1",
        balance=5000.0,
        equity=5000.0,
        margin=0.0,
        margin_free=5000.0,
        leverage=100,
        currency="USD",
    )

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"commands": [], "settings": {}}'

    monkeypatch.setattr(br.urllib.request, "urlopen", Mock(return_value=_FakeResp()))
    ok, _cmds, _data, _err = br.sync_with_server("http://127.0.0.1:8000")
    assert ok is True
    for state_map in br._TICKET_STATE_MAPS:
        assert 42 not in state_map
