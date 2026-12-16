import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.engineering import sellability_audit as sa
from services.executor import prebuy

PAIR = "0x" + "aa" * 20
TOKEN = "0x" + "bb" * 20


def topic(a):
    return "0x" + "0" * 24 + a[2:]


def log(frm, to):
    return {"topics": [sa.TRANSFER, topic(frm), topic(to)]}


def user(n):
    return "0x" + f"{n:040x}"


def rpc_with(logs, sim=None, code="0x", bal=10 ** 21):
    def ok_sim(params):
        return [{"calls": [{"status": "0x1", "gasUsed": "0x10000"}, {"status": "0x1", "gasUsed": "0x1b9ec"}]}]

    def rpc(method, params):
        if method == "eth_getCode":
            return code
        if method == "eth_call":
            return hex(bal)
        if method == "eth_simulateV1":
            return (sim or ok_sim)(params)
        if method == "eth_blockNumber":
            return hex(1_000_000)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(1_700_000_000 + (int(params[0], 16) - 1_000_000) * 3)}
        if method == "eth_getLogs":
            return logs
        raise AssertionError(method)
    return rpc


def many(n_sellers=5, n_buyers=9):
    return [log(user(i), PAIR) for i in range(1, n_sellers + 1)] + [log(PAIR, user(100 + i)) for i in range(n_buyers)]


class HolderSimTest(unittest.TestCase):
    def run_check(self, **kw):
        logs = kw.pop("logs", many())
        return prebuy.make_prebuy(rpc_with(logs, **kw))(TOKEN, PAIR, 1_700_000_000.0)

    def test_real_holders_can_sell_passes(self):
        ok, why = self.run_check()
        self.assertTrue(ok, why)
        self.assertIn("gerçek alıcı satabildi", why)

    def test_holder_sell_reverts_blocks(self):
        bad = lambda p: [{"calls": [{"status": "0x1"}, {"status": "0x0", "error": {"message": "TRANSFER_FROM_FAILED"}}]}]
        ok, why = self.run_check(sim=bad)
        self.assertFalse(ok)
        self.assertIn("satamadı", why)

    def test_sell_gas_too_high_blocks(self):
        hi = lambda p: [{"calls": [{"status": "0x1"}, {"status": "0x1", "gasUsed": hex(600_000)}]}]
        ok, why = self.run_check(sim=hi)
        self.assertFalse(ok)
        self.assertIn("gaz", why)

    def test_contract_buyers_do_not_count_as_holders(self):
        ok, why = self.run_check(code="0x6080")
        self.assertFalse(ok)
        self.assertIn("yeterli gerçek alıcı yok", why)

    def test_zero_balance_buyers_do_not_count(self):
        ok, _ = self.run_check(bal=0)
        self.assertFalse(ok)

    def test_simulation_error_fails_closed(self):
        def boom(p):
            raise RuntimeError("sim yok")
        ok, why = self.run_check(sim=boom)
        self.assertFalse(ok)
        self.assertIn("yapılamadı", why)

    def test_only_three_holders_tested(self):
        n = {"c": 0}

        def count(p):
            n["c"] += 1
            return [{"calls": [{"status": "0x1"}, {"status": "0x1", "gasUsed": "0x1"}]}]
        self.run_check(sim=count)
        self.assertEqual(n["c"], 3)


class PrebuyTest(unittest.TestCase):
    def check(self, logs):
        return prebuy.make_prebuy(rpc_with(logs))(TOKEN, PAIR, 1_700_000_000.0)

    def test_enough_sellers_and_a_buyer_pass(self):
        self.assertTrue(self.check(many())[0])

    def test_four_sellers_fail(self):
        logs = [log(user(i), PAIR) for i in range(1, 5)] + [log(PAIR, user(99))]
        ok, why = self.check(logs)
        self.assertFalse(ok)
        self.assertIn("satıcı 4", why)

    def test_buyers_without_sellers_fail_like_cfa(self):
        ok, _ = self.check([log(PAIR, user(i)) for i in range(1, 8)])
        self.assertFalse(ok)

    def test_scan_goes_backwards_and_stops_when_enough(self):
        calls = []
        enough = many()

        def rpc(method, params):
            if method == "eth_getLogs":
                calls.append(int(params[0]["toBlock"], 16))
                return enough
            return rpc_with([])(method, params)
        ok, _ = prebuy.make_prebuy(rpc)(TOKEN, PAIR, 1_700_000_000.0)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)                                                  # eşik ilk (en yeni) parçada sağlandı, durdu

    def test_error_after_enough_still_passes_but_error_before_fails(self):
        enough = [log(user(i), PAIR) for i in range(1, 6)] + [log(PAIR, user(99))]
        n = {"c": 0}

        def rpc(method, params):
            if method == "eth_getLogs":
                n["c"] += 1
                if n["c"] == 1:
                    return [log(user(i), PAIR) for i in range(1, 4)]                     # ilk parça: 3 satıcı
                raise RuntimeError("cevap kesildi")
            return rpc_with([])(method, params)
        with unittest.mock.patch("scripts.engineering.sellability_audit.time.sleep"):
            ok, why = prebuy.make_prebuy(rpc)(TOKEN, PAIR, 1_700_000_000.0)
        self.assertFalse(ok)
        self.assertIn("alınamadı", why)

    def test_no_logs_fail(self):
        self.assertFalse(self.check([])[0])


if __name__ == "__main__":
    unittest.main()
