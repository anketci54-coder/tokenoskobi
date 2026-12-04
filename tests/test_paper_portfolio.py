import sqlite3
import unittest

from services.market import paper_portfolio as pf
from services.market.pair_watcher import USDT, WBNB

H = 3600.0


def make(trades, bnb=((0.0, 600.0),)):
    """trades: (decision, quote, analyzed_at, status, decided_at, series[(t, liq, tok)])"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, decision TEXT)")
    db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, quote TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL, tok REAL)")
    db.execute("CREATE TABLE bnb_price(t REAL, usdt REAL)")
    for i, (decision, quote, at, status, decided, pts) in enumerate(trades):
        db.execute("INSERT INTO analyses VALUES(?,?,?,?)", (f"t{i}", at, "OK", decision))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?)", (f"p{i}", f"t{i}", quote, status, decided, at + 30 * H))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", t, l, k) for t, l, k in pts])
    db.executemany("INSERT INTO bnb_price VALUES(?,?)", bnb)
    return db


FLAT = [(0.0, 1e6, 1e6), (6 * H, 1e6, 1e6)]          # çok derin havuz, fiyat sabit: yalnızca vergi+komisyon kaybı


class PortfolioTests(unittest.TestCase):
    def test_flat_price_loses_about_nineteen_percent_of_the_position(self):
        db = make([("ALLOW", USDT, 0.0, "KEPT", None, FLAT)])
        r = pf.simulate(db, "ALLOW", "worst", now=30 * H)
        self.assertEqual((r["trades"], r["closed"], r["open"]), (1, 1, 0))
        self.assertAlmostEqual(r["equity"], 1000 - 50 * 0.19, delta=0.6)   # 0,9*0,9 + komisyon
        self.assertLess(r["pnl_pct"], 0)

    def test_pulled_is_total_loss_in_worst_and_last_reading_in_best(self):
        pts = [(0.0, 100.0, 1000.0), (1 * H, 5.0, 1000.0)]
        db = make([("ALLOW", USDT, 0.0, "PULLED", 1 * H, pts)])
        worst = pf.simulate(db, "ALLOW", "worst", now=30 * H)
        best = pf.simulate(db, "ALLOW", "best", now=30 * H)
        self.assertAlmostEqual(worst["equity"], 950.0)
        self.assertGreater(best["equity"], worst["equity"])

    def test_cash_constraint_skips_without_looking_at_outcomes(self):
        trades = [("ALLOW", USDT, 0.0 + i, "KEPT", None, [(i, 1e6, 1e6), (6 * H + i, 1e6, 1e6)]) for i in range(25)]
        r = pf.simulate(make(trades), "ALLOW", "worst", now=30 * H)
        self.assertEqual((r["trades"], r["skipped_cash"]), (20, 5))     # 1000 / 50 = 20 eşzamanlı pozisyon

    def test_wbnb_trade_needs_a_bnb_price(self):
        db = make([("ALLOW", WBNB, 0.0, "KEPT", None, FLAT)], bnb=())
        r = pf.simulate(db, "ALLOW", "worst", now=30 * H)
        self.assertEqual((r["trades"], r["skipped_nodata"]), (0, 1))
        db = make([("ALLOW", WBNB, 0.0, "KEPT", None, FLAT)])
        self.assertEqual(pf.simulate(db, "ALLOW", "worst", now=30 * H)["trades"], 1)

    def test_open_position_is_valued_at_cost_and_not_closed(self):
        db = make([("ALLOW", USDT, 0.0, "KEPT", None, FLAT)])
        r = pf.simulate(db, "ALLOW", "worst", now=3 * H)
        self.assertEqual((r["open"], r["closed"]), (1, 0))
        self.assertEqual(r["equity"], 1000.0)

    def test_analysis_without_baseline_is_excluded_regardless_of_outcome(self):
        late = [(2 * H, 100.0, 1000.0), (7 * H, 120.0, 1000.0)]
        db = make([("ALLOW", USDT, 0.0, "KEPT", None, late), ("ALLOW", USDT, 0.0, "PULLED", 1.5 * H, late)])
        r = pf.simulate(db, "ALLOW", "worst", now=30 * H)
        self.assertEqual((r["trades"], r["skipped_nodata"]), (0, 2))

    def test_missing_tables_and_empty_report_do_not_crash(self):
        self.assertIsNone(pf.simulate(sqlite3.connect(":memory:"), "ALLOW", "worst"))
        self.assertIn("gerekli tablo bulunamadı", pf.report(sqlite3.connect(":memory:")))
        self.assertIn("sanal işlem yok", pf.report(make([]), now=30 * H))


class MomentumRuleTests(unittest.TestCase):
    """MOM30: analizden 30 dk sonra fiyat +%10..+50 ise gir; karar sınıfına bakmaz."""

    @staticmethod
    def series(liq30, tok30=1e6, end=(1e6, 1e6)):
        return [(0.0, 1e6, 1e6), (0.5 * H, liq30, tok30), (6.5 * H, *end)]

    def run_one(self, pts, decision="BLOCK", status="KEPT", decided=None, now=30 * H):
        db = make([(decision, USDT, 0.0, status, decided, pts)])
        return pf.simulate(db, "MOM30", "worst", now=now)

    def test_enters_when_price_rose_within_band_regardless_of_decision(self):
        r = self.run_one(self.series(1.2e6, end=(1.2e6, 1e6)))     # +%20 ve sabit kalır
        self.assertEqual((r["trades"], r["closed"]), (1, 1))
        self.assertIsNotNone(r["first_trade"])

    def test_does_not_enter_outside_band(self):
        self.assertEqual(self.run_one(self.series(1.0e6))["trades"], 0)       # yatay
        self.assertEqual(self.run_one(self.series(1.6e6))["trades"], 0)       # +%60: bantta değil
        self.assertEqual(self.run_one(self.series(0.8e6))["trades"], 0)       # düştü

    def test_pulled_before_entry_is_skipped_pulled_after_entry_is_total_loss(self):
        early = self.run_one(self.series(1.2e6), status="PULLED", decided=0.2 * H)
        self.assertEqual(early["trades"], 0)
        late = self.run_one(self.series(1.2e6), status="PULLED", decided=2 * H)
        self.assertEqual(late["trades"], 1)
        self.assertLess(late["equity"], 960)                                   # 50 USDT'nin tamamı gitti

    def test_not_yet_due_and_missing_entry_point_do_not_trade(self):
        self.assertEqual(self.run_one(self.series(1.2e6), now=0.2 * H)["trades"], 0)
        self.assertEqual(self.run_one([(0.0, 1e6, 1e6), (6.5 * H, 1e6, 1e6)])["trades"], 0)   # 30 dk noktası yok

    def test_entry_price_not_outcome_decides_eligibility(self):
        # Çıkışta batan token da, girişte bantta ise sayılır (hayatta kalma yanlılığı yok).
        r = self.run_one(self.series(1.2e6), status="PULLED", decided=3 * H)
        self.assertEqual(r["closed"], 1)
