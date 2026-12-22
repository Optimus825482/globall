import asyncio
from unittest.mock import AsyncMock
import pytest
from app.routers import forex as fx
from app.mt5_outbox import Outbox


@pytest.fixture
def state(monkeypatch, tmp_path):
    box = Outbox(tmp_path / "commands.db")
    monkeypatch.setattr(fx, "_OUTBOX", box)
    monkeypatch.setattr(fx, "_AUTO_SETTINGS", fx.ForexAutoPaperSettings())
    monkeypatch.setattr(fx, "_AUTO_STATE", dict(fx._AUTO_STATE, enabled=True))
    monkeypatch.setattr(fx, "_AUTO_PAPER_TASK", None)
    monkeypatch.setattr(fx, "_mt5_sync_authorized", lambda request: True)
    monkeypatch.setattr(fx, "_broadcast_fx_state", AsyncMock())
    monkeypatch.setattr(fx, "_log_auto_decision", lambda *args, **kwargs: None)
    st = dict(fx._MT5_STATE, connected=True, auto_trade=True, generation="g",
              account={"login": 7, "server": "test-Demo"}, pending_commands=[],
              positions_valid=True, emergency=False, open_positions=[{"ticket": 1}])
    monkeypatch.setattr(fx, "_MT5_STATE", st)
    yield st
    box.close()


def sync(**extra):
    account = extra.pop("account", {"login": 7, "server": "test-Demo"})
    return asyncio.run(fx.sync_mt5_bridge(fx.MT5SyncRequest(account=account, protocol_version=2, **extra)))


def opening():
    return fx._enqueue_mt5({"action": "OPEN_ORDER", "symbol": "EURUSD", "risk_budget_usd": 10})


def test_stop_restart_and_protective_exit(state):
    opening()
    cmd = fx._enqueue_mt5({"action": "CLOSE_ORDER", "ticket": 1})
    asyncio.run(fx.toggle_forex_auto_paper(fx.ToggleAutoPaperRequest(enabled=False)))
    fx.start_forex_auto_paper()
    assert not state["auto_trade"] and not fx._AUTO_STATE["enabled"]
    assert sync()["commands"] == [cmd]


def test_replay_until_result_and_reopen(state, tmp_path):
    cmd = opening()
    assert sync()["commands"] == sync()["commands"] == [cmd]
    db = Outbox(tmp_path / "commands.db")
    assert db.load() == [cmd]
    result = dict(cmd_id=cmd["id"], action="OPEN_ORDER", success=True, symbol="EURUSD")
    assert not sync(command_results=[result])["commands"]
    assert not db.load()
    db.close()


def test_snapshot_failure_holds_commands(state):
    cmd = opening()
    assert not sync(positions_valid=False)["commands"]
    assert state["open_positions"] == [{"ticket": 1}]
    # Pozisyon verisi yeniden geçerli olunca tutulan emir iletilir.
    assert sync()["commands"] == [cmd]


def test_emergency(state):
    opening()
    asyncio.run(fx.close_all_mt5_positions())
    assert not state["auto_trade"]
    assert [c["action"] for c in sync()["commands"]] == ["CLOSE_ALL"]
    with pytest.raises(fx.HTTPException):
        opening()


def test_unknown_blocks_next_open(state):
    cmd = opening()
    sync(command_results=[dict(cmd_id=cmd["id"], action="OPEN_ORDER", status="unknown",
                               symbol="EURUSD", success=False)])
    assert not state["auto_trade"]
    with pytest.raises(fx.HTTPException):
        opening()


def test_stop_during_broadcast_revokes_open(monkeypatch, state):
    opening()
    async def stop(**kwargs):
        fx.stop_forex_auto_paper()
    monkeypatch.setattr(fx, "_broadcast_fx_state", stop)
    assert not sync()["commands"]


def test_expiration_and_legacy_bridge(state, monkeypatch):
    cmd = opening()
    legacy = fx.MT5SyncRequest(account=state["account"])
    assert not asyncio.run(fx.sync_mt5_bridge(legacy))["commands"]
    assert state["pending_commands"] == [cmd]
    monkeypatch.setattr(fx.time, "time", lambda: cmd["expires_at"] + 1)
    assert not sync()["commands"] and not fx._OUTBOX.load()


def test_wrong_account_cannot_ack_or_receive(state):
    cmd = fx._enqueue_mt5({"action": "CLOSE_ORDER", "ticket": 1})
    ack = dict(cmd_id=cmd["id"], action="CLOSE_ORDER", success=True)
    assert not sync(account={"login": 8, "server": "test-Demo"}, command_results=[ack])["commands"]
    assert fx._OUTBOX.load() == [cmd]


def test_emergency_latch_survives_restart(state, tmp_path):
    asyncio.run(fx.close_all_mt5_positions())
    db = Outbox(tmp_path / "commands.db")
    assert db.locked()
    with pytest.raises(fx.HTTPException):
        fx._arm_entries()
    cmd = state["pending_commands"][0]
    sync(command_results=[dict(cmd_id=cmd["id"], action="CLOSE_ALL", success=True)])
    assert db.locked()
    fx._arm_entries()
    assert not db.locked()
    db.close()


def test_auxiliary_toggles_reject_write_failure(state, monkeypatch):
    from app.routers import positions
    old = fx._AUTO_SETTINGS.model_dump()
    monkeypatch.setattr(fx, "persist_settings", lambda _: False)
    for call in (
        fx.toggle_opportunity_scan(fx.OpportunityScanToggleRequest(enabled=True)),
        positions.positions_supervisor_toggle(positions.SupervisorToggleRequest(mode="act")),
    ):
        with pytest.raises(fx.HTTPException) as err:
            asyncio.run(call)
        assert err.value.status_code == 503
        assert fx._AUTO_SETTINGS.model_dump() == old
