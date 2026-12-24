"""COZUMLER8 — Gemini Hydrogen Regresyon ve Kök Neden Doğrulama Testleri (t29).

Görev: Hesap değişiminde son güncellenen veya yeni yazılan bilet kayıtlarının
(_AccountScopedTicketDict ile) yazıldığı anda aktif hesap/sunucu kimliğine bağlanması
ve hesap/sunucu değişiminde sızıntısız temizlenmesi.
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
    spec = importlib.util.spec_from_file_location("mt5_bridge_t29_test", str(bridge_path))
    mod = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", SimpleNamespace(write=lambda *a, **kw: None, flush=lambda: None))
        spec.loader.exec_module(mod)
    return mod, broker


def test_codex_counterexample_memory_isolation_on_post_check_updates(tmp_path, monkeypatch):
    """ANTIGRAVITY_GEMINI_8.md Codex karşı örneği (Bellek kontrolü):
    A'da son kimlik kontrolünden sonra değiştirilen/yeni yazılan bilet durumları
    B hesabına geçildiğinde B'nin belleğine sızmamalı; B'nin #99 kaydı korunmalıdır.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch, SimpleNamespace(login=555001, server="Srv1")
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br.POSITION_MFE_PIPS[42] = 1.2
    assert br.save_exit_profiles() is True
    br._ensure_active_account_context()

    # Son kimlik kontrolünden SONRA A'nın bilet durumunu değiştir
    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"done": True}

    # Hesap B'ye geç (arada bellek temizleme veya fazladan sahiplik taraması YOK)
    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br.POSITION_EXITS[99] = {"be_pips": 20}
    assert br.save_exit_profiles() is True

    assert 42 not in br.POSITION_MFE_PIPS
    assert 42 not in br.POSITION_PROTECTION_MAP
    assert 42 not in br.PARTIAL_TP_MAP
    assert 42 not in br.POSITION_EXITS
    assert br.POSITION_EXITS[99]["be_pips"] == 20


def test_codex_counterexample_disk_isolation_on_reload(tmp_path, monkeypatch):
    """ANTIGRAVITY_GEMINI_8.md Codex karşı örneği (Disk kontrolü - ayrı):
    B için diskten yeniden yüklemede yalnız 99 gelmeli, 42 gelmemelidir.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch, SimpleNamespace(login=555001, server="Srv1")
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br.POSITION_MFE_PIPS[42] = 1.2
    assert br.save_exit_profiles() is True
    br._ensure_active_account_context()

    br.POSITION_MFE_PIPS[42] = 28.5
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"done": True}

    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br.POSITION_EXITS[99] = {"be_pips": 20}
    assert br.save_exit_profiles() is True

    br.POSITION_EXITS.clear()
    loaded = br.load_exit_profiles({42, 99})
    assert loaded == 1
    assert 42 not in br.POSITION_EXITS
    assert br.POSITION_EXITS[99]["be_pips"] == 20


def test_inplace_dict_and_list_mutations_do_not_leak_across_accounts(tmp_path, monkeypatch):
    """Yerinde güncellenen dict/list değerleri (POSITION_EXITS[42]['be_pips'] = 15,
    PARTIAL_TP_MAP[42]['done'] = True, POSITION_VELOCITY_HISTORY[42].append(...))
    ilk yazıldığı hesabın sahipliğini korur ve hesap değişiminde sızmaz.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch, SimpleNamespace(login=555001, server="Srv1")
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br.PARTIAL_TP_MAP[42] = {"target_pips": 12.0, "done": False}
    br.POSITION_VELOCITY_HISTORY[42] = [1.0]
    br.POSITION_ENTRY_ATR_PIPS[42] = 8.5
    assert br.save_exit_profiles() is True

    # Son kontrolden sonra yerinde (in-place) mutasyonlar
    br.POSITION_EXITS[42]["be_pips"] = 15
    br.PARTIAL_TP_MAP[42]["done"] = True
    br.POSITION_VELOCITY_HISTORY[42].append(2.5)
    br.POSITION_ENTRY_ATR_PIPS.update({42: 9.1})

    # Hesap B'ye geç
    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br.POSITION_EXITS[99] = {"be_pips": 25}
    assert br.save_exit_profiles() is True

    assert 42 not in br.POSITION_EXITS
    assert 42 not in br.PARTIAL_TP_MAP
    assert 42 not in br.POSITION_VELOCITY_HISTORY
    assert 42 not in br.POSITION_ENTRY_ATR_PIPS
    assert br.POSITION_EXITS[99]["be_pips"] == 25


