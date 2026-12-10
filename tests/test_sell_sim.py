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
    """Sıralı eth_simulateV1 cevapları verir: önce alım ölçümü, sonra al-sat ölçümü."""
    def __init__(self, first, second):
        self.queue = [first, second]
        self.calls = 0

    def __call__(self, method, params):
        assert method == "eth_simulateV1"
        self.calls += 1
        return [{"calls": self.queue.pop(0)}]


def rpc_for(buy_got=1000, expected=1000, back=ss.AMT_WEI * 0.99, sell_ok=True, buy_ok=True, pre_wbnb=5):
    first = [ok(expected), ok(0), ok() if buy_ok else BAD, ok(buy_got)]
    second = [ok(pre_wbnb), ok(), ok(), ok() if sell_ok else BAD, ok(pre_wbnb + int(back))]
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

    def test_missing_table_never_raises(self):
        self.assertEqual(ss.run_pending(sqlite3.connect(":memory:"), rpc_for(), USDT, now=1.0), 0)


if __name__ == "__main__":
    unittest.main()
