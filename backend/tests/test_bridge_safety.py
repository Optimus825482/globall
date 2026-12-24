import importlib.util
from pathlib import Path
import sqlite3
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    broker = ModuleType("MetaTrader5")
    broker.account_info = Mock(return_value=SimpleNamespace(login=7, currency="USD", margin_mode=2))
    broker.order_send = Mock()
    broker.TRADE_RETCODE_DONE = 10009
    for timeframe in ('M1', 'M3', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1'):
        setattr(broker, f'TIMEFRAME_{timeframe}', 0)
    monkeypatch.setitem(sys.modules, "MetaTrader5", broker)
    # t20 P1 Görev 3: çıkış planı kalıcılığı testte repo outputs'a yazmasın (hermetik).
    monkeypatch.setenv("MT5_EXIT_PROFILES_PATH", str(tmp_path / "exit_profiles.json"))
    # The standalone Windows bridge adjusts console encoding during import.
    with monkeypatch.context() as patches:
        patches.setattr(sys, "stdout", SimpleNamespace())
        spec = importlib.util.spec_from_file_location(
            "mt5_bridge_safety", Path(__file__).resolve().parents[2] / "scripts" / "mt5_bridge.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.COMMAND_JOURNAL = tmp_path / "commands.db"
    return module


@pytest.fixture
def opening():
    return {
        "id": str(uuid4()), "action": "OPEN_ORDER", "origin": "auto",
        "account_login": "7", "expires_at": time.time() + 60, "generation": "current",
        "symbol": "EURUSD", "direction": "BUY", "lots": 0.10,
        "risk_budget_usd": 12.0, "sl_pips": 4.0,  # spread vetosu min 3x ister (2026-12-24); SL yine min_stop_dist ile 1.0988'e çakılır
    }


@pytest.fixture
def settings():
    return {"auto_trade": True, "generation": "current", "positions_valid": True}


@pytest.fixture
def market(bridge, monkeypatch):
    broker = bridge.mt5
    monkeypatch.setattr(bridge, "resolve_mt5_symbol", lambda symbol: symbol)
    monkeypatch.setattr(bridge, "get_symbol_trading_specs", lambda *args, **kwargs: {"pip_size": 0.0001})
    broker.symbol_select = Mock(return_value=True)
    broker.symbol_info = Mock(return_value=SimpleNamespace(
        volume_min=0.001, volume_step=0.001, volume_max=10.0, filling_mode=2,
        digits=5, point=0.00001, trade_stops_level=120,
    ))
    broker.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=1.1, ask=1.1001))
    broker.positions_get = Mock(return_value=())
    broker.order_calc_profit = Mock(side_effect=lambda *args: -130 * args[2])
    broker.last_error = Mock(return_value="timeout")
    for name in ("ORDER_TYPE_BUY", "ORDER_TYPE_SELL", "ORDER_FILLING_IOC",
                 "TRADE_ACTION_DEAL", "ORDER_TIME_GTC", "POSITION_TYPE_BUY"):
        setattr(broker, name, 0)
    return broker


@pytest.mark.parametrize("retcode, status", [(None, "unknown"), (10016, "rejected")])
def test_open_sends_protected_order_once_on_timeout_and_invalid_stop(bridge, market, opening, settings, retcode, status):
    market.order_send.return_value = None if retcode is None else SimpleNamespace(retcode=retcode, comment="reject")
    result = bridge.execute_command(opening, settings)
    assert result["status"] == status
    assert bridge.execute_command(opening, settings) == result
    market.order_send.assert_called_once()
    request = market.order_send.call_args.args[0]
    assert request["sl"] == pytest.approx(1.0988)
    assert request["volume"] == pytest.approx(0.10)


@pytest.mark.parametrize("changes", [{"account_login": "8"}, {"generation": "old"}, {"expires_at": 0}])
def test_stale_open_cannot_send(bridge, opening, settings, changes):
    assert bridge.execute_command({**opening, **changes}, settings)["status"] == "rejected"
    bridge.mt5.order_send.assert_not_called()


@pytest.mark.parametrize("field", ["auto_trade", "positions_valid"])
def test_open_rejects_missing_permission_or_snapshot(bridge, opening, settings, field):
    assert bridge.execute_command(opening, {**settings, field: False})["status"] == "rejected"
    bridge.mt5.order_send.assert_not_called()


