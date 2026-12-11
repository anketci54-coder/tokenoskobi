import sqlite3
import unittest

from services.market import sell_sim as ss
from services.market.pair_watcher import USDT

TOKEN = "0x" + "ab" * 20


def word(n):
    return "0x" + format(n, "x").rjust(64, "0")


def ok(n=None):
    return {"status": "0x1", "returnData": word(n) if n is not None else "0x"}


BAD = {"status": "0x0", "returnData": "0x"}


class FakeRpc:
    """eth_blockNumber + sıralı eth_simulateV1: önce tek blokluk alım ölçümü, sonra iki blokluk (al+onayla / sat) ölçüm."""
    def __init__(self, first, second):
        self.queue = [[{"calls": first}], [{"calls": second[0]}, {"calls": second[1]}]]
        self.blocks, self.shapes = [], []

    def __call__(self, method, params):
        if method == "eth_blockNumber":
            return "0x10"
        assert method == "eth_simulateV1"
        self.blocks.append(params[1])
        self.first_calls = getattr(self, "first_calls", None) or params[0]["blockStateCalls"][0]["calls"]
        self.shapes.append(len(params[0]["blockStateCalls"]))
        return self.queue.pop(0)


def rpc_for(buy_got=1000, expected=1000, back=ss.AMT_WEI * 0.99, sell_ok=True, buy_ok=True, approve_ok=True, pre_wbnb=5, decimals=18, small=100, approve_ret=1, balance_ok=True):
    first = [ok(expected), ok(small), ok(0), ok() if buy_ok else BAD, ok(buy_got), ok(decimals)]
    second = [[ok(pre_wbnb), ok() if buy_ok else BAD, ok(approve_ret) if approve_ok else BAD],
              [ok() if sell_ok else BAD, ok(pre_wbnb + int(back)) if balance_ok else BAD]]
    return FakeRpc(first, second)


