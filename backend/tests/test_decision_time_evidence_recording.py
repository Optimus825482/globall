# -*- coding: utf-8 -*-
"""PAKET B-6 (kullanıcı onaylı salt-kayıt eki) birim testleri.

Kapsam:
1. `decision_journal.backend_git_sha()` — env kanıtı + kanıt yokken hata fırlatmama.
2. `forex._journal_decision(force=True)` — karar-anı kanıt alanları `ekstra`'ya
   yazılır: decision_ts_utc_ms, decision_bid/ask, decision_quote_ts_utc_ms,
   planned_entry_price, planned_sl_price (mutlak), backend_git_sha.
3. Davranış değişmez: journal kapalıyken (flag False, force=False) hiçbir kayıt
   yazılmaz; emir akışına dokunulmaz.
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import decision_journal as dj  # noqa: E402


class BackendGitShaTests(unittest.TestCase):
    def test_source_commit_otomatik_oncelikli(self):
        """Coolify runtime enjeksiyonu (SOURCE_COMMIT) her zaman kazanır:
        her dağıtımda elle güncelleme gerektirmez."""
        env = {"SOURCE_COMMIT": "auto1234567890", "BACKEND_GIT_SHA": "53aacad7dead"}
        with mock.patch.dict("os.environ", env, clear=False):
            sha, src = dj.backend_git_sha_with_source()
            self.assertEqual(sha, "auto1234567890")
            self.assertEqual(src, "env_auto:SOURCE_COMMIT")
            self.assertEqual(dj.backend_git_sha(), "auto1234567890")

    def test_unknown_deger_kanit_sayilmaz(self):
        """Coolify commit bilinmediğinde SOURCE_COMMIT='unknown' yazar;
        bu kanıt DEĞİLDİR → sıradaki kaynağa düşer."""
        env = {"SOURCE_COMMIT": "unknown", "BACKEND_GIT_SHA": "53aacad7dead"}
        with mock.patch.dict("os.environ", env, clear=False):
            sha, src = dj.backend_git_sha_with_source()
            self.assertEqual(sha, "53aacad7dead")
            self.assertEqual(src, "env:BACKEND_GIT_SHA")

    def test_env_kaniti_oncelikli_eski_yol(self):
        env = {"SOURCE_COMMIT": "", "BACKEND_GIT_SHA": "abcdef1234567890"}
        with mock.patch.dict("os.environ", env, clear=False):
            self.assertEqual(dj.backend_git_sha(), "abcdef1234567890")

    def test_kanit_yokken_none_ve_hata_firlatmaz(self):
        env = {"BACKEND_GIT_SHA": "", "SOURCE_COMMIT": "", "GIT_COMMIT_SHA": ""}
        with mock.patch.dict("os.environ", env, clear=False):
            # git çalışmasa bile fonksiyon None dönmeli; exception yok.
            try:
                value, src = dj.backend_git_sha_with_source()
            except Exception as exc:  # noqa: BLE001
                self.fail(f"backend_git_sha_with_source hata fırlattı: {exc}")
            # Yerel repo'da git rev-parse çalışabilir; o zaman git kanıtı olur.
            self.assertTrue(
                (value is None and src == "none")
                or (isinstance(value, str) and src == "git"),
                f"beklenmedik: {value!r} / {src!r}",
            )


class JournalDecisionEkstraTests(unittest.TestCase):
    """forex._journal_decision karşısında ekstra zenginliği (force=True yolu)."""

    def _write_and_read(self, tmp_path, *, tick, sembol="EURUSD", yon="BUY",
                        fiyat=1.0800, sl=20.0):
        from app.routers import forex as fx

        journal = dj.DecisionJournal(path=tmp_path / "dj.jsonl")
        with mock.patch.object(fx, "_get_decision_journal", return_value=journal):
            with mock.patch.object(fx, "_TICK_CACHE", {sembol: tick}):
                with mock.patch.object(fx, "get_symbol_trading_specs",
                                       return_value={"pip_size": 0.0001}):
                    fx._journal_decision(
                        sinyal_id="fp-test", sembol=sembol, yon=yon,
                        strateji="FRS", fiyat=fiyat, sl=sl,
                        ret_nedeni=None, dolum="pending",
                        ekstra={"kanal": "FRS", "shadow_repeat": False},
                        force=True,
                    )
        rows = journal.read_all()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_karar_ani_alanlari_ekstra_yazilir(self, tmp_path=None):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            import pathlib
            tmp = pathlib.Path(td)
            tick = {"bid": 1.0790, "ask": 1.0797, "updated_at": 1798000000.5}
            rec = self._write_and_read(tmp, tick=tick)
            e = rec.ekstra
            self.assertIn("decision_ts_utc_ms", e)
            self.assertEqual(e["decision_bid"], 1.0790)
            self.assertEqual(e["decision_ask"], 1.0797)
            self.assertEqual(e["decision_quote_ts_utc_ms"], 1798000000500)
            self.assertEqual(e["planned_entry_price"], 1.0800)
            # BUY: mutlak SL = giriş − sl_pips × pip
            self.assertAlmostEqual(e["planned_sl_price"], 1.0800 - 20 * 0.0001, places=6)
            self.assertEqual(e["planned_sl_source"], "entry_pm_sl_pips")
            self.assertEqual(e["kanal"], "FRS")  # mevcut alanlar korunur

    def test_sell_yonu_sl_ustte(self, tmp_path=None):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            import pathlib
            tmp = pathlib.Path(td)
            rec = self._write_and_read(tmp, tick={"bid": 1.0790, "ask": 1.0797,
                                                  "updated_at": 1798000000.5},
                                       yon="SELL")
            self.assertAlmostEqual(rec.ekstra["planned_sl_price"],
                                   1.0800 + 20 * 0.0001, places=6)

    def test_kotasyon_yoksa_kanit_eksik_yazilir_kayit_engellenmez(self, tmp_path=None):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            import pathlib
            tmp = pathlib.Path(td)
            rec = self._write_and_read(tmp, tick={})
            self.assertNotIn("decision_bid", rec.ekstra)
            self.assertNotIn("decision_quote_ts_utc_ms", rec.ekstra)
            self.assertIn("decision_ts_utc_ms", rec.ekstra)  # karar zamanı yine yazılır

    def test_flag_kapali_force_yok_kayit_yazilmaz(self, tmp_path=None):
        """Davranış değişmedi: decision_journal_enabled=False iken normal akış
        kayıt yazmaz (yalnız force=True gölge yolları kendi bayrağıyla yazar)."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            import pathlib
            tmp = pathlib.Path(td)
            from app.routers import forex as fx

            journal = dj.DecisionJournal(path=tmp / "dj.jsonl")
            with mock.patch.object(fx, "_get_decision_journal", return_value=journal):
                with mock.patch.object(fx._AUTO_SETTINGS, "decision_journal_enabled", False):
                    fx._journal_decision(
                        sinyal_id="fp2", sembol="EURUSD", yon="BUY", strateji="FRS",
                        fiyat=1.0800, sl=20.0, ret_nedeni=None, dolum="pending",
                        ekstra={"kanal": "FRS"}, force=False,
                    )
            self.assertEqual(journal.read_all(), [])


if __name__ == "__main__":
    unittest.main()