@pytest.mark.parametrize("protected", [True, False])
def test_partial_fill_checks_exact_position_and_stop(bridge, market, opening, settings, protected):
    old = SimpleNamespace(ticket=1, identifier=10, volume=0.04, sl=1.0988, magic=bridge.BRIDGE_MAGIC)
    new = SimpleNamespace(ticket=2, identifier=20, volume=0.04,
                          sl=1.0988 if protected else 0.0, magic=bridge.BRIDGE_MAGIC)
    market.positions_get.side_effect = [(), (old, new)]
    market.history_deals_get = Mock(return_value=(SimpleNamespace(ticket=31, order=30, position_id=20),))
    market.order_send.return_value = SimpleNamespace(retcode=10010, order=30, deal=31, volume=0.04)
    result = bridge.execute_command(opening, settings)
    market.history_deals_get.assert_called_once_with(ticket=31)
    assert result["status"] == ("partial" if protected else "unknown")
    assert result["ticket"] == 2
    assert result["filled_volume"] == 0.04
    assert result["remaining_volume"] == pytest.approx(0.06)


def test_unfinished_journal_record_never_resends(bridge, opening, settings):
    with sqlite3.connect(bridge.COMMAND_JOURNAL) as db:
        db.execute("CREATE TABLE commands (id TEXT PRIMARY KEY, result TEXT)")
        db.execute("INSERT INTO commands VALUES (?, NULL)", (opening["id"],))
    assert bridge.execute_command(opening, settings)["status"] == "unknown"
    bridge.mt5.order_send.assert_not_called()


@pytest.mark.parametrize("remaining_count", [0, 1, 2, None])
def test_close_all_verifies_remaining_positions(bridge, monkeypatch, remaining_count):
    positions = [SimpleNamespace(ticket=i, volume=0.10) for i in range(1, 3)]
    remaining = None if remaining_count is None else positions[:remaining_count]
    bridge.mt5.positions_get = Mock(side_effect=[positions, remaining])
    close = Mock(return_value={"success": True})
    monkeypatch.setattr(bridge, "execute_close_order", close)
    result = bridge.execute_close_all({"origin": "manual"})
    assert result["success"] == (remaining_count == 0)
    assert result["status"] == ("unknown" if remaining is None else "partial" if remaining else "filled")
    assert close.call_count == 2


def test_automatic_exits_skip_manual_and_preserve_state_on_read_error(bridge):
    manual = SimpleNamespace(ticket=1, magic=0)
    owned = SimpleNamespace(ticket=2, symbol="EURUSD", magic=bridge.BRIDGE_MAGIC)
    bridge.mt5.positions_get = Mock(side_effect=[(manual,), (manual,), (manual,), None, (manual, owned)])
    assert not bridge.execute_close_order({"ticket": 1})["success"]
    assert not bridge.execute_close_partial({"ticket": 1, "volume": 0.01})["success"]
    assert not bridge.execute_modify_sltp({"ticket": 1, "sl": 1.1})["success"]
    bridge.POSITION_PROTECTION_MAP[2] = "TRAILING"
    bridge.mt5.symbol_info = Mock(return_value=None)
    bridge.check_and_apply_dynamic_exits(10, 16)
    assert bridge.POSITION_PROTECTION_MAP == {2: "TRAILING"}
    bridge.check_and_apply_dynamic_exits(10, 16)
    bridge.mt5.symbol_info.assert_called_once()
    bridge.mt5.order_send.assert_not_called()




def test_minimum_lot_above_budget_still_sends_order(bridge, market, opening, settings):
    """Broker minimum lotu bütçeyi aşsa bile emir reddedilmez; aşım raporlanır."""
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    result = bridge.execute_command({**opening, "risk_budget_usd": 0.01}, settings)
    market.order_send.assert_called_once()
    assert market.order_send.call_args.args[0]["volume"] == pytest.approx(0.10)
    assert result["risk_over_budget"] is True
    assert result["actual_risk_usd"] == pytest.approx(13.0)
    assert result["risk_budget_usd"] == pytest.approx(0.01)
    assert result["status"] == "rejected"      # broker reddi; köprü kapısı değil


# ── 2026-12-24 US2000/UK100 olayı savunmaları ────────────────────────────────