class CheckTokenTests(unittest.TestCase):
    def test_pass_with_measured_tax_and_loss(self):
        r = ss.check_token(rpc_for(buy_got=970, expected=1000), TOKEN, ss.WBNB, USDT)
        self.assertEqual(r["status"], "PASS")
        self.assertAlmostEqual(r["buy_tax"], 0.03)
        self.assertAlmostEqual(r["rt_loss"], 0.01, places=3)

    def test_sell_revert_is_no_sell(self):
        self.assertEqual(ss.check_token(rpc_for(sell_ok=False), TOKEN, ss.WBNB, USDT)["status"], "NO_SELL")

    def test_buy_revert_is_no_buy(self):
        self.assertEqual(ss.check_token(rpc_for(buy_ok=False), TOKEN, ss.WBNB, USDT)["status"], "NO_BUY")

    def test_almost_nothing_back_is_high_loss(self):
        self.assertEqual(ss.check_token(rpc_for(back=ss.AMT_WEI * 0.01), TOKEN, ss.WBNB, USDT)["status"], "HIGH_LOSS")

    def test_initial_wbnb_balance_of_fake_address_is_not_counted(self):
        r = ss.check_token(rpc_for(back=ss.AMT_WEI * 0.99, pre_wbnb=ss.AMT_WEI * 5), TOKEN, ss.WBNB, USDT)
        self.assertLess(r["rt_loss"], 0.05)

    def test_failed_approve_is_no_sell(self):
        self.assertEqual(ss.check_token(rpc_for(approve_ok=False), TOKEN, ss.WBNB, USDT)["status"], "NO_SELL")

    def test_everything_runs_on_one_pinned_block_and_sell_is_in_a_separate_block(self):
        rpc = rpc_for()
        ss.check_token(rpc, TOKEN, ss.WBNB, USDT)
        self.assertEqual(rpc.blocks, ["0x10", "0x10"])          # iki simülasyon da aynı sabit blokta
        self.assertEqual(rpc.shapes, [1, 2])                    # alım ile satım ayrı bloklarda

    def test_price_impact_probe_is_read_before_the_buy_changes_the_pool(self):
        rpc = rpc_for()
        ss.check_token(rpc, TOKEN, ss.WBNB, USDT)
        selectors = [c["data"][:10] for c in rpc.first_calls]
        probe = [i for i, sel in enumerate(selectors) if sel == "0xd06ca61f"]
        buy = selectors.index("0xb6f9de95")
        self.assertEqual(len(probe), 2)                         # tam miktar ve küçük miktar
        self.assertTrue(all(i < buy for i in probe))            # ikisi de alımdan ÖNCE

    def test_failed_probe_is_thin_not_no_buy(self):
        rpc = rpc_for()
        rpc.queue[0][0]["calls"][1] = BAD
        self.assertEqual(ss.check_token(rpc, TOKEN, ss.WBNB, USDT)["status"], "THIN_POOL")

    def test_thin_pool_never_passes(self):
        r = ss.check_token(rpc_for(small=200), TOKEN, ss.WBNB, USDT)                # 0,02 BNB'lik alım fiyatı %50 oynatıyor
        self.assertEqual(r["status"], "THIN_POOL")
        self.assertAlmostEqual(r["impact"], 0.5)

    def test_thin_pool_detection_matches_real_constant_product_math(self):
        def amm_out(q_bnb, amount_bnb):                     # sabit çarpım: 1e24 token, %0,25 komisyon
            return int(1e24 * amount_bnb * 0.9975 / (q_bnb + amount_bnb * 0.9975))
        amt = ss.AMT_WEI / 1e18
        for q_bnb, expected_status in ((0.01, "THIN_POOL"), (0.05, "THIN_POOL"), (0.12, "THIN_POOL"), (0.5, "PASS"), (20.0, "PASS"), (500.0, "PASS")):
            r = ss.check_token(rpc_for(expected=amm_out(q_bnb, amt), small=amm_out(q_bnb, amt / ss.PROBE_DIV), buy_got=amm_out(q_bnb, amt)),
                               TOKEN, ss.WBNB, USDT)
            self.assertEqual(r["status"], expected_status, q_bnb)

    def test_dust_rounding_of_the_probe_cannot_hide_a_thin_pool(self):
        r = ss.check_token(rpc_for(expected=10**21, small=3), TOKEN, ss.WBNB, USDT)    # yuvarlama yüzünden aşırı büyük oran
        self.assertNotEqual(r["status"], "PASS")

    def test_approve_returning_false_is_no_sell(self):
        self.assertEqual(ss.check_token(rpc_for(approve_ret=0), TOKEN, ss.WBNB, USDT)["status"], "NO_SELL")

    def test_failed_final_balance_read_is_an_error_not_a_result(self):
        with self.assertRaises(ValueError):
            ss.check_token(rpc_for(balance_ok=False), TOKEN, ss.WBNB, USDT)

    def test_decimals_are_reported(self):
        self.assertEqual(ss.check_token(rpc_for(decimals=9), TOKEN, ss.WBNB, USDT)["decimals"], 9)

    def test_unsupported_quote_raises(self):
        with self.assertRaises(ValueError):
            ss.check_token(rpc_for(), TOKEN, "0x" + "cd" * 20, USDT)


def signals_db(sim_status=None):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE signals(pair TEXT, rule TEXT, token TEXT, analyzed_at REAL, evaluated_at REAL, entry_t REAL, entry_liq REAL,"
               " entry_tok REAL, mom REAL, fired INTEGER, quote TEXT, PRIMARY KEY(pair, rule))")
    db.execute("INSERT INTO signals VALUES('p0','MOM30',?,0,1,1000,1,1,0.2,1,?)", (TOKEN, ss.WBNB))
    return db


