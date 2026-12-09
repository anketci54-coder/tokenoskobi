import tempfile
import unittest
from pathlib import Path

from services.market import tokenoskobi_product_slice_02_server as s02
from services.market.pair_watcher import Store


class PruneTests(unittest.TestCase):
    def test_signal_pairs_keep_their_series_and_bnb_kept_longer(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "p.sqlite")
        self.addCleanup(store.db.close)
        db = store.db
        db.execute("CREATE TABLE signals(pair TEXT, rule TEXT)")
        db.execute("INSERT INTO signals VALUES('keep','MOM30')")
        now = 100 * 86400.0
        db.executemany("INSERT INTO liq_series(pair, t, liq, tok) VALUES(?,?,?,?)", [("keep", 1.0, 1, 1), ("drop", 1.0, 1, 1)])
        db.execute("INSERT INTO bnb_price(t, usdt) VALUES(?,?)", (now - 60 * 86400, 600.0))
        store.prune(now)
        self.assertEqual([r[0] for r in db.execute("SELECT pair FROM liq_series")], ["keep"])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM bnb_price").fetchone()[0], 1)


class SafeErrorTests(unittest.TestCase):
    def test_urls_with_keys_are_masked(self):
        text = s02._safe(RuntimeError("fail https://bnb-mainnet.g.alchemy.com/v2/SECRETKEY123 timeout"))
        self.assertNotIn("SECRETKEY123", text)
        self.assertIn("[url]", text)


if __name__ == "__main__":
    unittest.main()
