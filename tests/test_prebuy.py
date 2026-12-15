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


def rpc_with(logs):
    def rpc(method, params):
        if method == "eth_blockNumber":
            return hex(1_000_000)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(1_700_000_000 + (int(params[0], 16) - 1_000_000) * 3)}
        if method == "eth_getLogs":
            return logs
        raise AssertionError(method)
    return rpc


class PrebuyTest(unittest.TestCase):
    def check(self, logs):
        return prebuy.make_prebuy(rpc_with(logs))(TOKEN, PAIR, 1_700_000_000.0)

    def test_enough_sellers_and_a_buyer_pass(self):
        logs = [log(user(i), PAIR) for i in range(1, 6)] + [log(PAIR, user(99))]
        self.assertTrue(self.check(logs)[0])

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
        enough = [log(user(i), PAIR) for i in range(1, 6)] + [log(PAIR, user(99))]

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
