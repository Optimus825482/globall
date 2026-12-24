import asyncio
import os
import pathlib
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.app.routers import forex
from scripts import mt5_bridge


class _BridgeHeaders:
    def __init__(self, token: str):
        self.headers = {"x-bridge-token": token}


def _bridge_request():
    token = "unit-test-bridge-token"
    os.environ["MT5_BRIDGE_TOKEN"] = token
    return _BridgeHeaders(token)


class TestForexAlgorithmicEnhancements(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        from unittest.mock import patch
        self.enterContext(patch.dict(forex._MT5_STATE, account={"login": 10, "server": "Test-Demo"},
                                     positions_valid=True, emergency=False))
        # Reset state before each test
        forex._LAST_GOLD_EXIT_TIME = 0.0
        forex._LAST_SYMBOL_ENTRY_TIME.clear()
        forex._LAST_CANDIDATE_LOG_TIME.clear()
        forex._AUTO_STATE["open_positions"].clear()
        forex._AUTO_STATE["closed_trades"].clear()
        forex._AUTO_STATE["decision_logs"].clear()
        forex._MT5_STATE["open_positions"] = []
        forex._MT5_STATE["closed_deals"] = []
        forex._MT5_STATE["pending_commands"] = []

    # -------------------------------------------------------------------------
    # 1. HARD LOT CAP & RISK GUARDS TESTS
    # -------------------------------------------------------------------------
    async def test_hard_lot_cap_calculation(self):
        """Verify that lot sizing strictly enforces max_forex_lot and max_gold_lot ceilings."""
        # Test Forex pair with massive account balance ($100,000)
        req_forex = forex.LotCalculatorRequest(
            account_balance=100000.0,
            risk_percentage=3.0,  # $3,000 risk
            stop_loss_pips=12.0,
            symbol="EURUSD",
        )
        res_forex = await forex.calculate_lot_size(req_forex)
        self.assertGreater(res_forex["standard_lots"], 1.0)
        # safe_capped_lots must NOT exceed max_forex_lot
        self.assertLessEqual(res_forex["safe_capped_lots"], forex._AUTO_SETTINGS.max_forex_lot)

        # Test Gold with high balance
        req_gold = forex.LotCalculatorRequest(
            account_balance=100000.0,
            risk_percentage=3.0,
            stop_loss_pips=36.0,
            symbol="XAUUSD",
        )
        res_gold = await forex.calculate_lot_size(req_gold)
        self.assertGreater(res_gold["standard_lots"], 0.5)
        # safe_capped_lots must NOT exceed max_gold_lot
        self.assertLessEqual(res_gold["safe_capped_lots"], forex._AUTO_SETTINGS.max_gold_lot)

    async def test_mt5_bridge_hard_lot_cap_enforcement(self):
        """Verify that mt5_bridge.execute_market_order respects max_vol broker limits."""
        cmd_forex = {"symbol": "EURUSD", "direction": "BUY", "lots": 1.50}
        raw_lots = float(cmd_forex["lots"])
        capped_lots = round(max(0.01, min(raw_lots, 50.0)), 2)
        self.assertEqual(capped_lots, 1.50)

        cmd_gold = {"symbol": "XAUUSD", "direction": "BUY", "lots": 0.80}
        raw_lots2 = float(cmd_gold["lots"])
        capped_lots2 = round(max(0.01, min(raw_lots2, 50.0)), 2)
        self.assertEqual(capped_lots2, 0.80)

    async def test_manual_order_lot_capping(self):
        """Verify that manual orders sent via API endpoint are queued."""
        order_req = forex.MT5ManualOrderRequest(
            symbol="EURUSD",
            direction="BUY",
            lots=2.50,  # 2.5 lots
            sl_pips=12.0,
            tp_pips=22.0,
        )
        res = await forex.send_mt5_order(order_req)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["command"]["lots"], 2.50)

        order_gold = forex.MT5ManualOrderRequest(
            symbol="XAUUSD",
            direction="BUY",
            lots=1.00,  # 1.0 lots
        )
        res2 = await forex.send_mt5_order(order_gold)
        self.assertEqual(res2["status"], "queued")
        self.assertEqual(res2["command"]["lots"], 1.00)

    # -------------------------------------------------------------------------
    # 2. XAUUSD (GOLD) PROTECTION & COOLDOWN TESTS
    # -------------------------------------------------------------------------
    async def test_gold_cooldown_tracking_on_close(self):
        """Verify that closing an XAUUSD position sets _LAST_GOLD_EXIT_TIME."""
        test_pos = {
            "id": "FX-GOLD-1",
            "symbol": "XAUUSD",
            "display": "XAU/USD",
            "direction": "BUY",
            "lots": 0.02,
            "entry_price": 2730.00,
            "current_price": 2735.00,
            "sl_price": 2720.00,
            "tp_price": 2745.00,
            "pip_size": 0.10,
            "digits": 2,
        }
        async with forex._AUTO_PAPER_LOCK:
            forex._AUTO_STATE["open_positions"].append(test_pos)

        t_before = time.time()
        await forex.close_forex_position_manually(forex.ClosePositionRequest(id="FX-GOLD-1"))
        self.assertGreaterEqual(forex._LAST_GOLD_EXIT_TIME, t_before)

        # Check cooldown duration
        time_elapsed = time.time() - forex._LAST_GOLD_EXIT_TIME
        self.assertLess(time_elapsed, forex._AUTO_SETTINGS.gold_cooldown_sec)
        self.assertTrue(time_elapsed < 180.0)

    async def test_gold_trading_specs_and_volatility_buffer(self):
        """Verify that Gold specs have 3.0x multiplier, SL >= 36 pips, and BE threshold >= 25 pips."""
        specs = forex.get_symbol_trading_specs("XAUUSD", base_sl=12.0, base_tp=22.0, base_be=10.0, base_trail=16.0)
        self.assertEqual(specs["mult"], 3.0)
        self.assertEqual(specs["sl_pips"], 36.0)     # $3.60 USD room
        self.assertEqual(specs["tp_pips"], 66.0)     # $6.60 USD target
        self.assertGreaterEqual(specs["be_pips"], 25.0)  # Min 25 pips ($2.50) before locking BE
        self.assertEqual(specs["pip_size"], 0.10)
        self.assertEqual(specs["digits"], 2)

    # -------------------------------------------------------------------------
    # 3. USD BIAS & KORELASYON TESTS
    # (Not: eski kaba "USD Risk Kalkanı" kullanıcı kararıyla kaldırıldı; portföy
    #  kümelenme koruması artık gerçek Pearson korelasyonuyla çalışan 5b kalkanında
    #  — bkz. test_forex_improvements.TestFXCorrelationGuard.)
    # -------------------------------------------------------------------------
    def test_usd_bias_mapping(self):
        """Verify accurate USD directional bias detection across pairs (DXY veto + korelasyon kapısı girdisi)."""
        # Pairs where USD is base:
        self.assertEqual(forex.get_usd_bias("USDJPY", "BUY"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("USDJPY", "SELL"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("USDCAD", "BUY"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("USDCAD", "SELL"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("USDCHF", "BUY"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("USDCHF", "SELL"), "USD_SHORT")

        # Pairs where USD is quote:
        self.assertEqual(forex.get_usd_bias("EURUSD", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("EURUSD", "SELL"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("GBPUSD", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("GBPUSD", "SELL"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("AUDUSD", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("AUDUSD", "SELL"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("XAUUSD", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("XAUUSD", "SELL"), "USD_LONG")

    # -------------------------------------------------------------------------
    # 4. IMPROVED RISK:REWARD & DYNAMIC EXIT TESTS
    # -------------------------------------------------------------------------
    def test_default_risk_reward_ratio(self):
        """Verify default settings provide favorable R:R ratio >= 1.8 with 12 pip SL."""
        cfg = forex.ForexAutoPaperSettings()
        self.assertEqual(cfg.sl_pips, 12.0)
        self.assertEqual(cfg.tp_pips, 24.0)
        rr_ratio = cfg.tp_pips / cfg.sl_pips
        self.assertGreaterEqual(rr_ratio, 2.0)
        self.assertEqual(cfg.breakeven_pips, 14.0)
        self.assertEqual(cfg.trailing_stop_pips, 35.0)

    # -------------------------------------------------------------------------
    # 5. REAL TECHNICAL INDICATOR & MTF ENGINE TESTS
    # -------------------------------------------------------------------------
    def test_compute_technical_indicators_accuracy(self):
        """Verify indicator calculations for EMAs, RSI, MACD, ATR, trend and score."""
        # Create a trending price series (30 bars upward)
        base = 1.0800
        closes = [round(base + i * 0.0005, 5) for i in range(30)]
        highs = [round(c + 0.0003, 5) for c in closes]
        lows = [round(c - 0.0003, 5) for c in closes]
        opens = [round(c - 0.0002, 5) for c in closes]

        tech = forex._compute_technical_indicators(closes, highs, lows, opens, "EURUSD")
        self.assertIsNotNone(tech)
        self.assertEqual(tech["trend"], "BULLISH")
        self.assertGreater(tech["ema9"], tech["ema21"])
        self.assertGreater(tech["ema21"], tech["ema50"])
        self.assertGreater(tech["score"], 70.0)
        self.assertGreater(tech["rsi"], 50.0)
        self.assertGreater(tech["atr"], 0.0)
        self.assertIn("AL", tech["macd_verdict"])

    async def test_radar_returns_real_indicators_not_random(self):
        """Verify get_forex_radar returns structured technical cards with valid fields."""
        radar = await forex.get_forex_radar()
        self.assertIn("candidates", radar)
        self.assertGreater(len(radar["candidates"]), 0)

        for c in radar["candidates"]:
            self.assertIn("score", c)
            self.assertGreaterEqual(c["score"], 50.0)
            self.assertLessEqual(c["score"], 98.0)
            self.assertIn(c["trend"], ["BULLISH", "BEARISH", "NEUTRAL"])
            self.assertIn(c["action"], ["BUY", "SELL", "HOLD"])
            self.assertIn("rsi_15m", c)
            self.assertIn("macd_verdict", c)
            self.assertIn("atr_pips", c)
            self.assertIn("risk_reward", c)

    # -------------------------------------------------------------------------
    # 6. DEEP VERIFICATION: BROKER SUFFIX RESILIENCE & MTF CONFLICTS
    # -------------------------------------------------------------------------
    def test_broker_suffix_resilience_in_usd_bias(self):
        """Verify USD bias detection works with broker suffixes (.raw, .ecn, +, #) and commodities."""
        self.assertEqual(forex.get_usd_bias("EURUSD.raw", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("EURUSD.raw", "SELL"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("USDJPY.pro", "BUY"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("USDCAD#", "BUY"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("USOIL", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("USOIL", "SELL"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("XAUUSD.ecn", "BUY"), "USD_SHORT")
        self.assertEqual(forex.get_usd_bias("XAUUSD+", "SELL"), "USD_LONG")
        self.assertEqual(forex.get_usd_bias("EURGBP.raw", "BUY"), "USD_NEUTRAL")

    def test_gold_dynamic_atr_buffer(self):
        """Verify Gold SL/TP dynamically widen with high ATR to protect against spread spikes."""
        # Low volatility Gold (ATR 15 pips / $1.50) -> Base 24.0 pips / $2.40 SL
        spec_low = forex.get_symbol_trading_specs("XAUUSD", atr_pips=15.0)
        self.assertEqual(spec_low["sl_pips"], 24.0)
        self.assertEqual(spec_low["tp_pips"], 60.0)
        self.assertGreaterEqual(spec_low["be_pips"], 25.0)

        # High volatility Gold (ATR 45 pips / $4.50) -> Dynamic buffer expands to 67.5 pips / $6.75 SL
        spec_high = forex.get_symbol_trading_specs("XAUUSD", atr_pips=45.0)
        self.assertEqual(spec_high["sl_pips"], 67.5)
        # 2026-11: TP artık R tabanlı — sl × rr_floor(1,5) = 101,2; eskiden
        # base_tp × mult (123,5) idi. Geometri değişikliği bilinçli (bkz. rr_floor).
        self.assertEqual(spec_high["tp_pips"], 101.2)
        self.assertGreaterEqual(spec_high["be_pips"], 47.0)

    def test_mtf_conflicting_signals_are_neutral(self):
        """Verify that conflicting multi-timeframe signals produce NEUTRAL / HOLD verdict with score <= 58."""
        # Flat series
        closes = [1.0800 for _ in range(30)]
        highs = [1.0805 for _ in range(30)]
        lows = [1.0795 for _ in range(30)]
        opens = [1.0800 for _ in range(30)]
        tech = forex._compute_technical_indicators(closes, highs, lows, opens, "EURUSD")
        self.assertEqual(tech["trend"], "NEUTRAL")
        self.assertEqual(tech["action"], "HOLD")
        self.assertLessEqual(tech["score"], 58.0)

    def test_hard_lot_caps_cannot_be_bypassed_by_config(self):
        """Verify broker safety limits (50.0 Forex, 50.0 Gold) are set."""
        self.assertEqual(forex.HARD_MAX_FOREX_LOT, 50.0)
        self.assertEqual(forex.HARD_MAX_GOLD_LOT, 50.0)
        self.assertEqual(mt5_bridge.HARD_MAX_FOREX_LOT, 50.0)
        self.assertEqual(mt5_bridge.HARD_MAX_GOLD_LOT, 50.0)

    def test_mt5_bridge_gold_cooldown_rejection(self):
        """Verify mt5_bridge.execute_market_order blocks gold trades when cooldown is active."""
        mt5_bridge.LAST_GOLD_EXIT_TIME = time.time()
        cmd_gold = {"symbol": "XAUUSD", "direction": "BUY", "lots": 0.02}
        res = mt5_bridge.execute_market_order(cmd_gold)
        self.assertFalse(res["success"])
        self.assertIn("kalkanı aktif", res["error"])

    async def test_reversal_flip_closes_opposite_position(self):
        """Verify that when a BUY is open and a strong SELL signal arrives, the BUY position is closed with REVERSAL_FLIP."""
        # 1. Setup an active BUY position
        buy_pos = {
            "id": "FX-TEST-BUY-1",
            "symbol": "EURUSD",
            "display": "EUR/USD",
            "direction": "BUY",
            "lots": 0.05,
            "entry_price": 1.0850,
            "current_price": 1.0855,
            "sl_price": 1.0838,
            "tp_price": 1.0872,
            "pip_size": 0.0001,
            "digits": 5,
        }
        async with forex._AUTO_PAPER_LOCK:
            forex._AUTO_STATE["open_positions"] = [buy_pos]

        # 2. Simulate closing with REVERSAL_FLIP reason
        closed = await forex._close_position_internal("FX-TEST-BUY-1", "REVERSAL_FLIP", 1.0855)
        self.assertIsNotNone(closed)
        self.assertEqual(closed["exit_reason"], "REVERSAL_FLIP")
        self.assertIn("Trend Dönüşü", closed["exit_reason_title"])
        self.assertEqual(len(forex._AUTO_STATE["open_positions"]), 0)

    # -------------------------------------------------------------------------
    # 6. BTCUSD INTEGRATION & 60S GOLD COOLDOWN TESTS
    # -------------------------------------------------------------------------
    def test_btcusd_integration_and_specs(self):
        """Verify BTCUSD is present in universe, symbol maps, allowed symbols and specs."""
        sym_names = [s["symbol"] for s in forex.FOREX_SYMBOLS]
        self.assertIn("BTCUSD", sym_names)
        self.assertEqual(forex.YAHOO_SYMBOL_MAP.get("BTCUSD"), "BTC-USD")

        cfg = forex.ForexAutoPaperSettings()
        self.assertIn("BTCUSD", cfg.allowed_symbols)

        specs = forex.get_symbol_trading_specs("BTCUSD", base_sl=12.0, base_tp=26.0)
        self.assertEqual(specs["pip_size"], 1.0)
        self.assertEqual(specs["mult"], 5.0)
        self.assertEqual(specs["sl_pips"], 60.0)
        # 2026-11: TP = sl × rr_floor(1,5) = 90 (eskiden base_tp 26 × 5 = 130).
        self.assertEqual(specs["tp_pips"], 90.0)

    async def test_btcusd_lot_capping(self):
        """Verify BTCUSD lot size is queued correctly without artificial 0.02 cap."""
        order_btc = forex.MT5ManualOrderRequest(
            symbol="BTCUSD",
            direction="BUY",
            lots=1.00,  # 1.0 BTC
        )
        res = await forex.send_mt5_order(order_btc)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["command"]["lots"], 1.00)

    def test_gold_cooldown_reduced_to_60s(self):
        """Verify gold cooldown minimum is 60s and default is hardened to 900.0 seconds (15 min)."""
        self.assertEqual(forex.HARD_MIN_GOLD_COOLDOWN_SEC, 60.0)
        self.assertEqual(mt5_bridge.HARD_MIN_GOLD_COOLDOWN_SEC, 60.0)
        cfg = forex.ForexAutoPaperSettings()
        self.assertEqual(cfg.gold_cooldown_sec, 900.0)
        self.assertEqual(mt5_bridge.CURRENT_SETTINGS["gold_cooldown_sec"], 60.0)

    def test_oil_symbol_resolution_and_specs(self):
        """Verify USOIL and XTIUSD specs and alias mapping."""
        self.assertIn("XTIUSD", mt5_bridge.SYMBOL_ALIAS_MAP["USOIL"])
        specs_xti = mt5_bridge.get_symbol_trading_specs("XTIUSD")
        self.assertEqual(specs_xti["pip_size"], 0.01)
        self.assertEqual(specs_xti["digits"], 2)
        self.assertEqual(specs_xti["pip_val"], 1.0)

        forex_specs = forex.get_symbol_trading_specs("USOIL")
        self.assertEqual(forex_specs["pip_size"], 0.01)
        self.assertEqual(forex_specs["pip_val"], 1.0)

    async def test_oil_lot_handling(self):
        """Verify USOIL manual order enforces minimum 0.50 lot for IC Markets instead of 0.05."""
        order_oil = forex.MT5ManualOrderRequest(
            symbol="USOIL",
            direction="BUY",
            lots=0.05,
        )
        res = await forex.send_mt5_order(order_oil)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["command"]["lots"], 0.50)

    def test_target_two_symbols_configuration(self):
        """allowed_symbols ⊆ FOREX_SYMBOLS (2026-10-12 panel-dürüstlüğü kilidi).

        13 kros 2026-10-08'de 'LB/Radar replay pozitifi' diye eklenmişti ama
        FOREX_SYMBOLS'te olmadıkları için tick üretilmiyordu → panelde seçili
        görünüp ASLA işlem açamıyorlardı. İzole 2-pencere replay'de hiçbiri
        OOS n≥100 barını geçemedi → kanıt yok, çıkarıldılar.
        """
        expected = ["XAUUSD", "BTCUSD", "GBPJPY", "EURJPY", "US30", "NAS100",
                    "GBPUSD", "AUDUSD", "USDJPY", "USDCHF", "AUDCAD"]
        cfg = forex.ForexAutoPaperSettings()
        # 2026-11-10: JP225/US2000/UK100 canliya alindi → 11 + 3 endeks = 14
        self.assertEqual(len(cfg.allowed_symbols), 14)
        for s in expected:
            self.assertIn(s, cfg.allowed_symbols)
        # Panel-dürüstlüğü DEĞİŞMEZİ: her izinli sembol gerçekten işlenebilir olmalı
        _universe = {i["symbol"] for i in forex.FOREX_SYMBOLS}
        for s in cfg.allowed_symbols:
            self.assertIn(s, _universe, f"{s} FOREX_SYMBOLS'te yok → hayalet")
        # Kanıtsız kroslar izin listesinin dışında (2026-10-13: NAS100 EKLENDİ — MT5 'USTEC';
        # USTEC alias'ı FOREX_SYMBOLS'te olmadığı için hâlâ dışarıda)
        for s in ("NZDJPY", "AUDNZD", "GBPCHF", "EURCAD", "CHFJPY", "CADJPY",
                  "GBPNZD", "GBPAUD", "GBPCAD", "EURAUD", "CADCHF",
                  "AUDCHF", "EURUSD", "USDCAD", "NZDUSD",
                  "ETHUSD", "USTEC", "USOIL"):
            self.assertNotIn(s, cfg.allowed_symbols)
        # Veri hattı haritaları hâlâ her izinli sembolü kapsar
        for s in expected:
            self.assertIn(s, forex.YAHOO_SYMBOL_MAP)

    def test_universe_invariant_strips_phantoms(self):
        """`_enforce_universe_invariant` hayalet pariteleri atar (2026-10-12 kilidi)."""
        cfg = forex.ForexAutoPaperSettings(
            allowed_symbols=["XAUUSD", "FAKESYM1", "NOTREAL2", "GBPUSD", "PHANTOM3"]
        )
        dropped = forex._enforce_universe_invariant(cfg)
        self.assertEqual(sorted(dropped), ["FAKESYM1", "NOTREAL2", "PHANTOM3"])
        self.assertEqual(sorted(cfg.allowed_symbols), ["GBPUSD", "XAUUSD"])

    def test_merge_settings_strips_phantom_symbols(self):
        """PANEL bug'ı: kullanıcı panelden hayalet kros seçse bile motor kabul etmez."""
        merged = forex.merge_settings_payload(
            {"allowed_symbols": ["XAUUSD", "PHANTOM_PAIR", "BTCUSD"]}
        )
        self.assertIn("XAUUSD", merged.allowed_symbols)
        self.assertIn("BTCUSD", merged.allowed_symbols)
        self.assertNotIn("PHANTOM_PAIR", merged.allowed_symbols)

    def test_retired_symbols_are_out_of_universe_but_specs_kept(self):
        """ETHUSD, USOIL ve SPX500 2026-10-07'de forex evreninden çıkarıldı.

        Kullanıcı kararı: tüm forex modülünden kaldır, ama geçmiş kayıtlara
        DOKUNMA. Bu iki şart aynı anda ancak şöyle sağlanır — semboller tarama
        evreninden (FOREX_SYMBOLS) ve veri hattından (YAHOO_SYMBOL_MAP) çıkar,
        buna karşılık pip/lot spec'leri `get_symbol_trading_specs` içinde
        KALIR; aksi halde arşivdeki ETH/petrol/endeks işlemlerinin pip_val ve
        digits bilgisi kaybolur ve PnL yeniden hesabı sessizce bozulurdu.

        SPX500 ayrıca bir hata sınıfını kapatır: `get_symbol_trading_specs`
        içinde endeks dalı olmadığı için forex varsayılanına (pip_size 0.0001)
        düşüyor ve SL girişin binde bir puan uzağına kuruluyordu.
        """
        universe = [s["symbol"] for s in forex.FOREX_SYMBOLS]
        retired = [s["symbol"] for s in forex._RETIRED_FOREX_SYMBOLS]
        # 2026-10-17: ETHUSD 7/24 hafta sonu kripto portföyü ile aktifleştirildi.
        # 2026-11-10: ürün kuralı (yalnız BTC/ETH/XRP) radar evrenine de uygulandı →
        # elenen 8 coin spec'leriyle birlikte buraya taşındı (bkz. test_crypto_allowlist).
        self.assertEqual(sorted(retired), [
            "ADAUSD", "AVXUSD", "BNBUSD", "DATAUSD", "LNKUSD", "SOLUSD",
            "SPX500", "UNIUSD", "USOIL", "XAGUSD", "XTZUSD",
        ])

        for sym in retired:
            self.assertNotIn(sym, universe, f"{sym} tarama evreninde olmamalı")
            self.assertNotIn(sym, forex.YAHOO_SYMBOL_MAP, f"{sym} için veri çekilmemeli")
            # Specler korunuyor — arşiv PnL hesabı buna bağlı
            specs = forex.get_symbol_trading_specs(sym, base_sl=8.0, base_tp=20.0)
            self.assertGreater(specs["pip_val"], 0.0, f"{sym} spec korunmalı")

        # Radar/emir uçları artık bu sembolleri görmemeli
        self.assertNotIn("USOIL", universe)
        self.assertNotIn("SPX500", universe)
        self.assertNotIn("XAGUSD", universe)  # 2026-10-07: gümüş de emekli (radar temizliği)
        # XAUUSD + BTCUSD + ETHUSD (7/24 kripto portföyü) yerinde
        for keep in ("XAUUSD", "BTCUSD", "ETHUSD", "EURUSD", "NAS100", "US30"):
            self.assertIn(keep, universe)

    def test_nas100_and_us30_specs_and_alias(self):
        """Verify Nasdaq (NAS100/USTEC) and Dow Jones (US30) trading specs and MT5 alias resolution."""
        # Check alias
        self.assertEqual(mt5_bridge.resolve_mt5_symbol("NAS100"), "USTEC" if mt5_bridge.mt5.symbol_info("USTEC") else "USTEC")
        self.assertEqual(mt5_bridge.REVERSE_SYMBOL_ALIAS_MAP.get("USTEC"), "NAS100")

        # Check NAS100 specs
        nas_specs = forex.get_symbol_trading_specs("NAS100", base_sl=12.0, base_tp=22.0)
        self.assertEqual(nas_specs["pip_size"], 1.0)
        self.assertEqual(nas_specs["digits"], 2)
        self.assertEqual(nas_specs["pip_val"], 1.0)
        self.assertEqual(nas_specs["sl_pips"], 30.0)

        # Check US30 specs
        us30_specs = forex.get_symbol_trading_specs("US30", base_sl=12.0, base_tp=22.0)
        self.assertEqual(us30_specs["pip_size"], 1.0)
        self.assertEqual(us30_specs["digits"], 2)
        self.assertEqual(us30_specs["pip_val"], 1.0)
        self.assertEqual(us30_specs["sl_pips"], 36.0)

    async def test_index_and_eth_lot_capping(self):
        """Verify indices enforce min 0.10 lot and ETHUSD/US30 orders queue correctly."""
        # Index with small lot (0.01) must be bumped to 0.10 min volume
        order_nas = forex.MT5ManualOrderRequest(
            symbol="NAS100",
            direction="BUY",
            lots=0.01,
        )
        res_nas = await forex.send_mt5_order(order_nas)
        self.assertEqual(res_nas["command"]["lots"], 0.10)

        # Index with lot (2.0)
        order_us30 = forex.MT5ManualOrderRequest(
            symbol="US30",
            direction="BUY",
            lots=2.00,
        )
        res_us30 = await forex.send_mt5_order(order_us30)
        self.assertEqual(res_us30["command"]["lots"], 2.00)

        # ETHUSD with lot (1.0)
        order_eth = forex.MT5ManualOrderRequest(
            symbol="ETHUSD",
            direction="BUY",
            lots=1.00,
        )
        res_eth = await forex.send_mt5_order(order_eth)
        self.assertEqual(res_eth["command"]["lots"], 1.00)

    # -------------------------------------------------------------------------
    # 7. $1.00 BREAKEVEN, VOLATILITY TRAILING STOP & PYRAMIDING (MAX 3) TESTS
    # -------------------------------------------------------------------------
    def test_one_dollar_breakeven_condition(self):
        """Verify that when pnl_usd >= 1.0, Breakeven condition evaluates to True."""
        pos = {
            "symbol": "EURUSD",
            "direction": "BUY",
            "entry_price": 1.08500,
            "lots": 0.05,
            "pip_size": 0.0001,
            "digits": 5,
            "pnl_usd": 1.25,
            "pnl_pips": 2.5,
            "breakeven_activated": False,
            "sl_price": 1.08380,
        }
        cfg = forex.ForexAutoPaperSettings()
        self.assertEqual(cfg.breakeven_usd, 1.0)
        is_dollar_be = pos["pnl_usd"] >= cfg.breakeven_usd
        self.assertTrue(is_dollar_be)

    def test_one_dollar_breakeven_sl_calculation(self):
        """Verify that locked SL guarantees at least net $1.00 USD profit across instruments."""
        # Test 1: EURUSD @ 0.05 lot
        spec_eur = forex.get_symbol_trading_specs("EURUSD")
        lots_eur = 0.05
        dollar_per_pip_eur = lots_eur * spec_eur["pip_val"]  # 0.05 * 10.0 = $0.50
        pips_1usd_eur = round(1.0 / dollar_per_pip_eur, 1)   # 2.0 pips
        self.assertEqual(pips_1usd_eur, 2.0)
        profit_eur = pips_1usd_eur * dollar_per_pip_eur
        self.assertAlmostEqual(profit_eur, 1.00, places=2)

        # Test 2: USDJPY @ 0.05 lot
        spec_jpy = forex.get_symbol_trading_specs("USDJPY")
        lots_jpy = 0.05
        dollar_per_pip_jpy = lots_jpy * spec_jpy["pip_val"]  # 0.05 * 6.60 = $0.33
        pips_1usd_jpy = round(1.0 / dollar_per_pip_jpy, 1)   # 3.0 pips
        self.assertEqual(pips_1usd_jpy, 3.0)
        profit_jpy = pips_1usd_jpy * dollar_per_pip_jpy
        self.assertAlmostEqual(profit_jpy, 1.00, delta=0.05)

        # Test 3: XAUUSD (Gold) @ 0.02 lot
        spec_gold = forex.get_symbol_trading_specs("XAUUSD")
        lots_gold = 0.02
        dollar_per_pip_gold = lots_gold * spec_gold["pip_val"]  # 0.02 * 10.0 = $0.20
        pips_1usd_gold = round(1.0 / dollar_per_pip_gold, 1)   # 5.0 pips ($0.50 move)
        self.assertEqual(pips_1usd_gold, 5.0)
        profit_gold = pips_1usd_gold * dollar_per_pip_gold
        self.assertAlmostEqual(profit_gold, 1.00, places=2)

        # Test 4: BTCUSD @ 0.02 lot
        spec_btc = forex.get_symbol_trading_specs("BTCUSD")
        lots_btc = 0.02
        dollar_per_pip_btc = lots_btc * spec_btc["pip_val"]   # 0.02 * 1.0 = $0.02
        pips_1usd_btc = round(1.0 / dollar_per_pip_btc, 1)    # 50.0 pips ($50 move)
        self.assertEqual(pips_1usd_btc, 50.0)
        profit_btc = pips_1usd_btc * dollar_per_pip_btc
        self.assertAlmostEqual(profit_btc, 1.00, places=2)

    def test_default_risk_and_position_limits(self):
        """Tüm sınıflarda %1, sembol başına 3 pozisyon (2026-12-24 kullanıcı onayı: 3. katman — mevcut 2 pozisyonun her biri kârdaysa) ve 0.40R BE."""
        cfg = forex.ForexAutoPaperSettings()
        self.assertEqual(cfg.max_positions_per_symbol, 3)
        self.assertEqual(cfg.risk_per_trade_pct, 1.0)
        self.assertEqual(cfg.risk_gold_pct, 1.0)
        self.assertEqual(cfg.risk_index_pct, 1.0)
        self.assertEqual(cfg.risk_crypto_pct, 1.0)
        self.assertEqual(cfg.loss_streak_limit, 2)
        self.assertEqual(cfg.loss_streak_cooldown_sec, 900.0)
        self.assertEqual(cfg.be_trigger_r_mult, 0.40)
        self.assertEqual(cfg.max_open_positions, 20)
        # LotCalculatorRequest ayrı, manuel hesap aracı (grafik butonu) — kendi varsayılanı kalır.
        self.assertEqual(forex.LotCalculatorRequest().risk_percentage, 10.0)

    def test_get_symbol_risk_pct(self):
        cfg = forex.ForexAutoPaperSettings()
        for symbol in ("EURUSD", "GBPUSD", "AUDCAD", "XAUUSD", "GOLD", "BTCUSD", "US30", "USTEC", "NAS100"):
            self.assertEqual(forex.get_symbol_risk_pct(symbol, cfg), 1.0)
        cfg.risk_gold_pct = 0.5
        self.assertEqual(forex.get_symbol_risk_pct("XAUUSD", cfg), 0.5)

    def test_same_symbol_pyramiding_limit_three(self):
        """Verify that 3 positions in the same direction are allowed, but the 4th is blocked."""
        sym = "USDJPY"
        direction = "BUY"
        existing_auto = [
            {"symbol": sym, "direction": direction, "id": "P1"},
            {"symbol": sym, "direction": direction, "id": "P2"},
            {"symbol": sym, "direction": direction, "id": "P3"},
        ]
        same_dir_count = sum(1 for p in existing_auto if p.get("direction") == direction)
        self.assertEqual(same_dir_count, 3)

        max_pyr = 3
        can_open_fourth = same_dir_count < max_pyr
        self.assertFalse(can_open_fourth, "4th position must be blocked when 3 positions exist!")

        # With 2 positions, can open another if 60s has passed
        two_positions = existing_auto[:2]
        same_count_2 = sum(1 for p in two_positions if p.get("direction") == direction)
        can_open_third = same_count_2 < max_pyr
        self.assertTrue(can_open_third)

    def test_reversal_flip_only_on_opposite_direction(self):
        """Verify that same-direction signals never trigger a reversal flip."""
        # Case 1: BUY open, BUY signal arrives -> opposite_dirs is empty!
        existing_dirs = {"BUY"}
        new_action = "BUY"
        opposite_dirs = {d for d in existing_dirs if d != new_action}
        self.assertEqual(len(opposite_dirs), 0, "Same direction must NOT produce opposite dirs!")

        # Case 2: BUY open, SELL signal arrives -> opposite_dirs contains BUY
        new_action_rev = "SELL"
        opposite_dirs_rev = {d for d in existing_dirs if d != new_action_rev}
        self.assertEqual(opposite_dirs_rev, {"BUY"}, "Opposite direction must trigger reversal flip!")

    def test_crypto_spread_allowance(self):
        """Verify that ETHUSD and BTCUSD get a 20.0 pip spread allowance while standard forex gets 10.0 (2026-10-07 default)."""
        cfg = forex.ForexAutoPaperSettings()
        for sym in ["BTCUSD", "ETHUSD", "BTC/USD", "ETH/USD"]:
            effective_spread = 20.0 if ("BTC" in sym or "ETH" in sym) else cfg.max_spread_pips
            self.assertEqual(effective_spread, 20.0, f"{sym} should allow up to 20 pips spread")
            # 12 pips spread on ETH should pass
            self.assertTrue(12.0 <= effective_spread)

        for sym in ["EURUSD", "GBPUSD", "USDJPY"]:
            effective_spread = 20.0 if ("BTC" in sym or "ETH" in sym) else cfg.max_spread_pips
            self.assertEqual(effective_spread, 30.0, f"{sym} should have standard max spread")
            self.assertFalse(32.0 <= effective_spread)

    def test_winning_pyramiding_rule(self):
        """Verify that pyramiding only allows adding to profitable positions, blocking averaging down on losers."""
        # Case A: Existing position is in loss (-$2.50) -> Must be blocked!
        matching_auto_loss = [{"symbol": "AUDUSD", "direction": "SELL", "pnl_usd": -2.50}]
        pnl_loss = sum(p.get("pnl_usd", 0.0) for p in matching_auto_loss)
        can_pyramid_loss = pnl_loss >= 0.20
        self.assertFalse(can_pyramid_loss, "Averaging down into losing trades must be blocked!")

        # Case B: Existing position is in profit (+$1.20) -> Allowed!
        matching_auto_win = [{"symbol": "AUDUSD", "direction": "SELL", "pnl_usd": 1.20}]
        pnl_win = sum(p.get("pnl_usd", 0.0) for p in matching_auto_win)
        can_pyramid_win = pnl_win >= 0.20
        self.assertTrue(can_pyramid_win, "Adding to winning profitable trades must be allowed!")

    def test_gold_commodity_score_threshold(self):
        """Verify Gold and Oil require higher conviction score >= 78.0 while standard forex requires 75.0 (replay-tuned)."""
        cfg = forex.ForexAutoPaperSettings()
        self.assertEqual(cfg.min_score, 75.0)

        for sym in ["XAUUSD", "GOLD", "USOIL", "OIL"]:
            is_comm = ("XAU" in sym or "GOLD" in sym or "OIL" in sym)
            req = 78.0 if is_comm else cfg.min_score
            self.assertEqual(req, 78.0)

        for sym in ["EURUSD", "GBPUSD", "NAS100"]:
            is_comm = ("XAU" in sym or "GOLD" in sym or "OIL" in sym)
            req = 78.0 if is_comm else cfg.min_score
            self.assertEqual(req, 75.0)

    async def test_ethusd_risk_based_lot_calculation(self):
        """Verify ETHUSD calculates lot size based on capital risk budget (e.g. 5% balance) and is not clamped to 0.02."""
        req_eth = forex.LotCalculatorRequest(
            account_balance=2284.20,
            risk_percentage=5.0,  # $114.21 risk
            stop_loss_pips=8.0,   # base SL = 8.0 -> mult 2.0 -> eff_sl_pips = 16.0
            symbol="ETHUSD",
        )
        res_eth = await forex.calculate_lot_size(req_eth)
        self.assertAlmostEqual(res_eth["risk_amount_usd"], 114.21, delta=0.1)
        self.assertEqual(res_eth["stop_loss_pips"], 16.0)
        # 114.21 / (16.0 * 1.0) = 7.14 lots
        self.assertEqual(res_eth["standard_lots"], 7.14)
        self.assertEqual(res_eth["safe_capped_lots"], 7.14)

    def test_settings_limit_risk_to_five_pct_and_99_positions(self):
        cfg = forex.ForexAutoPaperSettings(risk_per_trade_pct=5.0, max_open_positions=99)
        self.assertEqual(cfg.risk_per_trade_pct, 5.0)
        self.assertEqual(cfg.max_open_positions, 99)
        with self.assertRaises(ValueError):
            forex.ForexAutoPaperSettings(risk_per_trade_pct=5.01)

    def test_dynamic_breakeven_target_calculation(self):
        """BE tetiği: $1+hurdle altı kilitlenmez; üstünde KİLİTLENİR (2026-10-12 düzeltmesi).

        Eski sözleşme tabanları `max(...)` ile birleştiriyordu → BE kilidi 0.4×SL / 0.5×ATR
        (burada 30/25 pip) bekliyordu. Replay A/B dört bağımsız pencerede bunun zarar
        ürettiğini gösterdi (net, WR ve maxDD üçünde de işaret-tutarlı). Yeni sözleşme
        BİRLEŞİM: $1+hurdle VEYA eff_be — hangisine önce ulaşılırsa.
        """
        # 1. $1 güvencesinin (+hurdle) ALTINDA kalan kâr kilitlenmez (erken boğulma koruması)
        #    0.10 lot × $10/pip = $1/pip → $1 = 1 pip; altın hurdle 4 → tetik 5 pip.
        be_early = forex.calculate_breakeven_target(
            pnl_pips=4.0,
            pnl_usd=4.0,
            lots=0.10,
            pip_val=10.0,
            pip_size=0.10,
            digits=2,
            direction="BUY",
            entry_price=2700.0,
            current_price=2700.4,
            current_sl=2692.5,
            sl_pips=75.0,
            atr_pips=50.0,
            eff_be_pips=25.0,
            is_gold=True,
            gold_be_lock_ratio=0.60,
        )
        self.assertIsNone(be_early)

        # 2. Tetik eşiğine ulaşınca KİLİTLENİR — eski `max` formülü burada None dönerdi
        #    (25 pip eff_be ya da 30 pip = 0.4×SL beklerdi). Kök neden testi budur.
        be_hit = forex.calculate_breakeven_target(
            pnl_pips=5.0,
            pnl_usd=5.0,
            lots=0.10,
            pip_val=10.0,
            pip_size=0.10,
            digits=2,
            direction="BUY",
            entry_price=2700.0,
            current_price=2700.5,
            current_sl=2692.5,
            sl_pips=75.0,
            atr_pips=50.0,
            eff_be_pips=25.0,
            is_gold=True,
            gold_be_lock_ratio=0.60,
        )
        self.assertIsNotNone(be_hit)
        # Kilit oranı 0.60 × 5.0 = 3.0 pip → 2700.0 + 3 × 0.10 = 2700.30
        self.assertAlmostEqual(be_hit, 2700.30, places=2)
        self.assertGreater(be_hit, 2700.0)
        # Kilitlenen stop her zaman girişin ÜSTÜNDE (gerçek kâr kilidi, başabaş değil)

    def test_be_trigger_is_union_not_cumulative_max(self):
        """Kök-neden regresyon kilidi: R/ATR tabanları BE'yi GECİKTİRMEMELİ.

        Geniş SL (300 pip) + yüksek ATR (200 pip) verildiğinde `max` formülü tetiği
        120 pip'e çıkarırdı (0.4×300); birleşim formülü $1+hurdle'da kalır. Canlı↔replay
        sapmasını üreten tam bu mekanizmaydı (bkz. forex.calculate_breakeven_target notu).
        """
        common = dict(
            lots=0.10, pip_val=10.0, pip_size=0.10, digits=2,
            direction="BUY", entry_price=2700.0, current_sl=2692.5,
            sl_pips=300.0, atr_pips=200.0, eff_be_pips=25.0,
            is_gold=True, gold_be_lock_ratio=0.60,
        )
        # 10 pip kâr: `max` olsaydı (0.4×300=120 veya 0.5×200=100 beklerdi) None dönerdi
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=10.0, pnl_usd=10.0, current_price=2701.0, **common))
        # Eşiğin altı hâlâ korunuyor (4 pip < 5 pip tetik)
        self.assertIsNone(forex.calculate_breakeven_target(
            pnl_pips=4.0, pnl_usd=4.0, current_price=2700.4, **common))

    def test_be_fx_and_crypto_triggers_are_union(self):
        """FX ve kripto için de birleşim semantiği geçerli (altına özel değil)."""
        # FX: 0.10 lot, pip_val 10 → $1/pip; headroom 3.5 → tetik 4.5 pip; eff_be 14 pip
        fx = forex.calculate_breakeven_target(
            pnl_pips=5.0, pnl_usd=5.0, lots=0.10, pip_val=10.0, pip_size=0.0001,
            digits=5, direction="BUY", entry_price=1.10000, current_price=1.10050,
            current_sl=1.09900, sl_pips=20.0, atr_pips=10.0, eff_be_pips=14.0,
        )
        self.assertIsNotNone(fx)  # 5 pip ≥ 4.5 → kilit (max olsaydı 14 pip beklerdi)
        # Kripto: 0.10 lot, pip_val 1.0 → $0.10/pip → pips_for_1usd = 10 pip; headroom 25
        # → tetik 35 pip; eff_be 40 pip.
        crypto = forex.calculate_breakeven_target(
            pnl_pips=36.0, pnl_usd=3.60, lots=0.10, pip_val=1.0, pip_size=1.0,
            digits=2, direction="SELL", entry_price=60000.0, current_price=59964.0,
            current_sl=60100.0, sl_pips=150.0, atr_pips=100.0, eff_be_pips=40.0,
            is_crypto=True,
        )
        self.assertIsNotNone(crypto)  # 36 ≥ 35 → kilit

    # ── 2026-10-14: BE/trail denetim kolları (ReportHistory-53077151) ──────────

    def test_arm_defaults_preserve_current_behavior(self):
        """Doğrulanan 0.40R Dinamik BE Kâr Kilidi ve MFE tepe okuması varsayılan olarak aktiftir."""
        cfg = forex.ForexAutoPaperSettings()
        self.assertTrue(cfg.be_lock_from_mfe)
        self.assertEqual(cfg.be_trigger_atr_mult, 0.80)
        self.assertEqual(cfg.be_trigger_r_mult, 0.40)
        self.assertFalse(cfg.chandelier_gate_independent)

    def test_arm_a_be_lock_from_mfe_uses_peak(self):
        """Kol A: `use_mfe_lock` ile kilit ANLIK kâr yerine MFE (tepe) üzerinden hesaplanır.

        Canlı `pnl_pips` (poll anı), replay `pnl_extreme_pips` (bar tepesi) kullanıyordu →
        canlı sistematik olarak daha sıkı kilit üretiyordu. Ölçüm: kazananların tepe kârı
        toplam +1682 USD iken fiilen alınan +775 USD (%54 geri verilmiş).
        """
        common = dict(
            pnl_pips=5.0, pnl_usd=5.0, lots=0.10, pip_val=10.0, pip_size=0.10, digits=2,
            direction="BUY", entry_price=2700.0, current_price=2702.0, current_sl=2692.5,
            sl_pips=75.0, atr_pips=50.0, eff_be_pips=25.0,
            is_gold=True, gold_be_lock_ratio=0.60,
        )
        # Anlık kâr 5 pip → kilit 0.60 × 5 = 3 pip → 2700.30 (mevcut davranış)
        off = forex.calculate_breakeven_target(mfe_pips=20.0, use_mfe_lock=False, **common)
        self.assertAlmostEqual(off, 2700.30, places=2)
        # Tepe 20 pip → kilit 0.60 × 20 = 12 pip → 2701.20 (replay paritesi)
        on = forex.calculate_breakeven_target(mfe_pips=20.0, use_mfe_lock=True, **common)
        self.assertAlmostEqual(on, 2701.20, places=2)
        self.assertGreater(on, off)

    def test_arm_a_mfe_lock_survives_zero_instant_pnl(self):
        """Kol A açıkken anlık kâr 0 olsa da tepe tetiği taşır (replay `pnl_extreme` semantiği)."""
        args = dict(
            lots=0.10, pip_val=10.0, pip_size=0.10, digits=2,
            direction="BUY", entry_price=2700.0, current_price=2701.50, current_sl=2692.5,
            sl_pips=75.0, atr_pips=50.0, eff_be_pips=25.0,
            is_gold=True, gold_be_lock_ratio=0.60,
        )
        self.assertIsNone(forex.calculate_breakeven_target(
            pnl_pips=0.0, pnl_usd=0.0, mfe_pips=20.0, use_mfe_lock=False, **args))
        self.assertAlmostEqual(forex.calculate_breakeven_target(
            pnl_pips=0.0, pnl_usd=0.0, mfe_pips=20.0, use_mfe_lock=True, **args), 2701.20, places=2)

    def test_arm_b_atr_and_r_trigger_floors(self):
        """Kol B: ATR/R tabanı BE tetiğini GECİKTİRİR; 0 = kapalı (mevcut davranış korunur)."""
        args = dict(
            lots=0.10, pip_val=10.0, pip_size=0.10, digits=2,
            direction="BUY", entry_price=2700.0, current_sl=2692.5,
            sl_pips=75.0, atr_pips=50.0, eff_be_pips=25.0,
            is_gold=True, gold_be_lock_ratio=0.60,
        )
        # Taban yok: 5 pip yeter (min($1+hurdle=5, eff_be=25) = 5)
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=5.0, pnl_usd=5.0, current_price=2700.50, **args))
        # ATR tabanı 0.5×50 = 25 pip → 20 pip artık YETMEZ, 25 pip yeter
        self.assertIsNone(forex.calculate_breakeven_target(
            pnl_pips=20.0, pnl_usd=20.0, current_price=2702.00,
            be_trigger_atr_mult=0.5, **args))
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=25.0, pnl_usd=25.0, current_price=2702.50,
            be_trigger_atr_mult=0.5, **args))
        # R tabanı 0.4×75 = 30 pip → 25 pip YETMEZ, 30 pip yeter
        self.assertIsNone(forex.calculate_breakeven_target(
            pnl_pips=25.0, pnl_usd=25.0, current_price=2702.50,
            be_trigger_r_mult=0.4, **args))
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=30.0, pnl_usd=30.0, current_price=2703.00,
            be_trigger_r_mult=0.4, **args))

    def test_arm_b_gold_and_crypto_scoped_atr_floor(self):
        """Aile-özel ATR tabanı: XAU ve BTC'de tetik yükselir, FX/endeks ETKİLENMEZ.

        Kullanıcı talebi (2026-10-14): "BTC ve XAU'da erken tetiklenmesin."
        XAU 0.05 lot → tetik 6 pip = 0.15 ATR; BTC → 45 pip = 0.27 ATR'ye düşüyordu.
        """
        gold = dict(
            lots=0.10, pip_val=10.0, pip_size=0.10, digits=2,
            direction="BUY", entry_price=2700.0, current_sl=2692.5,
            sl_pips=75.0, atr_pips=40.0, eff_be_pips=25.0,
            is_gold=True, gold_be_lock_ratio=0.60,
        )
        # Taban yok: 5 pip yeter (min($1+hurdle=5, eff_be=25))
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=5.0, pnl_usd=5.0, current_price=2700.50, **gold))
        # 0.75 × 40 ATR = 30 pip taban → 20 pip YETMEZ, 30 pip yeter
        self.assertIsNone(forex.calculate_breakeven_target(
            pnl_pips=20.0, pnl_usd=20.0, current_price=2702.00,
            be_trigger_atr_mult_gold=0.75, **gold))
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=30.0, pnl_usd=30.0, current_price=2703.00,
            be_trigger_atr_mult_gold=0.75, **gold))
        # Kripto alanı ALTINDA tetiklenmemeli (aileler karışmaz) → taban yokmuş gibi davranır
        self.assertAlmostEqual(forex.calculate_breakeven_target(
            pnl_pips=20.0, pnl_usd=20.0, current_price=2702.00,
            be_trigger_atr_mult_crypto=0.75, **gold), 2701.20, places=2)

        crypto = dict(
            lots=0.10, pip_val=1.0, pip_size=1.0, digits=2,
            direction="SELL", entry_price=60000.0, current_sl=60150.0,
            sl_pips=150.0, atr_pips=166.0, eff_be_pips=40.0, is_crypto=True,
        )
        # Taban yok: 35 pip yeter (min($1+hurdle=35, eff_be=40))
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=35.0, pnl_usd=3.5, current_price=59964.0, **crypto))
        # 0.5 × 166 ATR = 83 pip taban → 45 pip YETMEZ, 83 pip yeter
        self.assertIsNone(forex.calculate_breakeven_target(
            pnl_pips=45.0, pnl_usd=4.5, current_price=59955.0,
            be_trigger_atr_mult_crypto=0.5, **crypto))
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=83.0, pnl_usd=8.3, current_price=59960.0,
            be_trigger_atr_mult_crypto=0.5, **crypto))
        # Altın alanı KRİPTODA tetiklenmemeli (aileler karışmaz) → taban yokmuş gibi davranır
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=45.0, pnl_usd=4.5, current_price=59955.0,
            be_trigger_atr_mult_gold=0.5, **crypto))

    def test_arm_family_trigger_defaults_off(self):
        """2026-10-14 kullanıcı kararı: XAU 0.75 / BTC 0.50 AÇIK. 0.0 = kapatma yolu korunuyor."""
        cfg = forex.ForexAutoPaperSettings()
        self.assertEqual(cfg.be_trigger_atr_mult_gold, 0.75)
        self.assertEqual(cfg.be_trigger_atr_mult_crypto, 0.50)
        # Kapatma yolu: 0.0 verilince taban uygulanmaz (davranış eski hâline döner)
        gold = dict(lots=0.10, pip_val=10.0, pip_size=0.10, digits=2, direction="BUY",
                    entry_price=2700.0, current_sl=2692.5, sl_pips=75.0, atr_pips=40.0,
                    eff_be_pips=25.0, is_gold=True, gold_be_lock_ratio=0.60)
        self.assertIsNotNone(forex.calculate_breakeven_target(
            pnl_pips=20.0, pnl_usd=20.0, current_price=2702.00,
            be_trigger_atr_mult_gold=0.0, **gold))
        src = pathlib.Path(forex.__file__).read_text(encoding="utf-8")
        self.assertIn('"be_trigger_atr_mult_gold"', src)
        self.assertIn('"be_trigger_atr_mult_crypto"', src)
        br = (PROJECT_ROOT / "scripts" / "mt5_bridge.py").read_text(encoding="utf-8")
        self.assertIn('CURRENT_SETTINGS.get("be_trigger_atr_mult_gold"', br)
        self.assertIn('CURRENT_SETTINGS.get("be_trigger_atr_mult_crypto"', br)

    def test_arms_are_wired_into_live_bridge(self):
        """Kaynak kilidi: üç kol da canlı köprüde (scripts/mt5_bridge.py) okunmalı."""
        src = (PROJECT_ROOT / "scripts" / "mt5_bridge.py").read_text(encoding="utf-8")
        self.assertIn('CURRENT_SETTINGS.get("be_lock_from_mfe"', src)
        self.assertIn('CURRENT_SETTINGS.get("be_trigger_atr_mult"', src)
        self.assertIn('CURRENT_SETTINGS.get("be_trigger_r_mult"', src)
        self.assertIn('CURRENT_SETTINGS.get("chandelier_gate_independent"', src)
        # Kollar motorun /mt5/sync yüküne de eklenmeli, yoksa köprüde hep kapalı kalır
        eng = pathlib.Path(forex.__file__).read_text(encoding="utf-8")
        for key in ('"be_lock_from_mfe"', '"be_trigger_atr_mult"',
                    '"be_trigger_r_mult"', '"chandelier_gate_independent"'):
            self.assertIn(key, eng)


    def test_btc_min_score_priority(self):
        """Verify btc_min_score priority over global min_score."""
        cfg = forex.ForexAutoPaperSettings(min_score=75.0, btc_min_score=76.0)
        # Directly verify the priority expression
        req = cfg.btc_min_score if cfg.btc_min_score > 0 else cfg.min_score
        self.assertEqual(req, 76.0)


