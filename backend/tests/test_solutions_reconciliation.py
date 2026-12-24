"""P0 Görev A (COZUMLER.md) — bakiye farkı mutabakatı regresyon testi.

Kapsam: 23 Ara 2026 iki MT5 rapor kesiti arasındaki bakiye farkının
kanal dağılımı kimliği. Test ANONİM sabitlerle çalışır (hesap/bilet yok);
kaynak xlsx dosyaları varsa rapor hücrelerinden kesit değerlerini yeniden
okur, yoksa atlanır (skipTest).

Kimlikler (rapor anı içeriği, broker saati UTC+2):
  883.16 + (pencere gerçekleşen net + açık 7 giriş komisyonu) = 758.24
  kanal dağılımı (FRS/RADAR/EAP-M5/S3/diğer) toplamı = −124.92
  varlık farkı = bakiye farkı + (açık net değişimi) = −178.05

Kaynak: reports/fx_roadmap/solutions/p0_a_reconciliation.md
"""

import csv
import os
import unittest

HIST_PATH = r"C:\Users\Erkan\Desktop\ReportHistory-53077151.xlsx"
TRADE_PATH = r"C:\Users\Erkan\Desktop\ReportTrade-53077151.xlsx"
CSV_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "reports", "fx_roadmap", "solutions", "reconciliation.csv")
CSV_PATH = os.path.normpath(CSV_PATH)

# --- Anonim sabitler (p0_a_reconciliation.md ile aynı) ---
BAL_START = 883.16          # kesit-1 bakiyesi (son deal 08:02:13'te sabit)
BAL_END = 758.24            # kesit-2 bakiyesi
BAL_DELTA = -124.92
OPEN_NET_START = 36.86      # kesit-1 açık net (kâr 38.38 - swap 1.52)
OPEN_NET_END = -16.27       # kesit-2 açık net
EQUITY_START = 920.02
EQUITY_END = 741.97
EQUITY_DELTA = -178.05

# Kanal dağılımı (n, net USD): pencere kapananları + kesit-2'de açık 7 yeni girişin giriş komisyonu
CHANNEL_FRS = (25, -126.92)
CHANNEL_RADAR = (9, -12.07)
CHANNEL_EAP = (2, 4.56)
CHANNEL_S3 = (0, 0.00)
CHANNEL_OTHER = (2, 9.51)

OLD13_NET = -59.72          # eski 13 kimliğin işlem neti (komisyon+swap dahil)
OLD13_WINDOW_CONTRIB = -55.54   # eski 13'ün pencere bakiye katkısı (giriş kom. hariç)
OPEN_ENTRY_COMM = -1.95     # kesit-2'de açık 7 yeni girişin giriş komisyonu
POST_SNAP_ENTRY_COMM = -0.46    # kesit-2 içeriğinden sonra (12:35:59/12:36:00) açılan 2 girişin komisyonu

TOL = 0.01


class ChannelIdentityTests(unittest.TestCase):
    """Kaynak dosya gerektirmeyen kimlik testleri."""

    def test_channel_distribution_sums_to_balance_delta(self):
        total = (CHANNEL_FRS[1] + CHANNEL_RADAR[1] + CHANNEL_EAP[1]
                 + CHANNEL_S3[1] + CHANNEL_OTHER[1])
        self.assertAlmostEqual(total, BAL_DELTA, places=2)

    def test_equity_identity(self):
        # varlık farkı = bakiye farkı + açık net değişimi
        open_net_change = OPEN_NET_END - OPEN_NET_START
        self.assertAlmostEqual(open_net_change, -53.13, places=2)
        self.assertAlmostEqual(BAL_DELTA + open_net_change, EQUITY_DELTA, places=2)
        self.assertAlmostEqual(EQUITY_END - EQUITY_START, EQUITY_DELTA, places=2)

    def test_window_walk_identity(self):
        # eski13 pencere katkısı + sonrası açılanlar + açık giriş komisyonu = bakiye farkı
        # (eski13 pencere katkısı = işlem neti - giriş komisyonları; giriş komisyonları
        #  kesit-1'den önce bakiyeden düşülmüştü → fark: -59.72 - (-55.54) = -4.18)
        self.assertAlmostEqual(OLD13_NET - OLD13_WINDOW_CONTRIB, -4.18, places=2)
        mid_and_post = BAL_DELTA - OLD13_WINDOW_CONTRIB - OPEN_ENTRY_COMM
        self.assertAlmostEqual(mid_and_post, -67.43, places=2)

    def test_post_snapshot_entries_explained(self):
        # 13:27 başlık saatindeki gerçek bakiye, kesit-2 içeriğinden 2 giriş komisyonu düşük olur
        self.assertAlmostEqual(BAL_END + POST_SNAP_ENTRY_COMM, 757.78, places=2)


