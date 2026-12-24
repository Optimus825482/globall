"""P0 Görev 2 — MT5 işlem geçmişi raporu mutabakat testi.

Hedef: `ReportHistory-<hesap>.xlsx` (MT5 "İşlem Geçmişi Raporu") içindeki
dönem neti, kapanan pozisyon kırılımı ve strateji etiket dağılımını
raporun kendi hücreleriyle uzlaştıran, kalıcı bir otomatik test.

Rapor dosyası repoya KOPYALANMAZ; mutlak yoldan okunur. Dosya yoksa
test atlanır (skipTest).

Yöntem (raporun MT5 metodolojisine birebir uyan şekil-tabanlı ayrıştırma):
- Satırlar Türkçe bölüm başlıklarına değil, hücre şekline göre sınıflanır:
  * POZİSYON: kapanış fiyatı (c10) sayısal, bilet (c2) int, kâr (c13) sayısal.
  * EMİR: durum (c10) == 'filled'.
  * İŞLEM (deal): yön (c5) 'in'/'out'.
- Bilet/hesap numaraları test çıktısında kullanılmaz; raporda maskelenir.

Hesaplanan ve doğrulanan kimlik:
  kapanan pozisyon neti (komisyon+swap dahil)
    + önceki dönemde açılmış pozisyonların giriş komisyonları
    - bu dönem açılıp hâlâ açık olan girişlerin komisyonları
  = dönem neti (= tüm işlemlerin net toplamı = raporun 'Toplam Net Kar' hücresi)

Tasarım kararı: rapor anındaki AÇIK pozisyonların yüzen kâr/zararı dönem
netine KATILMAZ; bu hesap dönem netine yalnızca kapanmış pozisyonlar ve
komisyon ayrımıyla ulaşır (MT5 raporunun kendi metodolojisiyle aynı).
"""

import datetime as dt
import os
import unittest
import warnings

import openpyxl

REPORT_PATH = r"C:\Users\Erkan\Desktop\ReportHistory-53077151.xlsx"

# --- Beklenen değerler (görev tanımından sabit; geri kalan her şey xlsx'ten hesaplanır) ---
EXPECTED_POSITION_COUNT = 19          # kapanan pozisyon sayısı
EXPECTED_WINNERS = 15                 # brüt kârı pozitif işlem sayısı
EXPECTED_PERIOD_NET = 71.69           # dönem neti (USD)
EXPECTED_CLOSED_NET = 73.93           # kapanan 19 pozisyonun net toplamı
EXPECTED_OUT_COMMISSION = 5.20        # 19 çıkış işleminin komisyon toplamı
EXPECTED_OLD_ENTRY_COMMISSION = 1.91  # önceki dönem girişlerinin komisyonu
EXPECTED_OPEN_ENTRY_COMMISSION = 4.15 # bu dönem açılan 13 açık girişin komisyonu
EXPECTED_OLD_POSITION_COUNT = 7       # açılış emri bu raporda olmayan pozisyon
EXPECTED_OPEN_ENTRY_COUNT = 13        # hâlâ açık girişlerin işlem (in) sayısı
EXPECTED_PROFIT_FACTOR = 2.53         # rapor değeri 2.526944; tolerans ±0.05
EXPECTED_SHORTEST_HOLD_SECONDS = 28 * 60 + 41  # 28 dk 41 sn
EXPECTED_SHORTEST_HOLD_TOLERANCE_S = 60

# Strateji etiket dağılımı (açılış emri yorumu önekine göre)
EXPECTED_FRS_NET = 88.79
EXPECTED_FRS_COUNT = 11
EXPECTED_RADAR_NET = -5.25
EXPECTED_RADAR_COUNT = 1
EXPECTED_UNMATCHED_NET = -9.61
EXPECTED_UNMATCHED_COUNT = 7
GROUP_TOLERANCE = 0.02

TS_FORMAT = "%Y.%m.%d %H:%M:%S"


