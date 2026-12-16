import unittest

from scripts.engineering import sellability_audit as sa

PAIR = "0x" + "aa" * 20
TOKEN = "0x" + "bb" * 20


def topic(a):
    return "0x" + "0" * 24 + a[2:]


def log(frm, to):
    return {"topics": [sa.TRANSFER, topic(frm), topic(to)]}


def user(n):
    return "0x" + f"{n:040x}"


class ClassifyTest(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(sa.classify(0, 0), "NO_ACTIVITY")
        self.assertEqual(sa.classify(3, 0), "UNSELLABLE")
        self.assertEqual(sa.classify(3, 2), "FEW_SELLERS")
        self.assertEqual(sa.classify(3, 3), "SELLABLE")
        self.assertEqual(sa.classify(0, 5), "SELLABLE")

    def test_count_parties_ignores_router_pair_zero_dead(self):
        logs = [log(user(1), PAIR), log(user(1), PAIR), log(sa.ROUTER, PAIR), log(sa.ZERO, PAIR),
                log(PAIR, user(2)), log(PAIR, user(2)), log(PAIR, sa.ROUTER), log(PAIR, sa.DEAD), {"topics": []}]
        self.assertEqual(sa.count_parties(logs, PAIR, TOKEN), (1, 1))


class AdjustTest(unittest.TestCase):
    def test_adjust(self):
        recs = [{"ret": 2.0, "cls": "SELLABLE"}, {"ret": 3.0, "cls": "UNSELLABLE"},
                {"ret": 1.0, "cls": "FEW_SELLERS"}, {"ret": 0.5, "cls": "UNMEASURED"}, {"ret": 0.2, "cls": "NO_ACTIVITY"}]
        self.assertEqual(sa.adjust(recs, False), [2.0, sa.LOSS, 1.0, 0.5, 0.2])
        self.assertEqual(sa.adjust(recs, True), [2.0, sa.LOSS, sa.LOSS, 0.5, 0.2])


class StoreTest(unittest.TestCase):
    def test_merge_store(self):
        now = 1_000_000.0
        recs = [{"pair": "a", "entry_t": now - 3600 * 10, "ret": 1.0}, {"pair": "b", "entry_t": now - 3600 * 10, "ret": 1.0},
                {"pair": "c", "entry_t": now - 3600 * 50, "ret": 1.0}, {"pair": "d", "entry_t": now - 3600 * 10, "ret": 1.0}]
        store = {f"a:{int(now - 36000)}": {"cls": "SELLABLE", "buyers": 3, "sellers": 4, "logs": 9},
                 f"d:{int(now - 36000)}": {"cls": "UNMEASURED", "error": "NO_LOGS"}}
        todo = sa.merge_store(recs, store, now)
        self.assertEqual([r["pair"] for r in todo], ["b", "d"])        # a kayıttan, c süresi dolmuş
        self.assertEqual(recs[0]["cls"], "SELLABLE")
        self.assertEqual((recs[2]["cls"], recs[2]["error"]), ("UNMEASURED", "EXPIRED"))


class ChainTest(unittest.TestCase):
    def make(self):
        calls = []

        def rpc(method, params):
            calls.append((method, params))
            if method == "eth_blockNumber":
                return hex(1_000_000)
            if method == "eth_getBlockByNumber":
                return {"timestamp": hex(1_700_000_000 + (int(params[0], 16) - 1_000_000) * 3)}
            if method == "eth_getLogs":
                f = params[0]
                assert int(f["toBlock"], 16) - int(f["fromBlock"], 16) <= 9_999
                return [log(user(1), PAIR)]
            raise AssertionError(method)
        return sa.Chain(rpc, sleep=lambda s: None), calls

    def test_block_at_and_chunking(self):
        ch, calls = self.make()
        self.assertAlmostEqual(ch.block_at(1_700_000_000 - 3 * 25_000), 975_000, delta=2)
        out = ch.logs(TOKEN, 1_700_000_000 - 3 * 25_000, 1_700_000_000)
        self.assertEqual(len(out), 3)                      # ~25.000 blok -> 3 parça
        self.assertEqual(sum(1 for m, _ in calls if m == "eth_getLogs"), 3)

    def test_split_on_max_results(self):
        seen = []

        def rpc(m, p):
            if m == "eth_blockNumber":
                return hex(1_000_000)
            if m == "eth_getBlockByNumber":
                return {"timestamp": hex(1_700_000_000 + (int(p[0], 16) - 1_000_000) * 3)}
            f = p[0]
            span = int(f["toBlock"], 16) - int(f["fromBlock"], 16)
            if span > 2000:
                raise RuntimeError("query exceeds max results 20000, retry with the range")
            seen.append(span)
            return [log(user(1), PAIR)]
        ch = sa.Chain(rpc, sleep=lambda s: None)
        out = ch.logs(TOKEN, 1_700_000_000 - 3 * 7000, 1_700_000_000)
        self.assertGreater(len(out), 1)
        self.assertEqual(len(seen), len(out))
        self.assertLessEqual(max(seen), 2000)

    def test_empty_logs_is_unmeasured(self):
        class C:
            def logs(self, *a):
                return []
        r = [{"token": TOKEN, "pair": PAIR, "entry_t": 1.0, "ret": 1.0}]
        sa.measure(r, C())
        self.assertEqual((r[0]["cls"], r[0]["error"]), ("UNMEASURED", "NO_LOGS"))

    def test_null_block_is_retried_not_crashed(self):
        seen = {"n": 0}

        def rpc(method, params):
            if method == "eth_blockNumber":
                return hex(1_000_000)
            if method == "eth_getBlockByNumber":
                seen["n"] += 1
                if seen["n"] <= 2:
                    return None                                  # düğüm bloğu henüz bilmiyor
                return {"timestamp": hex(1_700_000_000 + (int(params[0], 16) - 1_000_000) * 3)}
            raise AssertionError(method)
        ch = sa.Chain(rpc, sleep=lambda s: None)
        self.assertGreater(ch.head, 900_000)

    def test_retry_then_fail(self):
        n = {"c": 0}

        def rpc(m, p):
            n["c"] += 1
            raise RuntimeError("limit")
        with self.assertRaises(RuntimeError):
            sa.Chain(rpc, sleep=lambda s: None)
        self.assertEqual(n["c"], 3)


if __name__ == "__main__":
    unittest.main()
