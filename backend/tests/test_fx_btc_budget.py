import pytest

from backend.app import market_regime as mr


@pytest.mark.parametrize(
    ("lots", "sl_pips", "pip_val", "budget_usd", "expected"),
    [
        (0.50, 200.0, 1.0, 25.99, 0.12),
        (0.10, 200.0, 1.0, 25.00, 0.10),
        (0.129, 200.0, 1.0, 50.00, 0.12),
        (0.50, 200.0, 1.0, 1.99, 0.0),
        (0.50, 200.0, 1.0, 2.00, 0.01),
        (0.50, 0.0, 1.0, 25.00, 0.0),
        (0.50, 200.0, -1.0, 25.00, 0.0),
        (0.50, 200.0, 1.0, -1.0, 0.0),
        (float("nan"), 200.0, 1.0, 25.00, 0.0),
        (0.50, float("inf"), 1.0, 25.00, 0.0),
        (0.50, 200.0, 1.0, float("inf"), 0.0),
    ],
)
def test_btc_lot_cap(lots, sl_pips, pip_val, budget_usd, expected):
    assert mr.cap_btc_lots(lots, sl_pips, pip_val, budget_usd) == expected


@pytest.mark.parametrize(
    ("symbol", "policy", "expected"),
    [
        ("BTCUSD", "symbol_adaptive", 0.5),
        ("XAUUSD", "symbol_adaptive", 1.0),
        ("BTCUSD", "v1", 1.0),
    ],
)
def test_btc_budget_only_applies_to_btc_with_symbol_adaptive_policy(symbol, policy, expected):
    decision = mr.adaptive_decision("s3_5m", "TREND", symbol=symbol, policy_name=policy)

    assert decision["allow"]
    assert decision.get("btc_budget_factor", 1.0) == expected


def test_s3_btc_budget_pct_100_full_budget():
    decision = mr.adaptive_decision(
        "s3_5m", "TREND", symbol="BTCUSD", policy_name="symbol_adaptive",
        s3_btc_budget_pct=100.0,
    )
    assert decision["btc_budget_factor"] == 1.0


@pytest.mark.parametrize(
    ("pct", "expected"),
    [
        (65.0, 0.65),
        (0.0, 0.0),
        (150.0, 1.0),  # clamp üst
        (-5.0, 0.0),   # clamp alt
    ],
)
def test_s3_btc_budget_pct_scaling_and_clamp(pct, expected):
    decision = mr.adaptive_decision(
        "s3_5m", "TREND", symbol="BTCUSD", policy_name="symbol_adaptive",
        s3_btc_budget_pct=pct,
    )
    assert decision["btc_budget_factor"] == expected


def test_radar_btc_budget_fixed_half_even_with_pct():
    decision = mr.adaptive_decision(
        "classic", "TREND", symbol="BTCUSD", policy_name="symbol_adaptive",
        s3_btc_budget_pct=100.0,
    )
    assert decision["btc_budget_factor"] == 0.5


def test_xauusd_unaffected_by_pct():
    decision = mr.adaptive_decision(
        "s3_5m", "TREND", symbol="XAUUSD", policy_name="symbol_adaptive",
        s3_btc_budget_pct=100.0,
    )
    assert "btc_budget_factor" not in decision


def test_non_symbol_adaptive_policy_ignores_pct():
    decision = mr.adaptive_decision(
        "s3_5m", "TREND", symbol="BTCUSD", policy_name="s3_highvol",
        s3_btc_budget_pct=100.0,
    )
    assert "btc_budget_factor" not in decision