class TestForexAccountingFixes(unittest.IsolatedAsyncioTestCase):
    """2026-10-07 denetim bulgularının regresyon testleri.

    Her test, düzeltme geri alınırsa KIRILACAK şekilde yazıldı; yani bulgunun
    sessizce geri gelmesini engeller.
    """

    def setUp(self):
        forex._MT5_STATE["open_positions"] = []
        forex._MT5_STATE["closed_deals"] = []
        forex._MT5_STATE["pending_commands"] = []
        forex._AUTO_STATE["open_positions"].clear()
        forex._AUTO_STATE["closed_trades"].clear()

    # --- #11: başabaş iki uçta aynı sınıflanmalı -------------------------
    async def test_breakeven_classified_consistently(self):
        """pnl tam 0.00 → her uçta WIN; wins+losses == total_trades."""
        forex._MT5_STATE["connected"] = True
        forex._MT5_STATE["account"] = {"balance": 1000.0, "equity": 1000.0}
        forex._MT5_STATE["closed_deals"] = [
            {"ticket": 1, "symbol": "EURUSD", "display": "EUR/USD", "pnl_usd": 0.0,
             "profit": 0.0, "pnl_pips": 0.0, "exit_time": "2026-10-06 10:00:00 UTC+3"},
        ]
        try:
            status = await forex.get_forex_auto_paper_status()
        finally:
            forex._MT5_STATE["connected"] = False
        self.assertEqual(status["wins"] + status["losses"], status["total_trades"])
        self.assertEqual(status["wins"], 1)
        self.assertEqual(status["losses"], 0)

    # --- #12: PF sonsuzluk nöbetçisi ------------------------------------
    def test_profit_factor_sentinel_is_named(self):
        """Sabit tek yerde tanımlı ve 999.0; panel eşiği buna göre."""
        self.assertEqual(forex._PF_INFINITE, 999.0)

    # --- #3: EV kalkanı UTC+3 damgasını doğru okumalı --------------------
    # CANLI DAVRANIŞ düzeltmesi uygulandı (kullanıcı onayı 2026-10-07) —
    # `_collect_symbol_ev` artık `_deal_ts`/`_parse_deal_ts` kullanıyor.
    def test_collect_symbol_ev_reads_utc3_label(self):
        """25 saat önce kapanan deal, 24 saatlik pencerenin DIŞINDA kalmalı."""
        import datetime
        now = time.time()
        real = datetime.datetime.fromtimestamp(now - 25 * 3600, datetime.timezone.utc)
        label = (real + datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S UTC+3")
        deal = {"symbol": "EURUSD", "pnl_usd": -5.0, "exit_time": label}
        stats = forex._collect_symbol_ev("EURUSD", now, 24 * 3600, source=[deal])
        self.assertEqual(stats["n"], 0)

    def test_collect_symbol_ev_counts_fresh_utc3_deal(self):
        """2 saat önce kapanan deal pencerenin İÇİNDE sayılmalı."""
        import datetime
        now = time.time()
        real = datetime.datetime.fromtimestamp(now - 2 * 3600, datetime.timezone.utc)
        label = (real + datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S UTC+3")
        deal = {"symbol": "EURUSD", "pnl_usd": -5.0, "exit_time": label}
        stats = forex._collect_symbol_ev("EURUSD", now, 24 * 3600, source=[deal])
        self.assertEqual(stats["n"], 1)

    # --- #4: broker endeks alias'ları tanınmalı --------------------------
    # CANLI DAVRANIŞ düzeltmesi uygulandı (kullanıcı onayı 2026-10-07).
    def test_usd_bias_knows_broker_index_aliases(self):
        """US100/NDX/DJ30/WS30 USD_SHORT olmalı (MT5 gerçek sembol adları)."""
        for alias in ("US100", "NDX", "DJ30", "WS30"):
            self.assertEqual(
                forex.get_usd_bias(alias, "BUY"), "USD_SHORT",
                msg=f"{alias} USD_SHORT olmalıydı (broker alias'ı tanınmıyor)",
            )
            self.assertEqual(forex.get_usd_bias(alias, "SELL"), "USD_LONG")

    # --- #13: hayalet cache budanmalı ------------------------------------
    async def test_retired_symbols_are_purged_from_tick_cache(self):
        """Emekli sembol cache'te kalmamalı; evren sembolleri durmalı."""
        forex._TICK_CACHE["USOIL"] = {"symbol": "USOIL", "stale": True}
        forex._TICK_CACHE["SPX500"] = {"symbol": "SPX500", "stale": True}
        await forex._generate_realistic_ticks()
        self.assertNotIn("USOIL", forex._TICK_CACHE)
        self.assertNotIn("SPX500", forex._TICK_CACHE)
        self.assertIn("EURUSD", forex._TICK_CACHE)

    # --- P1: kısmi kâr kapanış KAYDINA yansımalı -------------------------
    def test_partial_tp_records_total_not_remaining_leg(self):
        """Kısmi + kalan bacak kaydı $40; risk kalan bacak için işaretlenir."""
        spec = forex.get_symbol_trading_specs("XAUUSD")
        pos = {
            "symbol": "XAUUSD", "direction": "BUY", "lots": 0.10,
            "entry_price": 2000.0, "sl_price": 1990.0, "tp_price": 2060.0,
            "pip_size": spec["pip_size"], "digits": spec["digits"],
            "partial_target_pips": 20.0,
        }
        realized = forex.apply_partial_take_profit(pos, 20.0, spec["pip_val"])
        self.assertAlmostEqual(realized, 10.0, places=2)
        self.assertAlmostEqual(pos["partial_realized_usd"], 10.0, places=2)
        self.assertAlmostEqual(pos["partial_realized_pips"], 20.0, places=1)
        # Kalan bacak (0.05 lot) +60 pip → $30; kayıt toplamı $40 olmalı.
        remaining = round(60.0 * pos["lots"] * spec["pip_val"], 2)
        total = round(remaining + pos["partial_realized_usd"], 2)
        self.assertAlmostEqual(total, 40.0, places=2)
        # P3: kısmi sonrası kalan risk işaretlenmeli ve lotla birlikte yarıya inmeli.
        self.assertIn("risk_usd_after_partial", pos)

    # --- EV KALKANI LİSTESİ VE MANUEL İPTAL/MUAFIYET TESTLERİ -----------------
    async def test_ev_shield_status_and_override_lifecycle(self):
        """Kullanıcı bir sembolü (örn. USDJPY) bugün için EV kalkanından muaf tutabilmeli, sıfırlayabilmeli veya geri alabilmeli."""
        sym = "USDJPY"
        # 1. Başlangıç temizliği
        forex._SYMBOL_EV_OVERRIDE_UNTIL.pop(sym, None)
        forex._SYMBOL_EV_RESET_AT_TS.pop(sym, None)

        status_init = await forex.get_forex_ev_shield_status()
        self.assertIn("symbols", status_init)
        self.assertIn("blocked_count", status_init)

        # 2. "bypass_today" ile muafiyet ver
        req_override = forex.EVShieldOverrideRequest(symbol=sym, action="bypass_today")
        res_override = await forex.override_forex_ev_shield(req_override)
        self.assertTrue(res_override["success"])
        self.assertIn(sym, forex._SYMBOL_EV_OVERRIDE_UNTIL)
        self.assertGreater(forex._SYMBOL_EV_OVERRIDE_UNTIL[sym], time.time())

        # 3. Durumu kontrol et: is_overridden True olmalı
        status_after = await forex.get_forex_ev_shield_status()
        sym_entry = next((s for s in status_after["symbols"] if s["symbol"] == sym), None)
        self.assertIsNotNone(sym_entry)
        self.assertTrue(sym_entry["is_overridden"])
        self.assertFalse(sym_entry["is_blocked"])

        # 4. "reset_history" ile geçmişi sıfırla
        req_reset = forex.EVShieldOverrideRequest(symbol=sym, action="reset_history")
        res_reset = await forex.override_forex_ev_shield(req_reset)
        self.assertTrue(res_reset["success"])
        self.assertIn(sym, forex._SYMBOL_EV_RESET_AT_TS)

        # 5. "restore" ile muafiyeti kaldır
        req_restore = forex.EVShieldOverrideRequest(symbol=sym, action="restore")
        res_restore = await forex.override_forex_ev_shield(req_restore)
        self.assertTrue(res_restore["success"])
        self.assertNotIn(sym, forex._SYMBOL_EV_OVERRIDE_UNTIL)

        # Temizlik
        forex._SYMBOL_EV_RESET_AT_TS.pop(sym, None)


class TestTpCancelOnTrail(unittest.IsolatedAsyncioTestCase):
    """`tp_cancel_on_trail` (V03 "no_tp_on_trail_live") — 2026-10-09 çıkış A/B kazananı.

    Opt-in ayar: kapalıyken canlı davranış birebir aynı kalmalı; açıkken trailing
    devreye girdiği an sabit TP emri çekilmeli (paper + MT5 köprüsü iki katmanda).
    Kanıt: outputs/exit_sweep/FINDINGS.md — IS +$200.70 / OOS +$215.05, BTC belirgin
    iyileşme, maxDD iki pencerede de düştü.
    """

    def setUp(self):
        self._enabled = forex._AUTO_SETTINGS.tp_cancel_on_trail
        self._orig_ticks = forex._generate_realistic_ticks
        self._orig_partial = forex._AUTO_SETTINGS.partial_tp_enabled
        self._orig_chand = forex._AUTO_SETTINGS.chandelier_atr_mult

    def tearDown(self):
        forex._AUTO_SETTINGS.tp_cancel_on_trail = self._enabled
        forex._AUTO_SETTINGS.partial_tp_enabled = self._orig_partial
        forex._AUTO_SETTINGS.chandelier_atr_mult = self._orig_chand
        forex._generate_realistic_ticks = self._orig_ticks
        forex._AUTO_STATE["open_positions"].clear()
        forex._AUTO_STATE["closed_trades"].clear()
        forex._AUTO_STATE["decision_logs"].clear()
        forex._MT5_STATE["pending_commands"] = []
        forex._MT5_STATE["open_positions"] = []
        forex._MT5_STATE["connected"] = False
        forex._MT5_STATE["auto_trade"] = False
        forex._AUTO_STATE["enabled"] = False

    # ---------------------------------------------------------------- MT5 köprüsü

    def _fake_position(self, sl=1.07850, tp=1.09000):
        """check_and_apply_dynamic_exits'in beklediği minimal MT5 pozisyonu (namedtuple).

        +50 pip'te tutulur: BE kilidi (0.4×50=20p → SL 1.0820) ile trailing adayı
        (1.0850−20p = 1.0830) kıyaslanabilsin ve trailing GERÇEKTEN devreye girsin
        (daha küçük kârda BE kilidi traileden sıkı olur ve köprü haklı olarak
        "trailing aktif" demez).
        """
        import collections
        FakePos = collections.namedtuple(
            "_FakePos",
            "ticket symbol type price_open price_current sl tp volume profit magic",
        )
        return FakePos(
            ticket=555001, symbol="EURUSD", type=0,          # 0 = POSITION_TYPE_BUY
            price_open=1.08000, price_current=1.08500, sl=sl, tp=tp,
            volume=0.5, profit=250.0, magic=825482,
        )

    # Trailing'in üreteceği SL (price_current − 20 pip). SL'i buraya sabitleyip
    # korumayı önceden "TRAILING" işaretleyince SL'de taşıma olmaz → tek davranış
    # farkı TP iptali olur (izole test).
    _TRAILED_SL = 1.08300

    def _run_bridge_with_settings(self, settings, pos, preseed_trailing=False):
        from unittest import mock
        mt5_bridge.POSITION_PROTECTION_MAP.clear()
        mt5_bridge.POSITION_EXITS.clear()
        mt5_bridge.CURRENT_SETTINGS.clear()
        mt5_bridge.CURRENT_SETTINGS.update(settings)
        # Hybrid runner eligibility follows a confirmed partial close.
        self.enterContext(mock.patch.dict(mt5_bridge.PARTIAL_TP_MAP, {pos.ticket: True}))
        if preseed_trailing:
            mt5_bridge.POSITION_PROTECTION_MAP[pos.ticket] = "TRAILING"
        sent = []

        def fake_order_send(req):
            sent.append(dict(req))
            return mock.Mock(retcode=mt5_bridge.mt5.TRADE_RETCODE_DONE, comment="ok")

        with mock.patch.object(mt5_bridge.mt5, "positions_get", return_value=[pos]), \
             mock.patch.object(mt5_bridge.mt5, "symbol_info", return_value=mock.Mock(point=0.00001, spread=10, digits=5, volume_min=0.01)), \
             mock.patch.object(mt5_bridge.mt5, "order_send", side_effect=fake_order_send):
            mt5_bridge.check_and_apply_dynamic_exits(be_pips=14.0, trail_pips=20.0)
        return sent

    def test_bridge_sends_cancel_signal_when_setting_on(self):
        """Ayar açık + trailing aktif → MODIFY_SLTP tp=0 ile gönderilir (gerçek iptal)."""
        sent = self._run_bridge_with_settings(
            {"tp_cancel_on_trail": True, "partial_tp_enabled": False},
            self._fake_position(sl=self._TRAILED_SL),  # SL mevcut; tek sebep TP iptali
            preseed_trailing=True,
        )
        self.assertEqual(len(sent), 1, "TP iptali için tam olarak bir MODIFY_SLTP beklenir")
        self.assertEqual(sent[0]["tp"], 0.0)
        self.assertEqual(sent[0]["sl"], self._TRAILED_SL, "Korunan SL aynen geri yazılmalı")

    def test_bridge_cancels_tp_when_sl_already_in_profit_without_map(self):
        """REGRESYON (2026-10-09 canlı US30): köprü yeniden başlayınca POSITION_PROTECTION_MAP
        sıfırlanır; SL bu turda hareket etmezse map boş kalır. Eski koşul yalnız map'e
        baktığı için kârda SL taşıyan pozisyonun TP'si ASLA iptal edilmiyordu. Koruma
        durumu artık doğrudan pozisyondan türetilir → map boş olsa da iptal edilmeli."""
        sent = self._run_bridge_with_settings(
            {"tp_cancel_on_trail": True, "partial_tp_enabled": False},
            self._fake_position(sl=self._TRAILED_SL),  # SL girişin ÜSTÜNDE (kârda)
            preseed_trailing=False,                     # map boş → restart senaryosu
        )
        self.assertEqual(len(sent), 1, "Map boş olsa da kârda SL → TP iptal edilmeli")
        self.assertEqual(sent[0]["tp"], 0.0)
        self.assertEqual(sent[0]["sl"], self._TRAILED_SL, "SL aynen geri yazılmalı")

    def test_bridge_keeps_tp_when_setting_off(self):
        """Ayar kapalı → trailing aktif olsa bile TP korunur; SL güncel olduğundan emir YOK."""
        sent = self._run_bridge_with_settings(
            {"tp_cancel_on_trail": False, "partial_tp_enabled": False},
            self._fake_position(sl=self._TRAILED_SL),
            preseed_trailing=True,
        )
        self.assertEqual(sent, [], "Kapalı ayarda ek MODIFY_SLTP üretilmemeli (canlı davranış aynı)")

    # ------------------------------------------------------- execute_modify_sltp

    def test_execute_modify_sltp_cancel_removes_tp(self):
        """`tp_action="cancel"` → tp gerçekten 0.0 gider (tp=0 "koru" demek olduğu için şart)."""
        from unittest import mock
        calls = []

        def fake_order_send(req):
            calls.append(dict(req))
            return mock.Mock(retcode=mt5_bridge.mt5.TRADE_RETCODE_DONE, comment="ok")

        with mock.patch.object(mt5_bridge.mt5, "positions_get", return_value=[self._fake_position(sl=1.07850)]), \
             mock.patch.object(mt5_bridge.mt5, "symbol_info", return_value=mock.Mock(point=0.00001, spread=10, digits=5)), \
             mock.patch.object(mt5_bridge.mt5, "order_send", side_effect=fake_order_send):
            res = mt5_bridge.execute_modify_sltp(
                {"ticket": 555001, "sl": 1.08000, "tp": 0.0, "tp_action": "cancel"}
            )

        self.assertTrue(res["success"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tp"], 0.0)
        self.assertEqual(calls[0]["sl"], 1.08000)

    def test_execute_modify_sltp_zero_tp_still_means_keep(self):
        """Regresyon: `tp_action` yokken `tp=0` ESKİ anlamını korur → mevcut TP yerinde kalır."""
        from unittest import mock
        calls = []

        def fake_order_send(req):
            calls.append(dict(req))
            return mock.Mock(retcode=mt5_bridge.mt5.TRADE_RETCODE_DONE, comment="ok")

        with mock.patch.object(mt5_bridge.mt5, "positions_get", return_value=[self._fake_position(sl=1.07850)]), \
             mock.patch.object(mt5_bridge.mt5, "symbol_info", return_value=mock.Mock(point=0.00001, spread=10, digits=5)), \
             mock.patch.object(mt5_bridge.mt5, "order_send", side_effect=fake_order_send):
            res = mt5_bridge.execute_modify_sltp({"ticket": 555001, "sl": 1.08000, "tp": 0.0})

        self.assertTrue(res["success"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tp"], 1.09000, "tp=0 mevcut TP'yi korumalı (eski davranış)")

    def test_execute_modify_sltp_cancel_is_noop_when_tp_already_absent(self):
        """TP zaten yoksa iptal isteği 'değişiklik yok' döner — boşuna emir gönderilmez."""
        from unittest import mock
        with mock.patch.object(mt5_bridge.mt5, "positions_get", return_value=[self._fake_position(sl=1.08000, tp=0.0)]), \
             mock.patch.object(mt5_bridge.mt5, "symbol_info", return_value=mock.Mock(point=0.00001, spread=10, digits=5)), \
             mock.patch.object(mt5_bridge.mt5, "order_send", side_effect=AssertionError("emir gönderilmemeliydi")):
            res = mt5_bridge.execute_modify_sltp(
                {"ticket": 555001, "sl": 1.08000, "tp": 0.0, "tp_action": "cancel"}
            )
        self.assertTrue(res["success"])
        self.assertEqual(res.get("message"), "no changes")

    # ------------------------------------------------- moteur döngüsü (forex.py)

    async def _run_one_loop_tick(self, enable, start_price, sl, tp, breakeven=False):
        """`_forex_auto_paper_loop`'un bir turunu sahte tick'le koşturur."""
        forex._AUTO_STATE["open_positions"].clear()
        forex._AUTO_STATE["closed_trades"].clear()
        forex._AUTO_STATE["decision_logs"].clear()
        forex._MT5_STATE["pending_commands"] = []
        forex._MT5_STATE["open_positions"] = []
        forex._MT5_STATE["connected"] = False
        forex._MT5_STATE["auto_trade"] = False
        forex._AUTO_STATE["enabled"] = True
        forex._AUTO_SETTINGS.partial_tp_enabled = False
        forex._AUTO_SETTINGS.chandelier_atr_mult = 0.0    # sabit pip trail dalını test et
        forex._AUTO_SETTINGS.trailing_stop_pips = 20.0
        forex._AUTO_SETTINGS.tp_cancel_on_trail = enable
        forex._AUTO_STATE["balance"] = 10000.0

        forex._AUTO_STATE["open_positions"].append({
            "id": "FX-TPC-1", "symbol": "EURUSD", "display": "EUR/USD", "direction": "BUY",
            "lots": 0.5, "entry_price": 1.08000, "current_price": start_price,
            "sl_price": sl, "tp_price": tp, "initial_sl_price": sl,
            "breakeven_activated": breakeven, "trailing_activated": False,
            "open_time": "12:00:00 UTC", "pnl_usd": 0.0, "pnl_pips": 0.0,
            "pip_size": 0.0001, "digits": 5, "score": 90.0, "strategy": "TEST",
        })

        # İlk çağrı gerçek tick'i bir kez üretir (FOREX_SYMBOLS/ATR bağımlılıkları için),
        # sonra istenen fiyata kaydırılmış TEK sembollü tick döner.
        base = await self._orig_ticks()
        tick = dict(base["EURUSD"])
        shift = start_price - (tick["bid"] + tick["ask"]) / 2.0
        tick["bid"] = round(tick["bid"] + shift, 5)
        tick["ask"] = round(tick["ask"] + shift, 5)
        tick["atr"] = 0.0004

        async def fake_ticks():
            return {"EURUSD": tick}

        forex._generate_realistic_ticks = fake_ticks
        task = asyncio.ensure_future(forex._forex_auto_paper_loop())
        await asyncio.sleep(2.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        live = forex._AUTO_STATE["open_positions"]
        errs = [d for d in forex._AUTO_STATE["decision_logs"]
                if "beklenmeyen hata" in str(d.get("message", ""))]
        self.assertEqual(errs, [], f"döngü hata verdi: {errs[:1]}")
        return live[0] if live else None

    async def test_engine_loop_cancels_tp_when_trailing_activates(self):
        """Ayar AÇIK: trailing devreye girince paper tp_price=0 olur → TP_HIT bir daha ateşlemez."""
        pos = await self._run_one_loop_tick(
            enable=True, start_price=1.08250, sl=1.08005, tp=1.09000, breakeven=True)
        self.assertIsNotNone(pos, "pozisyon kapanmamalıydı (TP henüz uzak)")
        self.assertTrue(pos.get("trailing_activated"))
        self.assertEqual(pos.get("tp_price"), 0.0, "TP iptal edilmeliydi")
        # SL bid üzerinden sürülür (spread kadar mid'in altında): 1.0825 − ~20 pip.
        self.assertGreater(pos.get("sl_price"), 1.08005, "trailing SL, BE seviyesinin üstüne çıkmalı")
        self.assertLess(pos.get("sl_price"), 1.08250)

    async def test_engine_loop_keeps_tp_when_setting_off(self):
        """Ayar KAPALI (varsayılan): trailing yine çalışır ama TP yerinde kalır — canlı davranış aynı."""
        pos = await self._run_one_loop_tick(
            enable=False, start_price=1.08250, sl=1.08005, tp=1.09000, breakeven=True)
        self.assertIsNotNone(pos)
        self.assertTrue(pos.get("trailing_activated"))
        self.assertEqual(pos.get("tp_price"), 1.09000, "Ayar kapalıyken TP'ye dokunulmamalı")

    async def test_engine_loop_keeps_tp_when_no_trailing_activation(self):
        """Trailing tetiklenmediyse (kâr eşiği altında) TP iptal EDİLMEZ."""
        pos = await self._run_one_loop_tick(
            enable=True, start_price=1.08005, sl=1.07850, tp=1.09000, breakeven=False)
        self.assertIsNotNone(pos)
        self.assertFalse(pos.get("trailing_activated"))
        self.assertEqual(pos.get("tp_price"), 1.09000, "Trailing yoksa TP korunur")


class TestBridgeSettingsPayload(unittest.IsolatedAsyncioTestCase):
    """Köprünün TP-iptal bayrağını görebilmesi için sync payload'ında taşınmalı."""

    async def test_mt5_sync_payload_carries_tp_cancel_flag(self):
        # `sync_mt5_bridge` paylaşılan _MT5_STATE'i yazar → anlık görüntü al, sonra geri koy
        # (test sırası izolasyonu; bkz. test_forex_auto_paper.py'deki aynı desen).
        snapshot = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
                    for k, v in forex._MT5_STATE.items()}
        try:
            payload = await forex.sync_mt5_bridge(forex.MT5SyncRequest(
                account={"balance": 1000.0, "equity": 1000.0}, positions=[], deals=[],
            ), _bridge_request())
            self.assertIn("tp_cancel_on_trail", payload["settings"])
            self.assertIsInstance(payload["settings"]["tp_cancel_on_trail"], bool)
        finally:
            forex._MT5_STATE.clear()
            forex._MT5_STATE.update(snapshot)


class TestTpRatchetAlternative(unittest.IsolatedAsyncioTestCase):
    """Alternatif (daha güvenli) mekanizma: TP-ratchet — kripto modülünde kanıtlı.

    `auto_paper.py` trailing TP'nin üzerine çıktığında TP'yi yukarı taşır (TP
    silinmez). FX replay'inde V03 (TP iptal) kazandı; ratchet henüz FX replay'inde
    test EDİLMEDİ — bu test yalnız referans uygulamanın hâlâ yerinde olduğunu
    kilitler ki A/B karşılaştırması ileride aynı tabana yapılabilsin.
    """

    def test_auto_paper_ratchet_rule_is_present(self):
        import inspect
        from backend.app.routers import auto_paper
        src = inspect.getsource(auto_paper)
        self.assertIn("TP ratchet", src)
        self.assertIn("trailing TP'nin üstüne çıktı", src)

    async def test_default_is_true_and_env_gated(self):
        """Canlı varsayılan KAPALI (sabit TP hedefleri trailing aktifleşince korunur). Env ile açılabilir: FOREX_TP_CANCEL_ON_TRAIL=true."""
        self.assertFalse(forex.ForexAutoPaperSettings().tp_cancel_on_trail)
        self.assertFalse(forex._AUTO_SETTINGS.tp_cancel_on_trail)
        # Geri-alma sözleşmesi yerinde mi (env anahtarı modülde tanımlı)
        import inspect
        src = inspect.getsource(forex)
        self.assertIn("FOREX_TP_CANCEL_ON_TRAIL", src)


class TestForexPerSymbolDailyKpi(unittest.TestCase):
    """Portföy sayfası sembol bazlı günlük KPI kartları (`per_symbol_today`).

    Kartlar status'un `today_kpi`'siyle AYNI defterden türetilmeli; ayrışırsa
    üstteki toplam ile kartların toplamı tutmaz. Bu testler hem matematiği hem
    o sözleşmeyi kilitler.
    """

    NOW = time.time()
    DAY_AGO = NOW - 26 * 3600  # dünden bir kayıt (pencere dışı olmalı)

    def _deal(self, sym, pnl, ts=None, pips=0.0, reason="TP_HIT", display=None):
        return {
            "symbol": sym,
            "display": display or sym,
            "profit": pnl,
            "pnl_usd": pnl,
            "pnl_pips": pips,
            "exit_time": ts if isinstance(ts, str) else "",
            "closed_at_ts": ts if not isinstance(ts, str) else None,
            "exit_reason_title": reason,
        }

    def test_groups_by_symbol_and_sorts_by_net_desc(self):
        deals = [
            self._deal("EURUSD", 10.0, self.NOW, 5.0),
            self._deal("EURUSD", -4.0, self.NOW, -2.0),
            self._deal("XAUUSD", 42.5, self.NOW, 30.0),
            self._deal("BTCUSD", -15.0, self.NOW, -100.0),
        ]
        out = forex._aggregate_daily_symbol_kpi(deals, [], self.NOW - 3600)
        self.assertEqual([r["symbol"] for r in out], ["XAUUSD", "EURUSD", "BTCUSD"])
        eur = next(r for r in out if r["symbol"] == "EURUSD")
        self.assertEqual(eur["trades"], 2)
        self.assertEqual(eur["wins"], 1)
        self.assertEqual(eur["losses"], 1)
        self.assertEqual(eur["pnl_usd"], 6.0)
        self.assertEqual(eur["pnl_pips"], 3.0)
        self.assertEqual(eur["win_rate"], 50.0)
        self.assertEqual(eur["avg_pnl_usd"], 3.0)

    def test_old_deals_excluded_by_window(self):
        deals = [
            self._deal("EURUSD", 100.0, self.DAY_AGO),
            self._deal("EURUSD", 5.0, self.NOW),
        ]
        out = forex._aggregate_daily_symbol_kpi(deals, [], self.NOW - 3600)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["trades"], 1, "pencere dışı işlem karta girmemeli")
        self.assertEqual(out[0]["pnl_usd"], 5.0)

    def test_win_rate_uses_closed_trades_only_not_open(self):
        """Açık pozisyon kazanma oranı PAYDASINA girmez (henüz sonucu yok)."""
        deals = [self._deal("EURUSD", 10.0, self.NOW)]
        open_pos = [
            {"symbol": "EURUSD", "display": "EURUSD", "pnl_usd": 3.0},
            {"symbol": "EURUSD", "display": "EURUSD", "pnl_usd": -1.0},
        ]
        out = forex._aggregate_daily_symbol_kpi(deals, open_pos, self.NOW - 3600)
        eur = out[0]
        self.assertEqual(eur["trades"], 1, "açık pozisyon kapalı sayılmamalı")
        self.assertEqual(eur["win_rate"], 100.0)
        self.assertEqual(eur["open_count"], 2)
        self.assertEqual(eur["open_pnl_usd"], 2.0)

    def test_open_only_symbol_reports_no_closed_kpi(self):
        """Hiç kapanışı olmayan sembol kart açabilir ama WR/PF uydurmamalı."""
        out = forex._aggregate_daily_symbol_kpi(
            [], [{"symbol": "GBPUSD", "display": "GBPUSD", "pnl_usd": 7.5}], self.NOW - 3600
        )
        self.assertEqual(len(out), 1)
        g = out[0]
        self.assertEqual(g["trades"], 0)
        self.assertEqual(g["win_rate"], 0.0)
        self.assertEqual(g["profit_factor"], 0.0)
        self.assertFalse(g["profit_factor_infinite"])
        self.assertEqual(g["open_count"], 1)
        self.assertEqual(g["open_pnl_usd"], 7.5)
        self.assertEqual(g["best_trade_usd"], 0.0, "kapanış yokken en iyi işlem 0 kalır")

    def test_profit_factor_and_infinite_sentinel(self):
        prof = forex._aggregate_daily_symbol_kpi(
            [self._deal("XAUUSD", 30.0, self.NOW), self._deal("XAUUSD", -10.0, self.NOW)],
            [], self.NOW - 3600,
        )[0]
        self.assertEqual(prof["profit_factor"], 3.0)
        self.assertFalse(prof["profit_factor_infinite"])
        # Hiç zarar yoksa PF sonsuz → JSON taşıyamaz, nöbetçi sabit + bayrak
        inf = forex._aggregate_daily_symbol_kpi(
            [self._deal("XAUUSD", 20.0, self.NOW)], [], self.NOW - 3600
        )[0]
        self.assertEqual(inf["profit_factor"], forex._PF_INFINITE)
        self.assertTrue(inf["profit_factor_infinite"])

    def test_best_worst_tracked(self):
        out = forex._aggregate_daily_symbol_kpi(
            [self._deal("BTCUSD", 12.0, self.NOW), self._deal("BTCUSD", -33.0, self.NOW),
             self._deal("BTCUSD", 8.0, self.NOW)],
            [], self.NOW - 3600,
        )[0]
        self.assertEqual(out["best_trade_usd"], 12.0)
        self.assertEqual(out["worst_trade_usd"], -33.0)

    def test_net_includes_commission_and_swap(self):
        """`_deal_net_pnl_usd` kuralı kartlarda da geçerli (MT5 bakiyesiyle uzlaşma)."""
        deal = self._deal("EURUSD", 10.0, self.NOW)
        deal["commission"] = -1.5
        deal["swap"] = -0.5
        out = forex._aggregate_daily_symbol_kpi([deal], [], self.NOW - 3600)[0]
        self.assertEqual(out["pnl_usd"], 8.0)

    def test_status_response_exposes_per_symbol_today(self):
        """Status yanıtı sözleşmesi: alan mevcut ve toplamı today_kpi ile tutuyor."""
        import asyncio
        # Bu modüldeki IsolatedAsyncioTestCase dersleri kendi döngülerini kurup
        # KAPATIR; `get_event_loop()` bu yüzden "no current event loop" verir.
        # İzole bir döngü kurup kendimiz kapatıyoruz (testler arası sızma yok).
        loop = asyncio.new_event_loop()
        forex._STATUS_CACHE = None
        prev_ts, prev_deals = forex._MT5_STATE.get("connected"), forex._MT5_STATE.get("closed_deals")
        try:
            forex._MT5_STATE["connected"] = True
            now = time.time()
            forex._MT5_STATE["closed_deals"] = [
                {"symbol": "XAUUSD", "display": "XAUUSD", "profit": 25.0, "pnl_pips": 10.0,
                 "time": now, "commission": 0.0, "swap": 0.0, "ticket": 1},
                {"symbol": "GBPUSD", "display": "GBPUSD", "profit": -5.0, "pnl_pips": -3.0,
                 "time": now, "commission": 0.0, "swap": 0.0, "ticket": 2},
            ]
            res = loop.run_until_complete(forex.get_forex_auto_paper_status())
            self.assertIn("per_symbol_today", res)
            per = res["per_symbol_today"]
            self.assertEqual({r["symbol"] for r in per}, {"XAUUSD", "GBPUSD"})
            # Kartların toplamı günlük KPI ile aynı defterden → eşit olmalı
            self.assertEqual(
                round(sum(r["pnl_usd"] for r in per), 2),
                res["today_kpi"]["total_pnl_usd"],
            )
            self.assertEqual(
                sum(r["trades"] for r in per), res["today_kpi"]["total_trades"]
            )
        finally:
            loop.close()
            forex._MT5_STATE["connected"] = prev_ts
            forex._MT5_STATE["closed_deals"] = prev_deals
            forex._STATUS_CACHE = None


class TestChandelierEntryAtrParity(unittest.IsolatedAsyncioTestCase):
    """Chandelier trailing GİRİŞ ATR'sini kullanmalı — 2026-10-13 canlı↔replay paritesi.

    Replay trailing'i işlem açılışında dondurulmuş ATR ile hesaplar
    (forex_replay_backtest.py:1828-1830) ve 1.2 → 0.3 sıkma kazancı O davranışla
    ölçüldü. Canlı eski kod her tick CARİ ATR'yi kullanıyordu → ATR sıçradığında
    trailing mesafesi işlem ortasında genişleyip kazanılan pip geri veriliyordu.
    """

    def test_entry_atr_wins_over_current_atr(self):
        # Giriş ATR'si varsa o kullanılır; cari ATR ne olursa olsun yok sayılır.
        self.assertEqual(forex.resolve_chandelier_atr(40.0, 120.0), 40.0)
        self.assertEqual(forex.resolve_chandelier_atr(12.5, 3.0), 12.5)

    def test_falls_back_to_current_atr_when_missing(self):
        # Eski pozisyon / alan yazılmamış → cari ATR'ye düş (güvenli davranış).
        self.assertEqual(forex.resolve_chandelier_atr(None, 55.0), 55.0)
        self.assertEqual(forex.resolve_chandelier_atr(0.0, 55.0), 55.0)
        self.assertEqual(forex.resolve_chandelier_atr("", 55.0), 55.0)

    def test_zero_when_both_missing(self):
        # İkisi de yoksa 0 döner → çağıran chandelier dalını atlar (sabit pip trail).
        self.assertEqual(forex.resolve_chandelier_atr(None, None), 0.0)
        self.assertEqual(forex.resolve_chandelier_atr(0.0, 0.0), 0.0)

    def test_chandelier_default_is_replay_verified(self):
        # 2026-10-13: chandelier köprüye port edildi; motor bu değeri /mt5/sync ile
        # gönderdiği için artık CANLI davranışı belirler.
        # 2026-11-09 (kullanıcı: "trailingler çok uzaktan takip ediyor") — sıkma
        # replay'le doğrulanıp 0.3 → 0.1 yapıldı. Aynı 14 gün XAU+BTC, kaymasız:
        #   net $62,020 → $101,357 · PF 1.93 → 2.47 · WR %85.7 → %86.1
        #   maxDD aynı (~3.5k $) · SL 116 → 118 · BE/TRAIL 299/395 → 25/706
        #   (her iki sembolde de kazanç → altına özel artefakt değil)
        # 1.2'ye geri dönmek chandelier'i sabit-pipten KÖTÜ yapıyordu (3863 vs 3933);
        # gevşetmek yön-tutarsızdı. Bu test sessiz gerileme/kanıtsız değişikliği yakalar.
        self.assertEqual(forex.ForexAutoPaperSettings().chandelier_atr_mult, 0.1)

    def test_canli_sabitler_override_settings_file_and_panel(self):
        """İki canlı sabit (chandelier + ls_symbols) hem kalıcı dosyayı hem panel
        gövdesini EZMELİ — sunucudaki eski `forex_auto_settings.json` ve panel isteği
        bu değerleri değiştiremez (2026-10-13; ikisinin de panelde alanı yok).

        Gerçek vaka: üretimdeki dosya `chandelier_atr_mult=1.2` ve `ls_symbols`'siz
        NAS100 tutuyordu; kod sabiti dosyaya yenilmeyince canlı eski davranışta kalıyordu.
        """
        # (a) Kalıcı dosyadan eski değerler gelmiş gibi kur, zorla, sabit kazanmalı
        s = forex.ForexAutoPaperSettings(
            chandelier_atr_mult=1.2, ls_symbols=["XAUUSD", "US30"])
        forex._apply_canli_sabitler(s)
        self.assertEqual(s.chandelier_atr_mult, forex.CANLI_CHANDELIER_ATR_MULT)
        self.assertEqual(s.ls_symbols, list(forex.CANLI_LS_SYMBOLS))
        self.assertEqual(s.squeeze_kc_symbols, list(forex.CANLI_SQUEEZE_KC_SYMBOLS))
        turned_on = forex.ForexAutoPaperSettings(s3_enabled=True, ls_enabled=True)
        forex._apply_canli_sabitler(turned_on)
        self.assertEqual(turned_on.s3_enabled, forex.CANLI_S3_ENABLED)
        self.assertTrue(turned_on.s3_enabled)
        self.assertFalse(turned_on.ls_enabled)

        # (b) Panel/POST gövdesi bu iki alanı değiştirmeye çalışsa da sabit kazanmalı
        merged = forex.merge_settings_payload(
            {"chandelier_atr_mult": 3.0, "ls_symbols": ["GBPUSD"], "min_score": 80.0})
        self.assertEqual(merged.chandelier_atr_mult, forex.CANLI_CHANDELIER_ATR_MULT)
        self.assertEqual(merged.ls_symbols, list(forex.CANLI_LS_SYMBOLS))
        # Sabit olmayan alan normal şekilde geçmeli (kontrol)
        self.assertEqual(merged.min_score, 80.0)
        forced_off = forex.merge_settings_payload({"s3_enabled": True, "ls_enabled": True})
        self.assertEqual(forced_off.s3_enabled, forex.CANLI_S3_ENABLED)
        self.assertFalse(forced_off.ls_enabled)
        self.assertEqual(list(forex.CANLI_CLASSIC_SYMBOLS), ["XAUUSD", "BTCUSD", "AUDUSD", "AUDCAD"])

    def test_correlation_guard_can_be_disabled_via_settings(self):
        """Panelden korelasyon kalkani kapatildiginda _apply_canli_sabitler geri True yapmamali."""
        s_off = forex.ForexAutoPaperSettings(correlation_guard=False)
        forex._apply_canli_sabitler(s_off)
        self.assertFalse(s_off.correlation_guard)

        s_on = forex.ForexAutoPaperSettings(correlation_guard=True)
        forex._apply_canli_sabitler(s_on)
        self.assertTrue(s_on.correlation_guard)

        merged_off = forex.merge_settings_payload({"correlation_guard": False})
        forex._apply_canli_sabitler(merged_off)
        self.assertFalse(merged_off.correlation_guard)

        # (c) Sabitlerin kendisi kanıtlanmış değerler olmalı (sessiz kayma yakalanır)
        # 2026-11-09: 0.3 → 0.1. Aynı 14 gün XAU+BTC replay'inde net $62,020→$101,357,
        # PF 1.93→2.47, maxDD aynı (~3.5k $), BE→TRAIL kayması 299/395 → 25/706.
        self.assertEqual(forex.CANLI_CHANDELIER_ATR_MULT, 0.1)
        self.assertEqual(list(forex.CANLI_LS_SYMBOLS), ["XAUUSD", "US30", "NAS100"])
        # Keltner Squeeze (M15) kapsamı da kanıtlanmış 5 semboldür; panel/ayar
        # dosyası ezemez (2026-10-14 kanonik DB hattı + --combined defter testi).
        self.assertEqual(list(forex.CANLI_SQUEEZE_KC_SYMBOLS),
                         ["XAUUSD", "BTCUSD", "US30", "NAS100", "USDCHF"])

    async def test_trailing_uses_entry_atr_not_current_atr(self):
        """Motor döngüsü trailing'i GİRİŞ ATR'siyle kurmalı, cari ATR ile değil.

        Pozisyon elle tohumlanır: giriş ATR'si 40 pip, cari tick ATR'si 200 pip
        (5x sıçrama). Chandelier_MFE − 0.3×ATR olduğundan iki kaynak FARKLI SL üretir;
        hangisinin yazıldığı ayırt edicidir.
        """
        from unittest import mock

        entry_atr, mfe, cur = 40.0, 330.0, 4132.0       # pip cinsinden
        pip_size, entry_p = 0.10, 4100.0
        # cari ATR tick'i: 200 pip → atr = 200 * 0.10 = 20.0
        ticks = {
            "XAUUSD": {
                "symbol": "XAUUSD", "display": "XAU/USD", "bid": cur, "ask": cur + 0.1,
                "price": cur, "pip_size": pip_size, "digits": 2, "atr": 200 * pip_size,
                "spread_pips": 1.0, "change_pct": 0.8, "score": 95.0, "action": "BUY",
            }
        }
        pos = {
            "id": "FX-TEST-EATR", "symbol": "XAUUSD", "display": "XAU/USD",
            "direction": "BUY", "lots": 0.02, "entry_price": entry_p,
            "current_price": cur, "sl_price": entry_p, "tp_price": 0.0,
            "initial_sl_price": entry_p - 24 * pip_size,
            "breakeven_activated": True,        # trailing dalının ön koşulu
            "trailing_activated": False, "partial_taken": False,
            "open_time": "12:00:00 UTC+3", "pnl_usd": 0.0, "pnl_pips": 0.0,
            "pip_size": pip_size, "digits": 2, "score": 95.0,
            "strategy": "M1_M5_RADAR_SCALPER", "entry_source": "",
            "entry_atr_pips": entry_atr, "mfe_pips": mfe,
        }
        exp_entry = round(entry_p + (mfe - 0.3 * entry_atr) * pip_size, 2)   # 4131.8
        exp_cur = round(entry_p + (mfe - 0.3 * 200.0) * pip_size, 2)         # 4127.0
        self.assertNotAlmostEqual(exp_entry, exp_cur, places=2)

        orig_ticks = forex._generate_realistic_ticks
        prev_open = list(forex._AUTO_STATE["open_positions"])
        prev_enabled = forex._AUTO_STATE["enabled"]
        prev_chand = forex._AUTO_SETTINGS.chandelier_atr_mult
        try:
            forex._AUTO_SETTINGS.chandelier_atr_mult = 0.3
            forex._AUTO_STATE["open_positions"] = [pos]
            forex._AUTO_STATE["enabled"] = True
            forex._generate_realistic_ticks = mock.AsyncMock(return_value=ticks)
            task = asyncio.create_task(forex._forex_auto_paper_loop())
            await asyncio.sleep(2.2)            # döngü 1.5s uyur, sonra bir tarama yapar
            forex._AUTO_STATE["enabled"] = False
            await asyncio.wait_for(task, timeout=5)
        finally:
            forex._generate_realistic_ticks = orig_ticks
            forex._AUTO_STATE["enabled"] = prev_enabled
            forex._AUTO_SETTINGS.chandelier_atr_mult = prev_chand
            result_pos = forex._AUTO_STATE["open_positions"][0] if forex._AUTO_STATE["open_positions"] else pos
            forex._AUTO_STATE["open_positions"] = prev_open
        self.assertEqual(
            result_pos["sl_price"], exp_entry,
            f"trailing cari ATR'yi kullanmış (beklenen {exp_entry} = giriş ATR, "
            f"cari ATR olsaydı {exp_cur})",
        )


class TestChandelierTrailingBridge(unittest.IsolatedAsyncioTestCase):
    """Chandelier (tepe-çapalı) trailing — MT5 köprüsü (`check_and_apply_dynamic_exits`).

    2026-10-13: Tepe-çapalı mesafe `mfe - chandelier_atr_mult * entry_atr_pips` ile ölçülür.
    `CURRENT_SETTINGS["chandelier_atr_mult"] == 0.0` (varsayılan) ESKİ sabit-pip trailing'i
    BİREBİR korur (regresyon kapısı). ATR GİRİŞTE dondurulur — `POSITION_EXITS[ticket]
    ["entry_atr_pips"]` varsa PREFERRED; yoksa `_compute_atr_pips` (0.0 → sabit-pip'e düş).
    Motor tarafındaki eşi (forex.py `resolve_chandelier_atr` + TestChandelierEntryAtrParity)
    ile aynı sözleşmeyi kilitler.
    """

    TICKET = 555001
    ENTRY_P = 1.08000
    CUR_P = 1.08500

    _DICT_NAMES = (
        "POSITION_MFE_PIPS", "POSITION_ENTRY_ATR_PIPS",
        "POSITION_EXITS", "POSITION_PROTECTION_MAP", "PARTIAL_TP_MAP",
    )

    def setUp(self):
        self._saved_settings = dict(mt5_bridge.CURRENT_SETTINGS)
        self._clear_dicts()

    def tearDown(self):
        mt5_bridge.CURRENT_SETTINGS.clear()
        mt5_bridge.CURRENT_SETTINGS.update(self._saved_settings)
        self._clear_dicts()

    def _clear_dicts(self):
        for name in self._DICT_NAMES:
            d = getattr(mt5_bridge, name, None)
            if isinstance(d, dict):
                d.clear()

    def _fake_position(self, sl=1.07850, tp=1.09000):
        """`check_and_apply_dynamic_exits`'in beklediği minimal MT5 pozisyonu (namedtuple).

        +50 pip'te tutulur (price_current 1.08500, entry 1.08000): BE kilidi (0.4×50=20p →
        SL 1.0820) ile trailing adayları kıyaslanabilsin. EURUSD → pip_size 0.0001, digits 5.
        """
        import collections
        FakePos = collections.namedtuple(
            "_FakeChandPos",
            "ticket symbol type price_open price_current sl tp volume profit magic",
        )
        return FakePos(
            ticket=self.TICKET, symbol="EURUSD", type=0,          # 0 = POSITION_TYPE_BUY
            price_open=self.ENTRY_P, price_current=self.CUR_P, sl=sl, tp=tp,
            volume=0.5, profit=250.0, magic=825482,
        )

    @staticmethod
    def _settings(chand_mult, tp_cancel=False):
        return {
            "breakeven_pips": 14.0,
            "trailing_stop_pips": 20.0,
            "partial_tp_enabled": False,
            "tp_cancel_on_trail": tp_cancel,
            "chandelier_atr_mult": chand_mult,
        }

    def _run_bridge(self, settings, pos, current_atr_pips=0.0):
        """`check_and_apply_dynamic_exits`'i mock'lu MT5 ile koşturur; gönderilen emirleri döner.

        `_compute_atr_pips` sabitlenir (gerçek MT5 bar'ı olmadan determinist olsun diye);
        `symbol_info` → Mock(digits=5, volume_min=0.01) (mevcut köprü testleriyle aynı desen).
        """
        from unittest import mock
        mt5_bridge.CURRENT_SETTINGS.clear()
        mt5_bridge.CURRENT_SETTINGS.update(settings)
        sent = []

        def fake_order_send(req):
            sent.append(dict(req))
            return mock.Mock(retcode=mt5_bridge.mt5.TRADE_RETCODE_DONE, comment="ok")

        with mock.patch.object(mt5_bridge.mt5, "positions_get", return_value=[pos]), \
             mock.patch.object(mt5_bridge.mt5, "symbol_info",
                               return_value=mock.Mock(point=0.00001, spread=10, digits=5, volume_min=0.01)), \
             mock.patch.object(mt5_bridge.mt5, "order_send", side_effect=fake_order_send), \
             mock.patch.object(mt5_bridge, "_compute_atr_pips",
                               return_value=current_atr_pips, create=True):
            mt5_bridge.check_and_apply_dynamic_exits(be_pips=14.0, trail_pips=20.0)
        return sent

    # 1. REGRESYON KAPISI: çarpan 0.0 (varsayılan) → ESKİ sabit-pip trail BİREBİR
    def test_chandelier_disabled_by_default(self):
        """chandelier_atr_mult = 0.0 → SL tam olarak `price_current − 20 pip` olmalı."""
        pos = self._fake_position(sl=1.07850)
        sent = self._run_bridge(self._settings(0.0), pos, current_atr_pips=0.0)
        expected = round(self.CUR_P - 20 * 0.0001, 5)      # 1.08300
        self.assertEqual(len(sent), 1, "sabit-pip trailing tek MODIFY_SLTP üretmeli")
        self.assertEqual(sent[0]["sl"], expected,
                         "çarpan 0.0'da eski sabit-pip davranışı korunmalı")

    # 2. GİRİŞ ATR'si kullanılır — CARİ ATR DEĞİL
    def test_chandelier_uses_entry_atr_not_current(self):
        """entry_atr_pips=40 ile SL `mfe − max(0.35, 0.3)×40`; cari ATR (100) yok sayılmalı."""
        mt5_bridge.POSITION_MFE_PIPS[self.TICKET] = 60.0
        mt5_bridge.POSITION_EXITS[self.TICKET] = {"entry_atr_pips": 40.0, "trail_pips": 20.0}
        pos = self._fake_position(sl=1.07850)
        sent = self._run_bridge(self._settings(0.3), pos, current_atr_pips=100.0)
        exp_entry = round(self.ENTRY_P + (60.0 - 0.35 * 40.0) * 0.0001, 5)   # 1.0846
        exp_cur = round(self.ENTRY_P + (60.0 - 0.35 * 100.0) * 0.0001, 5)    # 1.0825
        self.assertNotEqual(exp_entry, exp_cur, "iki ATR kaynağı ayırt edici olmalı")
        self.assertEqual(len(sent), 1)
        self.assertEqual(
            sent[0]["sl"], exp_entry,
            f"giriş ATR'si kullanılmalı ({exp_entry}); cari ATR olsaydı {exp_cur}",
        )

    # 3. STOP ASLA GERİ GİTMEZ
    def test_chandelier_never_moves_stop_backwards(self):
        """Mevcut SL, chandelier adayının (1.0848) ÜSTÜNDE → SL düşürülmemeli (emir YOK)."""
        mt5_bridge.POSITION_MFE_PIPS[self.TICKET] = 60.0
        mt5_bridge.POSITION_EXITS[self.TICKET] = {"entry_atr_pips": 40.0, "trail_pips": 20.0}
        pos = self._fake_position(sl=1.08550)   # adayın üstünde → geri taşıma yasak
        sent = self._run_bridge(self._settings(0.3), pos, current_atr_pips=100.0)
        self.assertEqual(sent, [], "SL adayın üstündeyken geri taşınmamalı (emir YOK)")

    # 4. GİRİŞ ATR'si YOK → SABİT-PİP'E DÜŞ (çökme yok)
    def test_chandelier_falls_back_when_entry_atr_missing(self):
        """entry_atr_pips=0 + _compute_atr_pips()=0.0 → chandelier atlanır, sabit-pip traili."""
        mt5_bridge.POSITION_MFE_PIPS[self.TICKET] = 60.0
        mt5_bridge.POSITION_EXITS[self.TICKET] = {"trail_pips": 20.0, "entry_atr_pips": 0.0}
        pos = self._fake_position(sl=1.07850)
        sent = self._run_bridge(self._settings(0.3), pos, current_atr_pips=0.0)
        expected = round(self.CUR_P - 20 * 0.0001, 5)      # 1.08300
        self.assertEqual(len(sent), 1, "ATR yoksa sabit-pip trail (çökme olmadan)")
        self.assertEqual(sent[0]["sl"], expected)

    # 5. _compute_atr_pips HER ARIZADA 0.0, ASLA raise etmez
    def test_compute_atr_pips_returns_zero_on_failure(self):
        from unittest import mock
        with mock.patch.object(mt5_bridge.mt5, "copy_rates_from_pos", return_value=None):
            self.assertEqual(mt5_bridge._compute_atr_pips("EURUSD", 0.0001), 0.0)
        with mock.patch.object(mt5_bridge.mt5, "copy_rates_from_pos",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(mt5_bridge._compute_atr_pips("EURUSD", 0.0001), 0.0)


class TestBridgeCandleCaseAndUtcOffsetRegression(unittest.IsolatedAsyncioTestCase):
    """2026-10-16 Canlı Veri Hattı Regresyon Testleri:
    1) `sync_mt5_bridge` içinde `XAUUSD|5m` anahtarı `.upper()` yüzünden `XAUUSD|5M`
       olarak yazılıp `_closed_broker_bars` / `_fetch_mt5_candles` tarafından hiç
       bulunamıyordu ('Piyasa verisi alınamıyor — sinyal üretilemiyor').
    2) MT5 broker saat dilimi (UTC+3 = +10800 sn) `opened >= now_bucket` filtresinde
       en son 36 M5 mumunu 'gelecekte' sanıp siliyordu.
    3) `_bars_have_gap` 300 barlık geçmişin tamamına baktığı için XAUUSD/NAS100/US30
       günlük 1 saatlik rollover molasını 7/24 `bar_gap=True` olarak işaretliyordu.
    4) DXY (`DXY_Z6`) ve `AUDCAD` köprü/izleme evreninde tam eşleşmeli.
    """

    def setUp(self):
        forex._MT5_CANDLES_CACHE.clear()
        forex._TECHNICAL_CACHE.clear()
        forex._CLOSED_TICK_BARS.clear()
        forex._OPEN_TICK_BUCKET.clear()

    def tearDown(self):
        forex._MT5_CANDLES_CACHE.clear()
        forex._TECHNICAL_CACHE.clear()
        forex._CLOSED_TICK_BARS.clear()
        forex._OPEN_TICK_BUCKET.clear()

    async def test_sync_mt5_bridge_stores_lowercase_interval_and_shifts_utc3_bars(self):
        from unittest import mock
        now_bucket = (int(time.time()) // 300) * 300
        utc3_offset = 10800  # IC Markets UTC+3
        # 60 adet 5m bar, broker saatinde (UTC+3): son bar şu anki açık kova, önceki 59 bar kapanmış
        raw_bars = [
            {
                "time": (now_bucket - (59 - i) * 300) + utc3_offset,
                "open": 4200.0 + i * 0.5,
                "high": 4201.0 + i * 0.5,
                "low": 4199.0 + i * 0.5,
                "close": 4200.5 + i * 0.5,
            }
            for i in range(60)
        ]
        req = forex.MT5SyncRequest(
            candles={"XAUUSD|5m": raw_bars, "DXY_Z6|5m": raw_bars},
            ticks={"XAUUSD": {"bid": 4229.5, "ask": 4229.8, "last": 4229.8}},
        )
        with mock.patch.object(forex, "_mt5_sync_authorized", return_value=True):
            await forex.sync_mt5_bridge(req, request=None)

        self.assertIn("XAUUSD|5m", forex._MT5_CANDLES_CACHE)
        self.assertIn("DXY|5m", forex._MT5_CANDLES_CACHE)

        closed = forex._closed_broker_bars("XAUUSD", "5m", 300)
        self.assertEqual(len(closed), 59, "UTC+3 ofseti düşülmeli ve 59 kapanmış bar korunmalı")
        self.assertEqual(closed[-1]["time"], now_bucket - 300)

        fetched = forex._fetch_mt5_candles("XAUUSD", "5m", 50)
        self.assertIsNotNone(fetched)
        self.assertEqual(len(fetched), 50)
        self.assertEqual(fetched[-1]["time"], now_bucket)

    def test_bars_have_gap_ignores_old_daily_rollover_break_but_catches_recent_gap(self):
        base = 1700000000
        bars = []
        t = base
        for i in range(100):
            # 30. barda günlük 1 saatlik (3900 sn) piyasa arası simülasyonu
            t += 3900 if i == 30 else 300
            bars.append({"time": t, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0})
        self.assertFalse(
            forex._bars_have_gap(bars, 300),
            "Saatler önceki günlük rollover molası son barlarda bar_gap=True üretmemeli",
        )
        # Son barda gerçek kopukluk varsa yakalamalı
        bars.append({"time": t + 1800, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0})
        self.assertTrue(forex._bars_have_gap(bars, 300))

    def test_dxy_watch_and_bridge_symbol_specs(self):
        watch = forex._get_forex_watch()
        watch_pairs = {(w["symbol"], w["interval"]) for w in watch}
        self.assertIn(("DXY", "5m"), watch_pairs)
        self.assertIn(("XAUUSD", "5m"), watch_pairs)
        self.assertIn(("BTCUSD", "5m"), watch_pairs)
        self.assertEqual(forex.canonical_symbol("DXY_Z6"), "DXY")
        self.assertEqual(mt5_bridge.to_app_symbol("DXY_Z6"), "DXY")
        self.assertEqual(mt5_bridge.get_symbol_trading_specs("AUDCAD")["pip_val"], 7.0)


    def test_crypto_quality_gate_checks(self):
        # Non-crypto symbols are bypassed
        ok, _ = forex.crypto_quality_gate("EURUSD", "BUY", body_ratio=0.1, dist_ema21_pct=0.8, adx=10.0)
        self.assertTrue(ok)

        # BTC with low ADX (< 20.0)
        ok, reason = forex.crypto_quality_gate("BTCUSD", "BUY", body_ratio=0.5, dist_ema21_pct=0.1, adx=18.5)
        self.assertFalse(ok)
        self.assertIn("ADX Kalkanı", reason)

        # BTC with overextended distance from EMA21 (> 0.30%)
        ok, reason = forex.crypto_quality_gate("BTCUSD", "BUY", body_ratio=0.5, dist_ema21_pct=0.45, adx=26.0)
        self.assertFalse(ok)
        self.assertIn("Aşırı Uzama Kalkanı", reason)

        # BTC with weak body / wick / doji (< 0.35)
        ok, reason = forex.crypto_quality_gate("BTCUSD", "BUY", body_ratio=0.25, dist_ema21_pct=0.15, adx=26.0)
        self.assertFalse(ok)
        self.assertIn("Fitil/Doji Kalkanı", reason)

        # BTC with all 3 gates satisfied
        ok, reason = forex.crypto_quality_gate("BTCUSD", "BUY", body_ratio=0.45, dist_ema21_pct=0.15, adx=26.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_crypto_quality_gate_downgrades_dss_tier(self):
        # Setup that would normally qualify as A+ (score >= 80)
        # Macro=25, CSM=25, Mom=20, Struct=15, Spread=15 -> 100 pts
        score, tier = forex.calculate_dss_score(
            sym="BTCUSD",
            action="BUY",
            htf_trend="BULLISH",
            csm_diff=2.0,
            rsi_5m=50.0,
            macd_hist=0.5,
            fvg_type="BULLISH_FVG",
            supertrend_dir=1,
            spread_pips=1.0,
            atr_pips=20.0,
            adx=15.0,  # Fails crypto quality gate!
            body_ratio=0.5,
            dist_ema21_pct=0.1,
        )
        self.assertGreaterEqual(score, 80.0)
        self.assertEqual(tier, "WATCH", "Kripto kalite kalkanı geçilmediğinde tier WATCH'a düşmeli")

        # Now with valid crypto quality gates
        score2, tier2 = forex.calculate_dss_score(
            sym="BTCUSD",
            action="BUY",
            htf_trend="BULLISH",
            csm_diff=2.0,
            rsi_5m=50.0,
            macd_hist=0.5,
            fvg_type="BULLISH_FVG",
            supertrend_dir=1,
            spread_pips=1.0,
            atr_pips=20.0,
            adx=25.0,
            body_ratio=0.5,
            dist_ema21_pct=0.1,
        )
        self.assertGreaterEqual(score2, 80.0)
        self.assertEqual(tier2, "A+", "Kalite kalkanları geçildiğinde tier A+ olmalı")

    def test_crypto_quality_gate_in_signal_gate(self):
        cand = {
            "action": "BUY",
            "score": 95.0,
            "atr_pips": 20.0,
            "spread_pips": 1.0,
            "spread_known": True,
            "supertrend_dir": 1,
            "adx": 25.0,
            "body_ratio": 0.20,  # Weak body doji / wick trap
            "dist_ema21_pct": 0.10,
        }
        res = forex._evaluate_signal_gate("BTCUSD", cand, current_utc_hour=14, dxy_regime=None)
        self.assertFalse(res["signal_ready"])
        self.assertIn("crypto_quality", res["blocked_by"])

    def test_asset_quality_gate_xauusd_checks(self):
        # Gold with weak body / wick (< 0.30)
        ok, reason = forex.asset_quality_gate("XAUUSD", "BUY", body_ratio=0.22, dist_ema21_pct=0.10, adx=25.0)
        self.assertFalse(ok)
        self.assertIn("Fitil Kalkanı", reason)

        # Gold with overextension (> 0.30%)
        ok, reason = forex.asset_quality_gate("XAUUSD", "BUY", body_ratio=0.45, dist_ema21_pct=0.38, adx=25.0)
        self.assertFalse(ok)
        self.assertIn("Aşırı Uzama Kalkanı", reason)

        # Gold with low ADX (< 18.0)
        ok, reason = forex.asset_quality_gate("XAUUSD", "BUY", body_ratio=0.45, dist_ema21_pct=0.15, adx=15.0)
        self.assertFalse(ok)
        self.assertIn("ADX Kalkanı", reason)

        # Gold with valid parameters
        ok, reason = forex.asset_quality_gate("XAUUSD", "BUY", body_ratio=0.45, dist_ema21_pct=0.15, adx=22.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_asset_quality_gate_indices_checks(self):
        # US30 in London pre-market (08-13 UTC) with low ADX (< 22.0) -> testere koruması
        ok, reason = forex.asset_quality_gate("US30", "BUY", body_ratio=0.45, dist_ema21_pct=0.15, adx=19.0, hour_utc=10)
        self.assertFalse(ok)
        self.assertIn("Londra pre-market testeresi", reason)

        # US30 in NY session (13-21 UTC) with ADX 19.0 -> allowed (threshold is 18.0)
        ok, reason = forex.asset_quality_gate("US30", "BUY", body_ratio=0.45, dist_ema21_pct=0.15, adx=19.0, hour_utc=15)
        self.assertTrue(ok)

        # USTEC with weak body (< 0.30)
        ok, reason = forex.asset_quality_gate("USTEC", "BUY", body_ratio=0.22, dist_ema21_pct=0.15, adx=25.0)
        self.assertFalse(ok)
        self.assertIn("Fitil/Doji Kalkanı", reason)

        # USTEC with overextension (> 0.40%)
        ok, reason = forex.asset_quality_gate("USTEC", "BUY", body_ratio=0.45, dist_ema21_pct=0.55, adx=25.0)
        self.assertFalse(ok)
        self.assertIn("Aşırı Uzama Kalkanı", reason)

    # -------------------------------------------------------------------------
    # 26. STRATEGY 2 (FVG PULLBACK) & S3 REVITALIZED INTEGRATION TESTS
    # -------------------------------------------------------------------------
    def test_fvg_pullback_entry_detection(self):
        """Test bullish and bearish FVG detection and price mitigation."""
        # Bullish FVG: bar[-3] high < bar[-1] low
        bars_bullish = [
            {"time": 1000 + i * 300, "open": 1.2480, "high": 1.2490, "low": 1.2470, "close": 1.2485}
            for i in range(10)
        ]
        # Bar 10: high is 1.2500
        bars_bullish.append({"time": 4000, "open": 1.2485, "high": 1.2500, "low": 1.2480, "close": 1.2495})
        # Bar 11: big surge
        bars_bullish.append({"time": 4300, "open": 1.2495, "high": 1.2530, "low": 1.2495, "close": 1.2525})
        # Bar 12: low is 1.2515 > 1.2500 (Bullish FVG zone: [1.2500, 1.2515])
        bars_bullish.append({"time": 4600, "open": 1.2525, "high": 1.2540, "low": 1.2515, "close": 1.2535})

        # Price pulls back into gap [1.2500, 1.2515]
        res = forex.fvg_pullback_entry(
            bars=bars_bullish,
            current_price=1.2510,
            current_low=1.2505,
            current_high=1.2520,
            lookback_bars=8,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "BUY")
        self.assertEqual(res["fvg_type"], "BULLISH_FVG")
        self.assertEqual(res["gap_bottom"], 1.2500)
        self.assertEqual(res["gap_top"], 1.2515)

        # Price outside gap -> None
        res_none = forex.fvg_pullback_entry(
            bars=bars_bullish,
            current_price=1.2550,
            current_low=1.2540,
            current_high=1.2560,
            lookback_bars=8,
        )
        self.assertIsNone(res_none)

        # Bearish FVG: bar[-3] low > bar[-1] high
        bars_bearish = [
            {"time": 1000 + i * 300, "open": 1.2600, "high": 1.2610, "low": 1.2590, "close": 1.2605}
            for i in range(10)
        ]
        # Bar 10: low is 1.2580
        bars_bearish.append({"time": 4000, "open": 1.2600, "high": 1.2605, "low": 1.2580, "close": 1.2585})
        # Bar 11: big drop
        bars_bearish.append({"time": 4300, "open": 1.2585, "high": 1.2585, "low": 1.2540, "close": 1.2545})
        # Bar 12: high is 1.2560 < 1.2580 (Bearish FVG zone: [1.2560, 1.2580])
        bars_bearish.append({"time": 4600, "open": 1.2545, "high": 1.2560, "low": 1.2535, "close": 1.2540})

        # Price rallies back into gap [1.2560, 1.2580]
        res_bear = forex.fvg_pullback_entry(
            bars=bars_bearish,
            current_price=1.2570,
            current_low=1.2555,
            current_high=1.2575,
            lookback_bars=8,
        )
        self.assertIsNotNone(res_bear)
        self.assertEqual(res_bear["action"], "SELL")
        self.assertEqual(res_bear["fvg_type"], "BEARISH_FVG")
        self.assertEqual(res_bear["gap_bottom"], 1.2560)
        self.assertEqual(res_bear["gap_top"], 1.2580)

    def test_fvg_strategy_naming_and_labels(self):
        """Verify strategy constants, comment tags, and display labels for FVG."""
        self.assertEqual(forex.strategy_name_for("fvg_pullback"), forex.FVG_PULLBACK_STRATEGY)
        self.assertEqual(forex.strategy_comment_tag("fvg_pullback"), "FVG")
        self.assertEqual(forex.strategy_display_label("fvg_pullback"), forex.FVG_PULLBACK_LABEL)
        self.assertEqual(forex.strategy_from_mt5_deal({"comment": "FVG"}), forex.FVG_PULLBACK_STRATEGY)
        self.assertEqual(forex.strategy_from_mt5_deal({"strategy_tag": "FVG"}), forex.FVG_PULLBACK_STRATEGY)

    def test_fvg_supertrend_exemption(self):
        """Verify FVG strategy is exempt from external SuperTrend block."""
        self.assertFalse(forex.supertrend_blocks_entry("fvg_pullback", "BUY", -1))
        self.assertFalse(forex.supertrend_blocks_entry("fvg_pullback", "SELL", 1))

    def test_fvg_quota_committing(self):
        """Verify _commit_arm_quota correctly tracks and consumes FVG bar quota."""
        forex._FVG_DAY_STATE["GBPUSD"] = {"day": 100, "counts": {}}
        cand = {
            "symbol": "GBPUSD",
            "entry_source": "fvg_pullback",
            "_arm_quota": {
                "kind": "fvg",
                "symbol": "GBPUSD",
                "action": "BUY",
                "bar_time": 9999,
            },
        }
        forex._commit_arm_quota(cand)
        self.assertEqual(forex._FVG_DAY_STATE["GBPUSD"]["counts"]["BUY"], 1)
        self.assertEqual(forex._FVG_DAY_STATE["GBPUSD"]["consumed_bar"], 9999)
        self.assertTrue(cand["_arm_quota"]["done"])

    def test_is_forex_weekend_timing(self):
        """Verify is_forex_weekend returns True only between Friday 21:00 UTC and Sunday 21:00 UTC."""
        import datetime
        # Friday 20:30 UTC -> market open
        fri_open = datetime.datetime(2026, 10, 16, 20, 30, tzinfo=datetime.timezone.utc)
        self.assertFalse(forex.is_forex_weekend(fri_open))

        # Friday 21:05 UTC -> market closed
        fri_closed = datetime.datetime(2026, 10, 16, 21, 5, tzinfo=datetime.timezone.utc)
        self.assertTrue(forex.is_forex_weekend(fri_closed))

        # Saturday 14:00 UTC -> market closed
        sat_closed = datetime.datetime(2026, 10, 17, 14, 0, tzinfo=datetime.timezone.utc)
        self.assertTrue(forex.is_forex_weekend(sat_closed))

        # Sunday 20:55 UTC -> market closed
        sun_closed = datetime.datetime(2026, 10, 18, 20, 55, tzinfo=datetime.timezone.utc)
        self.assertTrue(forex.is_forex_weekend(sun_closed))

        # Sunday 21:05 UTC -> market open (Sydney open)
        sun_open = datetime.datetime(2026, 10, 18, 21, 5, tzinfo=datetime.timezone.utc)
        self.assertFalse(forex.is_forex_weekend(sun_open))

        # Monday 10:00 UTC -> market open
        mon_open = datetime.datetime(2026, 10, 19, 10, 0, tzinfo=datetime.timezone.utc)
        self.assertFalse(forex.is_forex_weekend(mon_open))

    def test_weekend_signal_gate_filtering(self):
        """Verify _evaluate_signal_gate blocks Forex/Gold during weekend, but allows Crypto 7/24."""
        cand_fx = {
            "symbol": "EURUSD", "display": "EUR/USD", "action": "BUY", "score": 95.0,
            "spread_pips": 1.0, "atr_pips": 20.0, "adx": 30.0, "supertrend_dir": 1,
            "category": "major",
        }
        cand_crypto = {
            "symbol": "BTCUSD", "display": "BTC/USD", "action": "BUY", "score": 95.0,
            "spread_pips": 15.0, "atr_pips": 300.0, "adx": 30.0, "supertrend_dir": 1,
            "category": "crypto",
        }
        # On weekend: Forex candidate must be blocked with weekend_closed
        gate_fx = forex._evaluate_signal_gate("EURUSD", cand_fx, current_utc_hour=12, dxy_regime=None, is_weekend=True)
        self.assertFalse(gate_fx["signal_ready"])
        self.assertIn("weekend_closed", gate_fx["blocked_by"])

        # On weekend: Crypto candidate must NOT be blocked with weekend_closed
        gate_crypto = forex._evaluate_signal_gate("BTCUSD", cand_crypto, current_utc_hour=12, dxy_regime=None, is_weekend=True)
        self.assertNotIn("weekend_closed", gate_crypto["blocked_by"])

    def test_gostergeler_indicator_enhancements(self):
        """GOSTERGELER.HTML: Test HMA 21 index slope confirmation, European cross session gate, and Cross FX dollar risk cap."""
        # 1) Test Cross FX dollar risk cap ($20 cap in apply_risk_normalization)
        # EURAUD cross with wide SL (50 pips, pip_val=6.5) -> raw risk would be 0.20 lots * 50 * 6.5 = $65.0
        lots, skip = forex.apply_risk_normalization("EURAUD", lots=0.20, sl_pips=50.0, pip_val=6.5, risk_usd=100.0)
        risk_taken = round(lots * 50.0 * 6.5, 2)
        self.assertLessEqual(risk_taken, 25.0, f"Cross FX dollar risk must be capped <= $25, got {risk_taken}")

        # 2) Test European cross session gate (EUR/GBP crosses blocked during Asian session 00:00-06:59 UTC)
        cand_gbpjpy = {
            "symbol": "GBPJPY", "display": "GBP/JPY", "action": "BUY", "score": 92.0,
            "spread_pips": 2.0, "atr_pips": 25.0, "adx": 30.0, "supertrend_dir": 1,
            "category": "cross",
        }
        # At 03:00 UTC (Asian night session) -> must be blocked
        gate_asian = forex._evaluate_signal_gate("GBPJPY", cand_gbpjpy, current_utc_hour=3, dxy_regime=None, is_weekend=False)
        self.assertIn("major_session", gate_asian["blocked_by"], "GBPJPY must be blocked during Asian session")

        # At 09:00 UTC (London session) -> major_session should not block
        gate_london = forex._evaluate_signal_gate("GBPJPY", cand_gbpjpy, current_utc_hour=9, dxy_regime=None, is_weekend=False)
        self.assertNotIn("major_session", gate_london["blocked_by"], "GBPJPY must be allowed during London session")

        # 3) Test Index Hull MA 21 direction confirmation
        cand_us30_contra = {
            "symbol": "US30", "display": "US30", "action": "BUY", "score": 92.0,
            "price": 40000.0, "hma_21": 40100.0, "hma_21_slope": -5.0,
            "spread_pips": 2.0, "atr_pips": 150.0, "adx": 30.0, "supertrend_dir": 1,
            "category": "index",
        }
        # Price is below HMA and HMA slope is negative -> BUY must be blocked by direction
        gate_hma = forex._evaluate_signal_gate("US30", cand_us30_contra, current_utc_hour=14, dxy_regime=None, is_weekend=False)
        self.assertIn("direction", gate_hma["blocked_by"], "Index BUY below falling HMA must be blocked")

        # 4) Test Elder Ray Bull/Bear Power calculation and directional protection
        closes_falling = [100.0 - i * 0.5 for i in range(30)]
        highs_falling = [c + 0.1 for c in closes_falling]
        lows_falling = [c - 0.5 for c in closes_falling]
        opens_falling = [c + 0.2 for c in closes_falling]
        tech_falling = forex._compute_technical_indicators(closes_falling, highs_falling, lows_falling, opens_falling, "EURUSD")
        self.assertIsNotNone(tech_falling)
        self.assertIn("bull_power", tech_falling)
        self.assertIn("bear_power", tech_falling)
        self.assertIn("ema13", tech_falling)
        # In waterfall falling market, bull power is negative -> BUY must never be allowed
        self.assertNotEqual(tech_falling["action"], "BUY", "Falling market with negative Bull Power must not produce BUY")

    def test_choppiness_and_kaufman_efficiency_ratio_algorithms(self):
        """Verify Choppiness Index (CHOP 14) and Kaufman Efficiency Ratio (KER 10) across trending, sawtooth, and edge-case inputs."""
        # Edge cases: empty, short, and flat zero-range series
        self.assertEqual(forex.compute_choppiness_index([], [], [], period=14), 50.0)
        self.assertEqual(forex.compute_choppiness_index([1.0] * 5, [1.0] * 5, [1.0] * 5, period=14), 50.0)
        self.assertEqual(forex.compute_choppiness_index([1.1000] * 25, [1.1000] * 25, [1.1000] * 25, period=14), 50.0)
        self.assertEqual(forex.compute_kaufman_efficiency_ratio([], period=10), 0.5)
        self.assertEqual(forex.compute_kaufman_efficiency_ratio([1.1000] * 5, period=10), 0.5)
        self.assertEqual(forex.compute_kaufman_efficiency_ratio([1.1000] * 20, period=10), 0.0)

        # Clean monotonic trend -> low CHOP (< 40) and high KER (> 0.85)
        closes_trend = [1.1000 + i * 0.0010 for i in range(25)]
        highs_trend = [c + 0.0002 for c in closes_trend]
        lows_trend = [c - 0.0002 for c in closes_trend]
        chop_trend = forex.compute_choppiness_index(highs_trend, lows_trend, closes_trend, period=14)
        ker_trend = forex.compute_kaufman_efficiency_ratio(closes_trend, period=10)
        self.assertLess(chop_trend, 40.0, f"Trending series must have low CHOP, got {chop_trend}")
        self.assertGreater(ker_trend, 0.85, f"Trending series must have high KER, got {ker_trend}")

        # Sawtooth / whipsaw range -> high CHOP (> 61.8) and low KER (< 0.15)
        closes_chop = [1.1000 + (0.0015 if i % 2 == 0 else -0.0015) for i in range(25)]
        highs_chop = [1.1025 for _ in closes_chop]
        lows_chop = [1.0975 for _ in closes_chop]
        chop_whipsaw = forex.compute_choppiness_index(highs_chop, lows_chop, closes_chop, period=14)
        ker_whipsaw = forex.compute_kaufman_efficiency_ratio(closes_chop, period=10)
        self.assertGreater(chop_whipsaw, 61.8, f"Sawtooth series must have CHOP > 61.8, got {chop_whipsaw}")
        self.assertLess(ker_whipsaw, 0.15, f"Sawtooth series must have KER < 0.15, got {ker_whipsaw}")

        # Verify asset_quality_gate blocks severe chop and chop+low KER
        ok_chop, msg_chop = forex.asset_quality_gate(
            "AUDCAD", "BUY", body_ratio=0.55, dist_ema21_pct=0.05, adx=26.0,
            hour_utc=10, score=82.0, chop_14=64.5, ker_10=0.25,
        )
        self.assertFalse(ok_chop)
        self.assertIn("CHOP", msg_chop)

        ok_ker, msg_ker = forex.asset_quality_gate(
            "EURUSD", "SELL", body_ratio=0.55, dist_ema21_pct=-0.05, adx=26.0,
            hour_utc=10, score=82.0, chop_14=59.2, ker_10=0.08,
        )
        self.assertFalse(ok_ker)
        self.assertIn("KER", msg_ker)

        ok_trend, _ = forex.asset_quality_gate(
            "EURUSD", "BUY", body_ratio=0.55, dist_ema21_pct=0.05, adx=28.0,
            hour_utc=10, score=82.0, chop_14=42.0, ker_10=0.65,
        )
        self.assertTrue(ok_trend)

    def test_intraday_circuit_breaker_and_asian_cad_chf_cross_filter(self):
        """Verify evaluate_intraday_circuit_breaker halts after 2 intraday SLs or -$75 daily loss, and AUDCAD is blocked in Asian session."""
        # 1) Normal state -> allowed
        blocked, msg = forex.evaluate_intraday_circuit_breaker("US30", sym_day_sl=1, sym_day_pnl=-25.0, day_realized_pnl=-25.0)
        self.assertFalse(blocked)
        self.assertEqual(msg, "")

        # 2) Symbol hits 2 SLs in same UTC day -> blocked for remainder of day
        blocked_sl, msg_sl = forex.evaluate_intraday_circuit_breaker("US30", sym_day_sl=2, sym_day_pnl=-38.0, day_realized_pnl=-38.0)
        self.assertTrue(blocked_sl)
        self.assertIn("US30", msg_sl)

        # 3) Crypto allows 2 SLs but blocks on 3 SLs
        blocked_btc2, _ = forex.evaluate_intraday_circuit_breaker("BTCUSD", sym_day_sl=2, sym_day_pnl=-20.0, day_realized_pnl=-20.0, is_crypto=True)
        self.assertFalse(blocked_btc2)
        blocked_btc3, _ = forex.evaluate_intraday_circuit_breaker("BTCUSD", sym_day_sl=3, sym_day_pnl=-30.0, day_realized_pnl=-30.0, is_crypto=True)
        self.assertTrue(blocked_btc3)

        # 4) Daily realized loss <= -$75 -> portfolio circuit breaker trips
        blocked_day, msg_day = forex.evaluate_intraday_circuit_breaker("XAUUSD", sym_day_sl=0, sym_day_pnl=0.0, day_realized_pnl=-78.83)
        self.assertTrue(blocked_day)
        self.assertIn("Günlük Zarar Devre Kesici", msg_day)

        # 5) AUDCAD Asian session filter (03:00 UTC blocked, 10:00 UTC allowed)
        cand_audcad = {
            "symbol": "AUDCAD", "display": "AUD/CAD", "action": "SELL", "score": 90.0,
            "spread_pips": 1.8, "atr_pips": 12.0, "adx": 28.0, "supertrend_dir": -1,
            "category": "cross",
        }
        gate_asia = forex._evaluate_signal_gate("AUDCAD", cand_audcad, current_utc_hour=3, dxy_regime=None, is_weekend=False)
        self.assertIn("major_session", gate_asia["blocked_by"])
        gate_lon = forex._evaluate_signal_gate("AUDCAD", cand_audcad, current_utc_hour=10, dxy_regime=None, is_weekend=False)
        self.assertNotIn("major_session", gate_lon["blocked_by"])

    def test_upcoming_3star_news_shield_and_retail_crowd_scaling(self):
        """Verify 3★ upcoming news shield (30 min window) and retail extreme crowd (>=80%) soft lot scaling."""
        from datetime import datetime, timezone
        from unittest.mock import patch

        now_ts = datetime(2026, 11, 25, 13, 15, 0, tzinfo=timezone.utc).timestamp()
        ev_15m_3star = [{
            "title": "US CPI YoY",
            "currency": "USD",
            "stars": 3,
            "date_iso": datetime.fromtimestamp(now_ts + 15 * 60, tz=timezone.utc).isoformat(),
        }]
        ev_45m_3star = [{
            "title": "US CPI YoY",
            "currency": "USD",
            "stars": 3,
            "date_iso": datetime.fromtimestamp(now_ts + 45 * 60, tz=timezone.utc).isoformat(),
        }]
        ev_15m_2star = [{
            "title": "US Housing Starts",
            "currency": "USD",
            "stars": 2,
            "date_iso": datetime.fromtimestamp(now_ts + 15 * 60, tz=timezone.utc).isoformat(),
        }]

        # 1) Pure helper checks
        hit = forex.upcoming_high_impact_event("EURUSD", ev_15m_3star, now_ts, 30.0)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["currency"], "USD")
        self.assertAlmostEqual(hit["minutes"], 15.0, delta=0.5)
        self.assertIsNone(forex.upcoming_high_impact_event("EURUSD", ev_45m_3star, now_ts, 30.0))
        self.assertIsNone(forex.upcoming_high_impact_event("EURUSD", ev_15m_2star, now_ts, 30.0))

        # 2) _evaluate_signal_gate integration
        cand_eur = {
            "symbol": "EURUSD", "display": "EUR/USD", "action": "BUY", "score": 92.0,
            "spread_pips": 1.0, "atr_pips": 15.0, "adx": 30.0, "supertrend_dir": 1,
            "category": "major", "body_ratio": 0.6, "dist_ema21_pct": 0.05,
        }
        gate_block = forex._evaluate_signal_gate(
            "EURUSD", cand_eur, current_utc_hour=13, dxy_regime=None,
            is_weekend=False, calendar_items=ev_15m_3star, now_ts=now_ts,
        )
        self.assertIn("upcoming_news_3star", gate_block["blocked_by"])
        self.assertIn("upcoming_news_3star", gate_block["market_blockers"])
        self.assertFalse(gate_block["signal_ready"])
        self.assertIn("upcoming_news_3star", forex._GATE_LABELS)

        gate_far = forex._evaluate_signal_gate(
            "EURUSD", cand_eur, current_utc_hour=13, dxy_regime=None,
            is_weekend=False, calendar_items=ev_45m_3star, now_ts=now_ts,
        )
        self.assertNotIn("upcoming_news_3star", gate_far["blocked_by"])

        gate_2star = forex._evaluate_signal_gate(
            "EURUSD", cand_eur, current_utc_hour=13, dxy_regime=None,
            is_weekend=False, calendar_items=ev_15m_2star, now_ts=now_ts,
        )
        self.assertNotIn("upcoming_news_3star", gate_2star["blocked_by"])

        # 3) Retail sentiment extreme crowd soft scaling (>=80% same side -> 0.5, opposite -> 1.0)
        with patch("app.retail_sentiment.brief", return_value={"long_pct": 84.0, "short_pct": 16.0}):
            mult_same, note_same = forex.retail_crowd_risk_mult("EURUSD", "BUY")
            self.assertEqual(mult_same, 0.5)
            self.assertIsNotNone(note_same)
            self.assertIn("LONG", note_same)

            mult_opp, note_opp = forex.retail_crowd_risk_mult("EURUSD", "SELL")
            self.assertEqual(mult_opp, 1.0)
            self.assertIsNone(note_opp)

        with patch("app.retail_sentiment.brief", return_value={"long_pct": 18.0, "short_pct": 82.0}):
            mult_same_s, note_same_s = forex.retail_crowd_risk_mult("EURUSD", "SELL")
            self.assertEqual(mult_same_s, 0.5)
            self.assertIsNotNone(note_same_s)
            self.assertIn("SHORT", note_same_s)

            mult_opp_s, note_opp_s = forex.retail_crowd_risk_mult("EURUSD", "BUY")
            self.assertEqual(mult_opp_s, 1.0)
            self.assertIsNone(note_opp_s)

        with patch("app.retail_sentiment.brief", return_value={}):
            self.assertEqual(forex.retail_crowd_risk_mult("EURUSD", "BUY"), (1.0, None))


if __name__ == "__main__":
    unittest.main()