class ReportSourceTests(unittest.TestCase):
    """xlsx varsa rapor hücrelerinden kesit değerlerini yeniden üretir."""

    def _load(self, path):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl yok")
        if not os.path.exists(path):
            self.skipTest("MT5 raporu bu makinede yok: %s" % os.path.basename(path))
        import warnings
        warnings.filterwarnings("ignore")
        return openpyxl.load_workbook(path, data_only=True)

    def _num(self, v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def test_history_balance_and_open_net(self):
        wb = self._load(HIST_PATH)
        ws = wb.active
        balance = None
        open_rows = []
        in_open = False
        for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
            cells = [c.value for c in row]
            if any(isinstance(c, str) and c.strip().startswith("Bakiye") for c in cells):
                for c in cells:
                    if self._num(c) is not None and abs(self._num(c)) > 100:
                        balance = self._num(c)
                        break
            if any(isinstance(c, str) and c.strip().startswith("Açık pozisyon") for c in cells):
                in_open = True
                continue
            if in_open and any(isinstance(c, str) and "Dalgal" in c for c in cells):
                in_open = False
                continue
            if in_open and self._num(cells[1] if len(cells) > 1 else None) is not None \
                    and isinstance(cells[1], int) and cells[1] > 1000000000:
                open_rows.append(self._num(cells[11]))
        self.assertIsNotNone(balance, "Bakiye hücresi bulunamadı")
        self.assertAlmostEqual(balance, BAL_START, places=2)
        self.assertEqual(len(open_rows), 15, "kesit-1 açık pozisyon sayısı")
        self.assertAlmostEqual(sum(open_rows), 38.38, places=2)

    def test_trade_balance_and_open_net(self):
        wb = self._load(TRADE_PATH)
        ws = wb.active
        balance = None
        equity = None
        open_rows = []
        for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
            cells = [c.value for c in row]
            if any(isinstance(c, str) and c.strip().startswith("Bakiye") for c in cells):
                for c in cells:
                    if self._num(c) is not None and abs(self._num(c)) > 100:
                        balance = self._num(c)
                        break
            if any(isinstance(c, str) and c.strip().startswith("Varl") for c in cells):
                for c in cells:
                    if self._num(c) is not None and abs(self._num(c)) > 100:
                        equity = self._num(c)
                        break
            # açık pozisyon satırı: bilet int (c2), pnl (c11)
            if self._num(cells[1] if len(cells) > 1 else None) is not None \
                    and isinstance(cells[1], int) and cells[1] > 1000000000:
                open_rows.append(self._num(cells[10]))
        self.assertIsNotNone(balance)
        self.assertAlmostEqual(balance, BAL_END, places=2)
        self.assertEqual(len(open_rows), 9, "kesit-2 açık pozisyon sayısı")
        self.assertAlmostEqual(sum(open_rows), OPEN_NET_END, places=2)
        self.assertIsNotNone(equity)
        self.assertAlmostEqual(equity, EQUITY_END, places=2)


class ReconciliationCsvTests(unittest.TestCase):
    """Üretilen CSV'nin pencere katkıları bakiye farkına kapanır."""

    def test_csv_window_contributions_sum(self):
        if not os.path.exists(CSV_PATH):
            self.skipTest("reconciliation.csv yok")
        with open(CSV_PATH, encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        total = 0.0
        for r in rows:
            v = (r.get("pencere_katkisi_usd") or "").strip()
            if v:
                total += float(v)
        self.assertAlmostEqual(total, BAL_DELTA, places=2)
        self.assertEqual(len(rows), 42)


if __name__ == "__main__":
    unittest.main()