def _index_market(bridge, market, monkeypatch, *, bid, ask, volume_min=0.001, volume_step=0.001):
    """2 basamaklı endeks (US2000 gibi) mock'u: point 0.01, pip_size 1.0."""
    monkeypatch.setattr(bridge, "get_symbol_trading_specs", lambda *a, **k: {"pip_size": 1.0})
    market.symbol_info = Mock(return_value=SimpleNamespace(
        volume_min=volume_min, volume_step=volume_step, volume_max=10.0, filling_mode=2,
        digits=2, point=0.01, trade_stops_level=0,
    ))
    market.symbol_info_tick = Mock(return_value=SimpleNamespace(bid=bid, ask=ask))


def test_spread_too_narrow_sl_is_rejected(bridge, market, monkeypatch, opening, settings):
    """SL, spread'in 3 katından darsa emir GÖNDERİLMEZ (sessiz genişletme yok)."""
    _index_market(bridge, market, monkeypatch, bid=18000.0, ask=18001.2)   # spread 1.2 puan → min 3.6
    cmd = {**opening, "id": str(uuid4()), "symbol": "US2000", "sl_pips": 0.5, "tp_pips": 10.0}
    result = bridge.execute_command(cmd, settings)
    assert result["success"] is False
    assert "SL spread'e göre çok dar" in result["error"]
    assert "min 3x" in result["error"]
    market.order_send.assert_not_called()


def test_spread_adequate_sl_passes_and_keeps_requested_distance(bridge, market, monkeypatch, opening, settings):
    """spread 1.0 puan → min 3.0; SL 3.3 puan geçer ve istenen mesafeyle gönderilir."""
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    _index_market(bridge, market, monkeypatch, bid=18000.0, ask=18001.0)
    cmd = {**opening, "id": str(uuid4()), "symbol": "US2000", "sl_pips": 3.3, "tp_pips": 10.0}
    result = bridge.execute_command(cmd, settings)
    market.order_send.assert_called_once()
    request = market.order_send.call_args.args[0]
    assert request["sl"] == pytest.approx(17996.70)   # bid - 3.3 puan
    assert request["tp"] == pytest.approx(18011.00)   # ask + 10.0 puan
    assert result["status"] == "rejected"             # broker reddi; köprü kapısı değil


def test_spread_too_narrow_tp_is_rejected(bridge, market, monkeypatch, opening, settings):
    _index_market(bridge, market, monkeypatch, bid=18000.0, ask=18001.0)   # spread 1.0 puan → min 3.0
    cmd = {**opening, "id": str(uuid4()), "symbol": "US2000", "sl_pips": 10.0, "tp_pips": 0.5}
    result = bridge.execute_command(cmd, settings)
    assert result["success"] is False
    assert "TP spread'e göre çok dar" in result["error"]
    market.order_send.assert_not_called()


def test_requested_lot_below_broker_minimum_is_rejected_not_rounded_up(bridge, market, monkeypatch, opening, settings):
    """US2000 olayı: motor 0.3 lot istedi, köprü 1.0'a yuvarladı → risk 3x aştı. Artık reddedilir."""
    _index_market(bridge, market, monkeypatch, bid=18000.0, ask=18000.05, volume_min=1.0, volume_step=1.0)
    low = {**opening, "id": str(uuid4()), "symbol": "US2000", "sl_pips": 24.0, "tp_pips": 45.0, "lots": 0.30}
    result = bridge.execute_command(low, settings)
    assert result["success"] is False
    assert "istenen lot broker minimumunun altında" in result["error"]
    assert "istenen=0.3" in result["error"] and "min=1.0" in result["error"]
    market.order_send.assert_not_called()

    ok = {**opening, "id": str(uuid4()), "symbol": "US2000", "sl_pips": 24.0, "tp_pips": 45.0, "lots": 1.00}
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="broker reject")
    result_ok = bridge.execute_command(ok, settings)
    market.order_send.assert_called_once()
    assert market.order_send.call_args.args[0]["volume"] == pytest.approx(1.00)
    assert result_ok["status"] == "rejected"           # broker reddi; köprü kapısı değil


def test_opposite_position_prevents_open_without_implicitly_closing(bridge, market, opening, settings):
    market.positions_get.return_value = (SimpleNamespace(symbol="EURUSD", type=1, magic=0),)
    assert bridge.execute_command(opening, settings)["status"] == "rejected"
    market.order_send.assert_not_called()