def _parse_ts(value):
    return dt.datetime.strptime(value, TS_FORMAT)


def _is_ts(value):
    if not isinstance(value, str) or len(value) < len(TS_FORMAT):
        return False
    try:
        _parse_ts(value)
        return True
    except ValueError:
        return False


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _cents(value):
    return int(round(value * 100))


class ReportData:
    """xlsx'ten şekil-tabanlı ayrıştırılmış pozisyon / emir / işlem kayıtları."""

    def __init__(self, path):
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=UserWarning)
            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                sheet = wb["Sheet1"] if "Sheet1" in wb.sheetnames else wb.active
                raw = [
                    tuple(row)
                    for row in sheet.iter_rows(
                        min_row=1, max_row=sheet.max_row, max_col=15, values_only=True
                    )
                ]
            finally:
                wb.close()

        self.positions = []   # kapanmış pozisyonlar (Pozisyonlar bölümü)
        self.orders = {}      # bilet -> açılış emri yorumu (Emirler bölümü)
        self.deals = []       # gerçekleşmeler (İşlemler bölümü)
        self.summary_net = None   # 'Toplam Net Kar' hücresi (yapısal tespit)
        self.summary_pf = None    # 'Kar Faktörü' hücresi (özet satırının bir altı)

        for i, row in enumerate(raw):
            if len(row) < 13 or row[0] is None:
                continue
            if isinstance(row[4], str) and row[4] in ("in", "out"):
                self.deals.append(
                    {
                        "ts": _parse_ts(row[0]),
                        "symbol": str(row[2]),
                        "order": int(row[7]),
                        "volume": float(row[5]),
                        "direction": row[4],
                        "commission": float(row[8]),
                        "fee": float(row[9]),
                        "swap": float(row[10]),
                        "profit": float(row[11]),
                    }
                )
            elif row[9] == "filled":
                self.orders[int(row[1])] = row[11] if isinstance(row[11], str) else ""
            elif (
                _is_ts(row[0])
                and isinstance(row[1], int)
                and _num(row[9])
                and _num(row[12])
            ):
                self.positions.append(
                    {
                        "ticket": int(row[1]),
                        "symbol": str(row[2]),
                        "volume": float(row[4]),
                        "open_ts": _parse_ts(row[0]),
                        "close_ts": _parse_ts(row[8]),
                        "commission": float(row[10]),
                        "swap": float(row[11]),
                        "profit": float(row[12]),
                        "net": round(float(row[12]) + float(row[10]) + float(row[11]), 2),
                    }
                )
            elif (
                isinstance(row[0], str)
                and _num(row[3])
                and _num(row[7])
                and _num(row[11])
                and self.summary_net is None
            ):
                # Özet bölümünün ilk satırı: 'Toplam Net Kar' | brüt kar | brüt zarar
                self.summary_net = float(row[3])
                if i + 1 < len(raw) and len(raw[i + 1]) > 3 and _num(raw[i + 1][3]):
                    self.summary_pf = float(raw[i + 1][3])

        self.out_deals_by_order = {
            d["order"]: d for d in self.deals if d["direction"] == "out"
        }
        closed_tickets = {p["ticket"] for p in self.positions}
        self.out_deals = [d for d in self.deals if d["direction"] == "out"]
        self.open_entry_deals = [
            d
            for d in self.deals
            if d["direction"] == "in"
            and d["order"] in self.orders
            and d["order"] not in closed_tickets
        ]
        self.old_positions = [p for p in self.positions if p["ticket"] not in self.orders]

        # Eski (önceki dönem) pozisyonların çıkış işlemleri: 'out' işleminin
        # Emir alanı kapanış emri bileti olduğu için pozisyon biletiyle
        # eşleşmez; sembol + kapanış zamanı + hacim üzerinden bağlanır.
        self.old_out_deals = {}
        claimed = set()
        for p in self.old_positions:
            match = None
            for d in self.out_deals:
                if id(d) in claimed:
                    continue
                if (
                    d["symbol"] == p["symbol"]
                    and d["ts"] == p["close_ts"]
                    and abs(d["volume"] - p["volume"]) < 1e-9
                ):
                    match = d
                    break
            if match is None:
                raise RuntimeError(
                    "eski pozisyon için çıkış işlemi eşleştirilemedi (sembol=%s, kapanış=%s)"
                    % (p["symbol"], p["close_ts"].strftime(TS_FORMAT))
                )
            claimed.add(id(match))
            self.old_out_deals[p["ticket"]] = match

    # --- türetilmiş ölçüler ---

    @property
    def closed_net(self):
        return round(sum(p["net"] for p in self.positions), 2)

    @property
    def old_entry_commission(self):
        """Önceki dönemde açılan pozisyonların giriş komisyonu (negatif toplam).

        Pozisyon komisyonu = giriş + çıkış komisyonu; çıkış komisyonu bu
        dönemdeki 'out' işleminden bilinir, fark girişe eşittir.
        """
        return round(
            sum(
                p["commission"] - self.old_out_deals[p["ticket"]]["commission"]
                for p in self.old_positions
            ),
            2,
        )

    @property
    def open_entry_commission(self):
        return round(sum(d["commission"] for d in self.open_entry_deals), 2)

    @property
    def out_commission(self):
        return round(sum(d["commission"] for d in self.out_deals), 2)

    @property
    def period_net(self):
        return round(self.closed_net - self.old_entry_commission + self.open_entry_commission, 2)

    @property
    def deals_net(self):
        return round(
            sum(
                d["profit"] + d["swap"] + d["commission"] + d["fee"]
                for d in self.deals
            ),
            2,
        )

    @property
    def winners(self):
        return sum(1 for p in self.positions if p["profit"] > 0)

    @property
    def profit_factor(self):
        """MT5 metodolojisi: işlem (deal) bazında profit+swap+komisyon+ücret;
        pozitiflerin toplamı / negatiflerin mutlak toplamı."""
        gross_profit = 0.0
        gross_loss = 0.0
        for d in self.deals:
            net = d["profit"] + d["swap"] + d["commission"] + d["fee"]
            if net > 0:
                gross_profit += net
            else:
                gross_loss += net
        if gross_loss == 0:
            return float("inf")
        return round(gross_profit / abs(gross_loss), 6)

    @property
    def shortest_hold_seconds(self):
        return min(
            (p["close_ts"] - p["open_ts"]).total_seconds() for p in self.positions
        )

    def strategy_groups(self):
        """Açılış emri yorumuna göre etiketleme; kanıtsız dağıtım yok.

        Kural: pozisyon bileti = açılış emri bileti (MT5 hedge). Emir bu
        rapordaysa yorum önekine göre 'FRS' / 'RADAR'; emir yoksa veya yorum
        eşleşmiyorsa 'unmatched'. Her pozisyon tam bir gruba düşer.
        """
        groups = {"FRS": [], "RADAR": [], "unmatched": []}
        for p in self.positions:
            comment = self.orders.get(p["ticket"], "")
            if comment.startswith("FRS"):
                groups["FRS"].append(p)
            elif comment.startswith("RADAR"):
                groups["RADAR"].append(p)
            else:
                groups["unmatched"].append(p)
        return groups


