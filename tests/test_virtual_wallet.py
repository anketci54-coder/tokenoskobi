import sqlite3
import unittest

from services.market import virtual_wallet as vw
from services.market.pair_watcher import USDT

H = 3600.0
T0 = vw.START_T + 100.0


def make(items, bnb=()):
    """items: (entry_t, pool_usdt, status, decided, growth_after_6h)"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE signals(pair TEXT, rule TEXT, token TEXT, analyzed_at REAL, evaluated_at REAL, entry_t REAL, entry_liq REAL,"
               " entry_tok REAL, mom REAL, fired INTEGER, quote TEXT)")
    db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, quote TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL, tok REAL)")
    db.execute("CREATE TABLE bnb_price(t REAL, usdt REAL)")
    for i, (t, pool, status, decided, growth) in enumerate(items):
        db.execute("INSERT INTO signals VALUES(?,?,?,?,?,?,?,?,?,?,?)", (f"p{i}", "MOM30", f"t{i}", t - 1800, t, t, pool, pool, 0.2, 1, USDT))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?)", (f"p{i}", f"t{i}", USDT, status, decided, t + 30 * H))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", t, pool, pool), (f"p{i}", t + 30, pool, pool), (f"p{i}", t + 6 * H, pool * growth, pool)])
    db.executemany("INSERT INTO bnb_price VALUES(?,?)", bnb)
    return db


class WalletTests(unittest.TestCase):
    def test_signals_before_start_are_ignored(self):
        db = make([(vw.START_T - 10, 1e5, "KEPT", None, 1.0)])
        self.assertEqual(vw.simulate(db, now=vw.START_T + 20 * H)["taken"], 0)

    def test_size_is_min_of_balance_pool_and_cap(self):
        big = vw.simulate(make([(T0, 1e6, "KEPT", None, 1.0)]), now=T0 + 10 * H)
        self.assertAlmostEqual(big["avg_size"], 50.0)                    # %5 x 1000 = 50 = tavan
        small = vw.simulate(make([(T0, 4000.0, "KEPT", None, 1.0)]), now=T0 + 10 * H)
        self.assertAlmostEqual(small["avg_size"], 20.0)                  # havuz %0,5 x 4000 = 20
        tiny = vw.simulate(make([(T0, 600.0, "KEPT", None, 1.0)]), now=T0 + 10 * H)
        self.assertEqual((tiny["taken"], tiny["skipped_small"]), (0, 1))  # 3 USDT < alt sınır

    def test_pulled_before_exit_is_total_loss_plus_buy_gas(self):
        db = make([(T0, 1e6, "PULLED", T0 + H, 0.01)])
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertAlmostEqual(r["cash"], 1000 - 50 - vw.GAS_USDT)
        self.assertEqual((r["closed"], r["wins"]), (1, 0))

    def test_open_position_valued_at_cost_and_cash_limits_trades(self):
        items = [(T0 + i, 1e6, "KEPT", None, 1.0) for i in range(30)]
        r = vw.simulate(make(items), now=T0 + H)
        self.assertEqual(r["closed"], 0)
        self.assertGreater(r["skipped_cash"], 0)
        self.assertAlmostEqual(r["equity"], 1000 - r["taken"] * vw.GAS_USDT, delta=0.01)

    def test_winning_trade_updates_balance(self):
        r = vw.simulate(make([(T0, 1e6, "KEPT", None, 1.5)]), now=T0 + 10 * H)
        self.assertGreater(r["equity"], 1000)
        self.assertEqual(r["wins"], 1)

    def test_missing_tables_returns_none(self):
        self.assertIsNone(vw.simulate(sqlite3.connect(":memory:"), now=1.0))


if __name__ == "__main__":
    unittest.main()


class AuditFixTests(unittest.TestCase):
    def test_unresolved_position_is_separated_and_worst_equity_reported(self):
        db = make([(T0, 1e6, "KEPT", None, 1.0)])
        db.execute("UPDATE pairs SET watch_until=?", (T0 + 1 * H,))        # izleme ufku kapsamıyor
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertEqual((r["open"], r["unresolved"], r["closed"]), (0, 1, 0))
        self.assertAlmostEqual(r["unresolved_cost"], 50.0)
        self.assertAlmostEqual(r["equity_worst"], r["equity"] - 50.0)

    def test_wbnb_exit_uses_bnb_price_change(self):
        from services.market.pair_watcher import WBNB
        def run(bnb_out):
            db = make([(T0, 1e6, "KEPT", None, 1.0)])
            db.execute("UPDATE signals SET quote=?", (WBNB,))
            db.execute("UPDATE pairs SET quote=?", (WBNB,))
            db.executemany("INSERT INTO bnb_price VALUES(?,?)", [(T0, 600.0), (T0 + 6 * H, bnb_out)])
            return vw.simulate(db, now=T0 + 10 * H)["equity"]
        self.assertGreater(run(660.0), run(600.0))


class DashboardDataTests(unittest.TestCase):
    def test_positions_and_curve_for_panel(self):
        db = make([(T0, 1e6, "KEPT", None, 1.5), (T0 + 60, 1e6, "KEPT", None, 1.0)])
        r = vw.simulate(db, now=T0 + 6 * H + 30)               # ilki kapandı, ikincisi açık
        states = sorted(p["state"] for p in r["positions"])
        self.assertEqual(states, ["closed", "open"])
        closed = next(p for p in r["positions"] if p["state"] == "closed")
        self.assertIsNotNone(closed["pnl"])
        self.assertEqual(r["curve"][0], (vw.START_T, vw.START_CASH))
        self.assertEqual(len(r["curve"]), 2)


class LivePnlTests(unittest.TestCase):
    def _run(self, growth, decimals=18):
        db = make([(T0, 1e6, "KEPT", None, 1.0)])
        for col in ("sim_status TEXT", "sim_rt_loss REAL", "sim_at REAL", "sim_decimals INTEGER"):
            db.execute("ALTER TABLE signals ADD COLUMN " + col)
        db.execute("UPDATE signals SET sim_decimals=?", (decimals,))
        db.execute("INSERT INTO liq_series VALUES('p0',?,?,?)", (T0 + 2 * H, 1e6 * growth, 1e6))     # güncel okuma
        return vw.simulate(db, now=T0 + 2 * H + 60)

    def test_open_position_gets_entry_price_current_price_and_estimate(self):
        up, flat = self._run(1.5), self._run(1.0)
        pos = up["positions"][0]
        self.assertEqual(pos["state"], "open")
        self.assertAlmostEqual(pos["entry_price"], 1.0)
        self.assertAlmostEqual(pos["now_price"], 1.5)
        self.assertGreater(pos["unrealized"], 0)
        self.assertLess(flat["positions"][0]["unrealized"], 0)                # vergi+komisyon+gas yüzünden başa baş değil
        self.assertGreater(up["equity_est"], up["equity"])

    def test_price_is_scaled_by_real_decimals_and_hidden_when_unknown(self):
        nine, unknown = self._run(1.5, decimals=9)["positions"][0], self._run(1.5, decimals=None)["positions"][0]
        self.assertAlmostEqual(nine["entry_price"], 1e-9)                    # saklanan rezerv 18 ondalığa göre bölünmüştü
        self.assertAlmostEqual(nine["now_price"], 1.5e-9)
        self.assertIsNone(unknown["entry_price"])                           # ondalık bilinmiyorsa yanlış fiyat göstermek yerine boş

    def test_entry_happens_after_the_signal_is_evaluated(self):
        db = make([(T0, 1e6, "KEPT", None, 1.0)])
        db.execute("DELETE FROM liq_series WHERE t=?", (T0 + 30,))              # değerlendirmeden sonra okuma yok: giriş yapılamaz (bilinmiyor)
        db.execute("DELETE FROM liq_series WHERE t=?", (T0,))
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertEqual(r["taken"], 0)

    def test_pulled_open_position_is_total_loss_estimate(self):
        db = make([(T0, 1e6, "PULLED", T0 + H, 0.01)])
        r = vw.simulate(db, now=T0 + 2 * H)
        pos = r["positions"][0]
        self.assertTrue(pos["pulled"])
        self.assertAlmostEqual(pos["unrealized"], -pos["size"] - vw.GAS_USDT)


class SellTestFilterTests(unittest.TestCase):
    def setUp(self):
        self._old = (vw.FILTER_START_T, vw.MIN_VERSION_SCHEDULE)
        vw.FILTER_START_T = T0 + 5                      # sabit filtre başlangıcı (üretimde sabit bir sayı; test için yakın)
        vw.MIN_VERSION_SCHEDULE = ((T0 + 1000, 4),)

    def tearDown(self):
        vw.FILTER_START_T, vw.MIN_VERSION_SCHEDULE = self._old

    def _db(self, statuses):
        db = make([(T0 + i * 10, 1e6, "KEPT", None, 1.0) for i in range(len(statuses))])
        db.execute("ALTER TABLE signals ADD COLUMN sim_status TEXT")
        db.execute("ALTER TABLE signals ADD COLUMN sim_rt_loss REAL")
        db.execute("ALTER TABLE signals ADD COLUMN sim_at REAL")
        for i, st in enumerate(statuses):
            db.execute("UPDATE signals SET sim_status=?, sim_at=? WHERE pair=?", (st, T0 + 5 if st else None, f"p{i}"))
        return db

    def test_filter_skips_failed_and_untested_after_first_result(self):
        db = self._db(["PASS", "NO_SELL", None])
        db.execute("UPDATE signals SET evaluated_at=?", (T0 + 100,))          # üçü de filtre başladıktan sonra
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", T0 + 105, 1e6, 1e6) for i in range(3)])
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertEqual((r["taken"], r["skipped_sim"]), (1, 2))

    def test_signals_before_first_result_are_not_filtered(self):
        db = self._db(["PASS", None])
        db.execute("UPDATE signals SET evaluated_at=? WHERE pair='p1'", (T0 - 50,))   # test başlamadan önceki sinyal
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertEqual((r["taken"], r["skipped_sim"]), (2, 0))

    def test_old_version_pass_is_skipped_after_strict_cutover_but_history_is_kept(self):
        db = self._db(["PASS", "PASS", "PASS"])
        db.execute("ALTER TABLE signals ADD COLUMN sim_version INTEGER")
        db.execute("UPDATE signals SET sim_version=NULL WHERE pair='p0'")                              # eski sürüm, kesim öncesi: kalır
        db.execute("UPDATE signals SET sim_version=NULL, evaluated_at=? WHERE pair='p1'", (T0 + 1500,))     # eski sürüm, kesim sonrası: girilmez
        db.execute("UPDATE signals SET sim_version=?, evaluated_at=? WHERE pair='p2'", (4, T0 + 1500))   # gereken sürüm: girilir
        db.execute("UPDATE signals SET evaluated_at=? WHERE pair='p0'", (T0 + 100,))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [("p0", T0 + 105, 1e6, 1e6), ("p1", T0 + 1505, 1e6, 1e6), ("p2", T0 + 1505, 1e6, 1e6)])
        r = vw.simulate(db, now=T0 + 20 * H)
        self.assertEqual((r["taken"], r["skipped_sim"]), (2, 1))

    def test_future_sim_version_bump_does_not_rewrite_history(self):
        db = self._db(["PASS"])
        db.execute("ALTER TABLE signals ADD COLUMN sim_version INTEGER")
        db.execute("UPDATE signals SET sim_version=4, evaluated_at=?", (T0 + 1500,))
        db.execute("INSERT INTO liq_series VALUES('p0',?,?,?)", (T0 + 1505, 1e6, 1e6))
        old = vw.sl.SIM_VERSION
        try:
            vw.sl.SIM_VERSION = 5                              # ileride ölçüm sürümü artsa bile kesim tarihine bağlı kural değişmez
            r = vw.simulate(db, now=T0 + 20 * H)
        finally:
            vw.sl.SIM_VERSION = old
        self.assertEqual((r["taken"], r["skipped_sim"]), (1, 0))

    def test_filter_start_is_a_constant_not_the_first_test_time(self):
        db = self._db(["PASS", None])
        db.execute("UPDATE signals SET sim_at=? WHERE pair='p0'", (T0 + 9999,))               # sim_at sonradan değişse de filtre kaymaz
        db.execute("UPDATE signals SET evaluated_at=?", (T0 + 100,))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", T0 + 105, 1e6, 1e6) for i in range(2)])
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertEqual((r["taken"], r["skipped_sim"]), (1, 1))

    def test_no_filter_without_any_result(self):
        vw.FILTER_START_T = T0 + 10 ** 7                # filtre henüz başlamadı
        db = self._db([None, None])
        r = vw.simulate(db, now=T0 + 10 * H)
        self.assertEqual((r["taken"], r["skipped_sim"], r["sim_filter"]), (2, 0, False))
