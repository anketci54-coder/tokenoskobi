import sqlite3
import unittest

from services.market import signal_log as sl
from services.market.pair_watcher import USDT

H = 3600.0


def make(items):
    """items: (analyzed_at, status, series[(t, liq, tok)])"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, decision TEXT, packet_id TEXT, sell_state TEXT)")
    db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, quote TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL, tok REAL)")
    db.execute("CREATE TABLE bnb_price(t REAL, usdt REAL)")
    for i, (at, status, pts) in enumerate(items):
        db.execute("INSERT INTO analyses VALUES(?,?,?,?,?,?)", (f"t{i}", at, "OK", "WAIT", None, None))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?)", (f"p{i}", f"t{i}", USDT, status, None, at + 30 * H))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", t, l, k) for t, l, k in pts])
    return db


def pts(mult):
    return [(0.0, 1e6, 1e6), (1800.0, 1e6 * mult, 1e6), (6 * H + 1800, 1e6 * mult, 1e6)]


class SignalTests(unittest.TestCase):
    def test_fires_inside_band_only(self):
        db = make([(0.0, "KEPT", pts(1.2)), (0.0, "KEPT", pts(1.8)), (0.0, "KEPT", pts(1.0))])
        self.assertEqual(sl.record_signals(db, now=1900.0), 1)
        self.assertEqual(db.execute("SELECT COUNT(*), SUM(fired) FROM signals").fetchone(), (3, 1))

    def test_evaluated_once_per_pair(self):
        db = make([(0.0, "KEPT", pts(1.2))])
        self.assertEqual(sl.record_signals(db, now=1900.0), 1)
        self.assertEqual(sl.record_signals(db, now=2000.0), 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 1)

    def test_pulled_pair_is_skipped(self):
        db = make([(0.0, "PULLED", pts(1.2))])
        self.assertEqual(sl.record_signals(db, now=1900.0), 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 0)

    def test_outside_window_nothing_recorded(self):
        db = make([(0.0, "KEPT", pts(1.2))])
        self.assertEqual(sl.record_signals(db, now=1000.0), 0)             # giriş anı gelmedi
        self.assertEqual(sl.record_signals(db, now=10 * H), 0)             # pencere geçti
        self.assertEqual(db.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 0)

    def test_missing_entry_point_records_nothing(self):
        db = make([(0.0, "KEPT", [(0.0, 1e6, 1e6)])])
        sl.record_signals(db, now=1900.0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 0)

    def test_stats_pending_then_resolved(self):
        db = make([(0.0, "KEPT", pts(1.2))])
        sl.record_signals(db, now=1900.0)
        early = sl.stats(db, now=2 * H)["holds"]["360"]["fired"]
        self.assertEqual((early["n"], early["pending"]), (0, 1))
        late = sl.stats(db, now=8 * H)["holds"]["360"]["fired"]
        self.assertEqual((late["n"], late["pending"], late["enough"]), (1, 0, False))
        self.assertLess(late["mean"], 0.2)     # vergi ve komisyon sonrası

    def test_never_raises_without_tables(self):
        db = sqlite3.connect(":memory:")
        self.assertEqual(sl.record_signals(db, now=1.0), 0)
        self.assertIsNone(sl.stats(db, now=1.0))
        self.assertEqual(sl.recent(db), [])


if __name__ == "__main__":
    unittest.main()


class GasTests(unittest.TestCase):
    def test_gas_is_subtracted_and_sold_group_filters_by_sell_state(self):
        db = make([(0.0, "KEPT", pts(1.2)), (0.0, "KEPT", pts(1.2))])
        db.execute("UPDATE analyses SET sell_state='OK:SELLS_OBSERVED' WHERE token='t0'")
        db.execute("UPDATE analyses SET sell_state='OK:SAMPLE_TOO_SMALL' WHERE token='t1'")
        sl.record_signals(db, now=1900.0)
        g = sl.stats(db, now=8 * H)["holds"]["360"]
        self.assertEqual((g["fired"]["n"], g["fired_sold"]["n"]), (2, 1))
        self.assertAlmostEqual(g["fired"]["mean"], g["fired_sold"]["mean"])
        with_gas = g["fired"]["mean"]
        orig = sl.GAS_USDT
        try:
            sl.GAS_USDT = 0.0
            no_gas = sl.stats(db, now=8 * H)["holds"]["360"]["fired"]["mean"]
        finally:
            sl.GAS_USDT = orig
        self.assertAlmostEqual(no_gas - with_gas, 2 * 0.30 / 10.0)
