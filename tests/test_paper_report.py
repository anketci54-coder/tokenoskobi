import sqlite3
import unittest

from services.market import paper_report as pp
from services.market.pair_watcher import WBNB

H = 3600.0


def make(pairs):
    """pairs: (decision, status, decided_at, [(t, liq, tok)])"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, decision TEXT)")
    db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, quote TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL, tok REAL)")
    for i, (decision, status, decided_at, pts) in enumerate(pairs):
        db.execute("INSERT INTO analyses VALUES(?,?,?,?)", (f"t{i}", 0.0, "OK", decision))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?)", (f"p{i}", f"t{i}", WBNB, status, decided_at, 24 * H))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", t, l, k) for t, l, k in pts])
    return db


class TradeMathTests(unittest.TestCase):
    def test_flat_price_without_tax_loses_only_fees_and_slippage(self):
        v = pp.trade(100.0, 1000.0, 100.0, 1000.0, 1.0, tax=0.0)
        self.assertLess(v, -0.004)    # iki komisyon (~%0,5) + kayma
        self.assertGreater(v, -0.03)

    def test_assumed_tax_costs_about_nineteen_percent_round_trip(self):
        self.assertLess(pp.trade(100.0, 1000.0, 100.0, 1000.0, 1.0), -0.18)

    def test_price_doubling_is_positive_and_smaller_pool_means_more_slippage(self):
        big = pp.trade(1000.0, 10000.0, 2000.0, 10000.0, 1.0, tax=0.0)
        small = pp.trade(5.0, 50.0, 10.0, 50.0, 1.0, tax=0.0)
        self.assertGreater(big, 0.9)
        self.assertLess(small, big)

    def test_invalid_reserves_give_none(self):
        self.assertIsNone(pp.trade(0.0, 1.0, 1.0, 1.0, 1.0))
        self.assertIsNone(pp.trade(1.0, 1.0, 1.0, 1.0, 0.0))


class ReportTests(unittest.TestCase):
    def test_pulled_is_total_loss_in_worst_case_and_last_reading_in_best_case(self):
        pts = [(0.0, 100.0, 1000.0), (0.5 * H, 10.0, 1000.0)]
        text = pp.report(make([("REVIEW", "PULLED", 0.5 * H, pts)]), now=30 * H)
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 1 · ölçülemeyen 0", text)
        self.assertIn("en kötü (çekilen = tamamen kayıp): ortanca %-100", text)
        self.assertIn("kârlı 0/1", text)

    def test_survivor_is_measured_with_slippage_and_tax(self):
        pts = [(0.0, 100.0, 1000.0), (H, 100.0, 1000.0)]
        text = pp.report(make([("REVIEW", "KEPT", None, pts)]), now=30 * H)
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 0 · ölçülemeyen 0", text)
        self.assertIn("en kötü (çekilen = tamamen kayıp): ortanca %-2", text)   

    def test_analysis_without_baseline_is_excluded_regardless_of_outcome(self):
        late = [(2 * H, 100.0, 1000.0), (3 * H, 120.0, 1000.0)]
        db = make([("REVIEW", "KEPT", None, late), ("REVIEW", "PULLED", 1.5 * H, late)])
        self.assertIn("1 sa: ölçülebilen yok", pp.report(db, now=30 * H))

    def test_missing_horizon_point_is_unmeasured_not_guessed(self):
        pts = [(0.0, 100.0, 1000.0), (1.5 * H, 100.0, 1000.0)]
        text = pp.report(make([("REVIEW", "KEPT", None, pts)]), now=30 * H)
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 0 · ölçülemeyen 1", text)

    def test_missing_tables_do_not_crash(self):
        self.assertIn("bulunamadı", pp.report(sqlite3.connect(":memory:")))
