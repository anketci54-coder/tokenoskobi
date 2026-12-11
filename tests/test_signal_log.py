import sqlite3
import unittest

from services.market import signal_log as sl
from services.market.pair_watcher import USDT

H = 3600.0


def make(items):
    """items: (analyzed_at, status, series[(t, liq, tok)])"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, decision TEXT, packet_id TEXT, sell_state TEXT, attempts INTEGER DEFAULT 1)")
    db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, quote TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL, tok REAL)")
    db.execute("CREATE TABLE bnb_price(t REAL, usdt REAL)")
    for i, (at, status, pts) in enumerate(items):
        db.execute("INSERT INTO analyses(token, analyzed_at, status, decision, packet_id, sell_state) VALUES(?,?,?,?,?,?)", (f"t{i}", at, "OK", "WAIT", None, None))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?)", (f"p{i}", f"t{i}", USDT, status, None, at + 30 * H))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", t, l, k) for t, l, k in pts])
    return db


def pts(mult):
    return [(0.0, 1e6, 1e6), (1800.0, 1e6 * mult, 1e6), (1900.0, 1e6 * mult, 1e6), (6 * H + 1800, 1e6 * mult, 1e6)]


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


class SellTestGroupTests(unittest.TestCase):
    def test_live_pass_and_retro_pass_are_separate_groups(self):
        db = make([(0.0, "KEPT", pts(1.2)), (0.0, "KEPT", pts(1.2)), (0.0, "KEPT", pts(1.2))])
        sl.record_signals(db, now=1900.0)
        for col in ("sim_status TEXT", "retro_status TEXT", "sim_version INTEGER", "retro_version INTEGER"):
            db.execute("ALTER TABLE signals ADD COLUMN " + col)
        db.execute("UPDATE signals SET sim_status='PASS', sim_version=" + str(sl.SIM_VERSION) + " WHERE pair='p0'")               # canlı test geçti
        db.execute("UPDATE signals SET retro_status='PASS', retro_version=" + str(sl.SIM_VERSION) + " WHERE pair='p1'")           # eski sinyal, bugünkü testle geçti
        db.execute("UPDATE signals SET retro_status='NO_SELL', retro_version=" + str(sl.SIM_VERSION) + " WHERE pair='p2'")
        g = sl.stats(db, now=8 * H)["holds"]["360"]
        self.assertEqual((g["fired"]["n"], g["fired_pass"]["n"], g["fired_clean"]["n"]), (3, 1, 2))   # karar rozeti yalnızca canlı grubu sayar


class SellTestVersionTests(unittest.TestCase):
    def _db(self):
        db = make([(0.0, "KEPT", pts(1.2)), (0.0, "KEPT", pts(1.2))])
        sl.record_signals(db, now=1900.0)
        for col in ("sim_status TEXT", "retro_status TEXT", "sim_version INTEGER", "retro_version INTEGER"):
            db.execute("ALTER TABLE signals ADD COLUMN " + col)
        return db

    def test_old_version_results_do_not_count_and_are_labelled(self):
        db = self._db()
        db.execute("UPDATE signals SET sim_status='PASS' WHERE pair='p0'")                    # sürüm yok = eski tek bloklu sürüm
        db.execute("UPDATE signals SET retro_status='PASS', retro_version=1 WHERE pair='p1'")
        out = sl.stats(db, now=8 * H)
        g = out["holds"]["360"]
        self.assertEqual((g["fired_pass"]["n"], g["fired_clean"]["n"]), (0, 0))
        self.assertEqual(out["sim"].get("OLD_VERSION"), 1)

    def test_live_current_version_result_is_counted_as_its_status_not_old_version(self):
        db = self._db()
        db.execute("UPDATE signals SET sim_status='PASS', sim_version=? WHERE pair='p0'", (sl.SIM_VERSION,))     # retro_version boş: canlı kayıt
        out = sl.stats(db, now=8 * H)
        self.assertEqual(out["sim"].get("PASS"), 1)
        self.assertNotIn("OLD_VERSION", out["sim"])

    def test_live_pass_signals_waiting_for_their_horizon_are_counted_as_pending(self):
        db = self._db()
        db.execute("UPDATE signals SET sim_status='PASS', sim_version=?", (sl.SIM_VERSION,))
        g = sl.stats(db, now=2 * H)["holds"]["360"]["fired_pass"]                 # 6 saat dolmadı
        self.assertEqual((g["n"], g["pending"]), (0, 2))

    def test_decision_fields(self):
        db = self._db()
        db.execute("UPDATE signals SET sim_status='PASS', sim_version=" + str(sl.SIM_VERSION) + "")
        out = sl.stats(db, now=8 * H)
        self.assertEqual((out["decision"]["n"], out["decision"]["days"]), (60, 14))
        self.assertIn("days", out["holds"]["360"]["fired_pass"])
        self.assertIn("top_share", out["holds"]["360"]["fired_pass"])

    def test_permanently_missing_entry_is_counted_not_pending(self):
        db = make([(0.0, "KEPT", [(0.0, 1e6, 1e6), (1800.0, 1.2e6, 1e6)])])               # değerlendirmeden sonra okuma hiç gelmedi
        sl.record_signals(db, now=1900.0)
        g = sl.stats(db, now=8 * H)["holds"]["360"]["fired"]
        self.assertEqual((g["n"], g["pending"], g["missing"]), (0, 0, 1))


class ControlGroupTests(unittest.TestCase):
    def test_control_group_and_difference(self):
        items = [(0.0, "KEPT", pts(1.2))] * 6 + [(0.0, "KEPT", pts(1.0))] * 6          # 6 sinyal veren (+%20), 6 vermeyen (0)
        db = make(items)
        sl.record_signals(db, now=1900.0)
        for col in ("sim_status TEXT", "sim_version INTEGER"):
            db.execute("ALTER TABLE signals ADD COLUMN " + col)
        db.execute("UPDATE signals SET sim_status='PASS', sim_version=" + str(sl.SIM_VERSION))
        g = sl.stats(db, now=8 * H)["holds"]["360"]["fired_pass"]
        self.assertEqual((g["n"], g["control"]["n"]), (6, 6))
        self.assertGreater(g["vs_control"]["diff"], 0)
        self.assertEqual(len(g["vs_control"]["ci"]), 2)

    def test_no_difference_estimate_with_tiny_control(self):
        db = make([(0.0, "KEPT", pts(1.2))] * 6 + [(0.0, "KEPT", pts(1.0))])
        sl.record_signals(db, now=1900.0)
        for col in ("sim_status TEXT", "sim_version INTEGER"):
            db.execute("ALTER TABLE signals ADD COLUMN " + col)
        db.execute("UPDATE signals SET sim_status='PASS', sim_version=" + str(sl.SIM_VERSION))
        self.assertIsNone(sl.stats(db, now=8 * H)["holds"]["360"]["fired_pass"]["vs_control"])


class AuditFixTests(unittest.TestCase):
    def test_sell_state_is_snapshotted_at_signal_time(self):
        db = make([(0.0, "KEPT", pts(1.2))])
        db.execute("UPDATE analyses SET sell_state='UNKNOWN:NO_RPC_OR_POOL', attempts=2 WHERE token='t0'")
        sl.record_signals(db, now=1900.0)
        db.execute("UPDATE analyses SET sell_state='OK:SELLS_OBSERVED' WHERE token='t0'")    # sonradan yeniden ölçüm
        g = sl.stats(db, now=8 * H)["holds"]["360"]
        self.assertEqual(g["fired_sold"]["n"], 0)                                           # geriye dönük sızmaz

    def test_one_signal_per_token_and_gap_guard(self):
        db = make([(0.0, "KEPT", pts(1.2))])
        db.execute("INSERT INTO pairs VALUES('p9','t0',?,'KEPT',NULL,?)", (USDT, 30 * H))
        db.executemany("INSERT INTO liq_series VALUES('p9',?,?,?)", [(t, l, k) for t, l, k in pts(1.2)])
        sl.record_signals(db, now=1900.0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 1)
        close = make([(0.0, "KEPT", [(0.0, 1e6, 1e6), (300.0, 1.2e6, 1e6)])])
        sl.record_signals(close, now=1900.0)       # taban ve giriş noktası aynı yere yakın: değerlendirme yok
        self.assertEqual(close.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 0)

    def test_wbnb_exit_uses_bnb_price_change(self):
        from services.market.pair_watcher import WBNB
        flat = [(0.0, 1e3, 1e6), (1800.0, 1.2e3, 1e6), (1900.0, 1.2e3, 1e6), (6 * H + 1800, 1.2e3, 1e6)]
        def run(bnb_out):
            db = make([(0.0, "KEPT", flat)])
            db.execute("UPDATE pairs SET quote=?", (WBNB,))
            sl.record_signals(db, now=1900.0)
            db.execute("UPDATE signals SET quote=?", (WBNB,))
            db.executemany("INSERT INTO bnb_price VALUES(?,?)", [(1800.0, 600.0), (6 * H + 1800, bnb_out)])
            return sl.stats(db, now=8 * H)["holds"]["360"]["fired"]["mean"]
        self.assertGreater(run(660.0), run(600.0))                                          # BNB %10 yükselince USDT getirisi artar