class RunPendingTests(unittest.TestCase):
    def test_writes_result_and_migrates_columns(self):
        db = signals_db()
        self.assertEqual(ss.run_pending(db, rpc_for(), USDT, now=1100.0), 1)
        row = db.execute("SELECT sim_status, sim_at FROM signals").fetchone()
        self.assertEqual(row, ("PASS", 1100.0))
        self.assertEqual(ss.run_pending(db, rpc_for(), USDT, now=1200.0), 0)             # bir kez test edilir

    def test_rpc_errors_retry_then_give_up(self):
        db = signals_db()
        def boom(method, params):
            raise RuntimeError("rpc down")
        for i in range(ss.MAX_TRIES):
            ss.run_pending(db, boom, USDT, now=1100.0 + i)
        self.assertEqual(db.execute("SELECT sim_status FROM signals").fetchone()[0], "ERROR")

    def test_old_signals_outside_window_are_not_tested(self):
        db = signals_db()
        self.assertEqual(ss.run_pending(db, rpc_for(), USDT, now=1000.0 + ss.WINDOW_SEC + 5), 0)

    def test_retro_marks_old_signals_separately_from_live_results(self):
        db = signals_db()
        self.assertEqual(ss.run_retro(db, rpc_for(), USDT, now=1000.0 + ss.WINDOW_SEC + 10), 1)
        self.assertEqual(db.execute("SELECT retro_status, sim_status FROM signals").fetchone(), ("PASS", None))
        self.assertEqual(ss.run_retro(db, rpc_for(), USDT, now=1000.0 + ss.WINDOW_SEC + 10), 0)                           # bir kez

    def test_retro_skips_live_window_and_redoes_old_versions(self):
        db = signals_db()
        self.assertEqual(ss.run_retro(db, rpc_for(), USDT, now=1100.0), 0)                  # canlı pencerede: retro yapılmaz
        self.assertEqual(ss.run_retro(db, rpc_for(), USDT, now=1000.0 + ss.WINDOW_SEC + 10), 1)
        db.execute("UPDATE signals SET retro_version=1")                                    # eski sürümle ölçülmüş
        self.assertEqual(ss.run_retro(db, rpc_for(small=200), USDT, now=1000.0 + ss.WINDOW_SEC + 10), 1)
        self.assertEqual(db.execute("SELECT retro_status, retro_version FROM signals").fetchone(), ("THIN_POOL", ss.SIM_VERSION))

    def test_non_signal_tokens_are_tested_too_as_control_group_and_signals_go_first(self):
        db = signals_db()
        db.execute("INSERT INTO signals VALUES('p1','MOM30',?,0,1,1001,1,1,0.05,0,?)", (TOKEN, ss.WBNB))    # sinyal vermemiş, daha geç
        db.execute("INSERT INTO signals VALUES('p2','MOM30',?,0,1,900,1,1,0.05,0,?)", (TOKEN, ss.WBNB))     # sinyal vermemiş, daha erken
        old, ss.MAX_PER_CYCLE = ss.MAX_PER_CYCLE, 1
        try:
            self.assertEqual(ss.run_pending(db, rpc_for(), USDT, now=1100.0), 1)
            self.assertEqual(db.execute("SELECT pair FROM signals WHERE sim_status IS NOT NULL").fetchall(), [("p0",)])   # önce sinyal verenler
            ss.run_pending(db, rpc_for(), USDT, now=1100.0)
            ss.run_pending(db, rpc_for(), USDT, now=1100.0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM signals WHERE sim_status='PASS'").fetchone()[0], 3)
        finally:
            ss.MAX_PER_CYCLE = old

    def test_error_status_records_version_so_it_is_not_counted_as_old(self):
        db = signals_db()
        def boom(method, params):
            raise OSError("rpc down")
        for _ in range(ss.MAX_TRIES):
            ss.run_pending(db, boom, USDT, 5000.0)
        self.assertEqual(db.execute("SELECT sim_status, sim_version FROM signals").fetchone(), ("ERROR", ss.SIM_VERSION))

    def test_live_result_records_version(self):
        db = signals_db()
        ss.run_pending(db, rpc_for(), USDT, now=1100.0)
        self.assertEqual(db.execute("SELECT sim_version FROM signals").fetchone()[0], ss.SIM_VERSION)

    def test_missing_table_never_raises(self):
        self.assertEqual(ss.run_pending(sqlite3.connect(":memory:"), rpc_for(), USDT, now=1.0), 0)


if __name__ == "__main__":
    unittest.main()