def test_close_all_does_not_treat_failed_read_as_flat(bridge):
    bridge.mt5.positions_get = Mock(return_value=None)
    result = bridge.execute_close_all({"origin": "manual"})
    assert result["status"] == "unknown"
    assert result["success"] is False
    bridge.mt5.order_send.assert_not_called()


def test_backend_bridge_lost_response_one_broker_attempt(bridge, market, monkeypatch, tmp_path, opening):
    import asyncio
    from unittest.mock import AsyncMock
    from app.routers import forex as fx
    from app.mt5_outbox import Outbox

    account = {"login": 7, "server": "Test-Demo"}
    market.account_info.return_value.server = account["server"]
    market.order_send.return_value = SimpleNamespace(retcode=10016, comment="stop rejected")
    db = Outbox(tmp_path / "backend.sqlite")
    monkeypatch.setattr(fx, "_OUTBOX", db)
    monkeypatch.setattr(fx, "_MT5_STATE", dict(fx._MT5_STATE, account=account, positions_valid=True,
                        auto_trade=True, emergency=False, generation="run", pending_commands=[]))
    monkeypatch.setattr(fx, "_AUTO_SETTINGS", fx.ForexAutoPaperSettings())
    monkeypatch.setattr(fx, "_mt5_sync_authorized", lambda _: True)
    monkeypatch.setattr(fx, "_broadcast_fx_state", AsyncMock())
    monkeypatch.setattr(fx, "_log_auto_decision", lambda *a, **k: None)
    monkeypatch.setattr(fx, "_OPEN_FAIL_STATE", {})
    monkeypatch.setattr(fx, "_LAST_SYMBOL_ENTRY_TIME", {})
    fx._enqueue_mt5(opening)
    def sync(results):
        req = fx.MT5SyncRequest(account=account, protocol_version=2, command_results=results)
        return asyncio.run(fx.sync_mt5_bridge(req))

    for _ in range(2):
        response = sync([])
        command, = response["commands"]
        result = bridge.execute_command(command, dict(response, positions_valid=True))
        assert result["status"] == "rejected"
    market.order_send.assert_called_once()
    bridge.record_command_result(command, result)
    assert not sync(bridge._COMMAND_RESULTS)["commands"]
    assert not db.load()
    db.close()


@pytest.mark.parametrize("lookup", ["deal", "order", "mismatched"])
def test_position_reconciliation_matches_both_ids(bridge, market, monkeypatch, lookup):
    monkeypatch.setattr(bridge.time, "sleep", lambda _: None)
    fill = SimpleNamespace(deal=31, order=30)
    position = SimpleNamespace(ticket=111, identifier=20)
    market.positions_get.return_value = (position,)
    def history(*, ticket):
        if ticket != (30 if lookup == "order" else 31):
            return None
        return (SimpleNamespace(ticket=31, order=99 if lookup == "mismatched" else 30, position_id=20),)
    market.history_deals_get = history
    assert bridge._filled_position(fill, "EURUSD") is (None if lookup == "mismatched" else position)


def test_entry_charges_split_across_partial_exits_without_double_count(bridge):
    bridge.mt5.DEAL_ENTRY_IN, bridge.mt5.DEAL_ENTRY_OUT = 0, 1
    def deal(t, entry, vol, commission, fee=0, pid=11):
        return SimpleNamespace(ticket=t, position_id=pid, entry=entry, volume=vol,
                               commission=commission, fee=fee, time_msc=t)
    history = [
        deal(1, 0, .01, -.04), deal(2, 0, .02, -.07, -.01),
        deal(3, 1, .01, -.04), deal(4, 1, .02, -.07, -.01),
        deal(5, 1, .01, -.04, pid=12),
    ]
    assert bridge._exit_charges(history) == {3: -.08, 4: -.16, 5: -.04}


def test_charges_rounding_remainder_and_later_addition(bridge):
    bridge.mt5.DEAL_ENTRY_IN, bridge.mt5.DEAL_ENTRY_OUT = 0, 1
    rows = [SimpleNamespace(ticket=i, position_id=10, entry=e, volume=v, commission=c, time_msc=i)
            for i, (e,v,c) in enumerate([(0,.03,-.1),(1,.01,0),(0,.01,-.04),(1,.03,0)])]
    assert bridge._exit_charges(rows[::-1]) == {1: -.03, 3: -.11}