def test_account_b_new_ticket_and_same_ticket_42_preserved_and_isolated(tmp_path, monkeypatch):
    """B'nin ilk yeni kaydı (99) ve B'de aynı 42 numarasıyla yeni yazılan kayıt
    korunur; A ve B aynı bilet numarasını (42) kullanırken bellek ve diskte tam
    izolasyon sağlanır.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch, SimpleNamespace(login=555001, server="Srv1")
    )
    br.POSITION_EXITS[42] = {"be_pips": 10}
    br.POSITION_MFE_PIPS[42] = 19.4
    br.POSITION_PROTECTION_MAP[42] = "TRAILING"
    br.PARTIAL_TP_MAP[42] = {"target_pips": 10.0, "done": True}
    br.POSITION_ENTRY_ATR_PIPS[42] = 7.0
    br.POSITION_VELOCITY_HISTORY[42] = [0.8, 1.4]
    assert br.save_exit_profiles() is True

    # Hesap B'ye geç ve hem 99 hem de kendi 42 biletini yaz
    broker.account_info.return_value = SimpleNamespace(login=555002, server="Srv1")
    br.POSITION_EXITS[99] = {"be_pips": 20}
    br.POSITION_EXITS[42] = {"be_pips": 33}
    br.POSITION_MFE_PIPS[42] = 4.2
    br.POSITION_PROTECTION_MAP[42] = "BREAKEVEN"
    assert br.save_exit_profiles() is True

    # B'nin kayıtları korunmalı, A'nın sızıntısı olmamalı
    assert br.POSITION_EXITS[99]["be_pips"] == 20
    assert br.POSITION_EXITS[42]["be_pips"] == 33
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(4.2)
    assert br.POSITION_PROTECTION_MAP[42] == "BREAKEVEN"
    assert 42 not in br.PARTIAL_TP_MAP
    assert 42 not in br.POSITION_ENTRY_ATR_PIPS
    assert 42 not in br.POSITION_VELOCITY_HISTORY

    # Disk izolasyonu: A'ya dönünce A'nın 42'si (be_pips=10), B'de B'nin 42 ve 99'u yüklenmeli
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42, 99}) == 2
    assert br.POSITION_EXITS[42]["be_pips"] == 33
    assert br.POSITION_EXITS[99]["be_pips"] == 20

    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv1")
    br.POSITION_EXITS.clear()
    assert br.load_exit_profiles({42, 99}) == 1
    assert br.POSITION_EXITS[42]["be_pips"] == 10
    assert 99 not in br.POSITION_EXITS


def test_a_to_none_to_a_and_a_to_b_to_a_and_same_login_different_server(tmp_path, monkeypatch):
    """A -> None -> A, A -> B -> A ve aynı login farklı sunucu (Srv1 vs Srv2) tam izoledir."""
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch, SimpleNamespace(login=555001, server="Srv1")
    )
    br.POSITION_EXITS[42] = {"be_pips": 11}
    br.POSITION_MFE_PIPS[42] = 15.0
    assert br.save_exit_profiles() is True

    # A -> None -> A: bağlantı kesintisi A'nın planlarını ve sahipliğini bozmaz
    broker.account_info.return_value = None
    assert br._ensure_active_account_context() == ("", "", "", False)
    assert br.save_exit_profiles() is False
    assert br.POSITION_EXITS[42]["be_pips"] == 11
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(15.0)

    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv1")
    br._ensure_active_account_context()
    assert br.POSITION_EXITS[42]["be_pips"] == 11
    assert br.POSITION_MFE_PIPS[42] == pytest.approx(15.0)

    # A -> B (aynı login, farklı sunucu Srv2) -> A
    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv2")
    br.POSITION_EXITS[77] = {"be_pips": 22}
    assert br.save_exit_profiles() is True
    assert 42 not in br.POSITION_EXITS
    assert 42 not in br.POSITION_MFE_PIPS
    assert br.POSITION_EXITS[77]["be_pips"] == 22

    # Srv1'e (A) geri dön: Srv2'nin #77'si temizlenmeli, Srv1'in #42'si diskten yüklenebilmeli
    broker.account_info.return_value = SimpleNamespace(login=555001, server="Srv1")
    br._ensure_active_account_context()
    assert 77 not in br.POSITION_EXITS
    assert br.load_exit_profiles({42, 77}) == 1
    assert br.POSITION_EXITS[42]["be_pips"] == 11
    assert 77 not in br.POSITION_EXITS


def test_scoped_dict_mutation_methods_leave_no_stale_owners(tmp_path, monkeypatch):
    """_AccountScopedTicketDict update, setdefault, pop, popitem, del ve clear işlemleri
    stale sahiplik kalıntısı bırakmaz.
    """
    prof_file = tmp_path / "exit_profiles.json"
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(prof_file))

    br, broker = _load_bridge_with_mock_mt5(
        monkeypatch, SimpleNamespace(login=555001, server="Srv1")
    )
    m = br.POSITION_MFE_PIPS
    m.setdefault(10, 1.5)
    m.update({20: 2.5, 30: 3.5})
    assert m.owner_of(10) != ""
    assert m.owner_of(20) == m.owner_of(10)

    del m[10]
    assert m.owner_of(10) == ""
    assert m.pop(20) == 2.5
    assert m.owner_of(20) == ""
    k, _v = m.popitem()
    assert k == 30
    assert m.owner_of(30) == ""

    m[40] = 4.5
    assert m.owner_of(40) != ""
    m.clear()
    assert m._owners == {}