@unittest.skipUnless(os.path.exists(REPORT_PATH), "MT5 raporu bu makinede yok")
class TestMt5ReportReconciliation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = ReportData(REPORT_PATH)

    def test_1_period_net_winners_pf_shortest_hold(self):
        d = self.data
        self.assertEqual(len(d.positions), EXPECTED_POSITION_COUNT)
        self.assertEqual(d.winners, EXPECTED_WINNERS)

        # Dönem neti: pozisyon bazlı uzlaştırma zinciri
        self.assertAlmostEqual(d.period_net, EXPECTED_PERIOD_NET, delta=0.01)
        # Çapraz kontrol 1: tüm işlemlerin (in+out) net toplamı
        self.assertAlmostEqual(d.deals_net, d.period_net, delta=0.005)
        # Çapraz kontrol 2: raporun kendi 'Toplam Net Kar' hücresi
        self.assertIsNotNone(d.summary_net, "özet 'Toplam Net Kar' satırı bulunamadı")
        self.assertAlmostEqual(d.summary_net, d.period_net, delta=0.005)

        # Kâr faktörü: işlem bazlı MT5 metodolojisi
        self.assertAlmostEqual(d.profit_factor, EXPECTED_PROFIT_FACTOR, delta=0.05)
        if d.summary_pf is not None:
            self.assertAlmostEqual(d.summary_pf, d.profit_factor, delta=0.005)

        # En kısa kapanış süresi
        self.assertAlmostEqual(
            d.shortest_hold_seconds,
            EXPECTED_SHORTEST_HOLD_SECONDS,
            delta=EXPECTED_SHORTEST_HOLD_TOLERANCE_S,
        )

    def test_2_commission_identity_at_cent_precision(self):
        d = self.data
        self.assertAlmostEqual(d.closed_net, EXPECTED_CLOSED_NET, delta=0.01)
        self.assertAlmostEqual(abs(d.out_commission), EXPECTED_OUT_COMMISSION, delta=0.01)
        self.assertEqual(len(d.old_positions), EXPECTED_OLD_POSITION_COUNT)
        self.assertAlmostEqual(
            abs(d.old_entry_commission), EXPECTED_OLD_ENTRY_COMMISSION, delta=0.01
        )
        self.assertEqual(len(d.open_entry_deals), EXPECTED_OPEN_ENTRY_COUNT)
        self.assertAlmostEqual(
            abs(d.open_entry_commission), EXPECTED_OPEN_ENTRY_COMMISSION, delta=0.01
        )

        # Kimlik: 73.93 + 1.91 - 4.15 = 71.69 — sent (kuruş) hassasiyetinde
        identity = (
            _cents(d.closed_net)
            - _cents(d.old_entry_commission)
            + _cents(d.open_entry_commission)
        )
        self.assertEqual(identity, _cents(EXPECTED_PERIOD_NET))
        self.assertEqual(
            identity, _cents(d.deals_net), "pozisyon bazlı ve işlem bazlı net sent düzeyinde farklı"
        )

    def test_3_strategy_label_distribution(self):
        d = self.data
        groups = d.strategy_groups()

        # Tüm pozislar tam bir gruba düşer; kanıtsız artık/dağıtım yok.
        self.assertEqual(
            sum(len(g) for g in groups.values()), len(d.positions),
            "gruplar 19 pozisyonu eksiksiz ve tekil bölmeli",
        )

        frs = round(sum(p["net"] for p in groups["FRS"]), 2)
        radar = round(sum(p["net"] for p in groups["RADAR"]), 2)
        unmatched = round(sum(p["net"] for p in groups["unmatched"]), 2)

        self.assertEqual(len(groups["FRS"]), EXPECTED_FRS_COUNT)
        self.assertAlmostEqual(frs, EXPECTED_FRS_NET, delta=GROUP_TOLERANCE)
        self.assertEqual(len(groups["RADAR"]), EXPECTED_RADAR_COUNT)
        self.assertAlmostEqual(radar, EXPECTED_RADAR_NET, delta=GROUP_TOLERANCE)
        self.assertEqual(len(groups["unmatched"]), EXPECTED_UNMATCHED_COUNT)
        self.assertAlmostEqual(unmatched, EXPECTED_UNMATCHED_NET, delta=GROUP_TOLERANCE)

        # Grup netleri toplamı = kapanan pozisyon neti (sent hassasiyeti)
        self.assertEqual(
            _cents(frs) + _cents(radar) + _cents(unmatched), _cents(d.closed_net)
        )


if __name__ == "__main__":
    unittest.main()
