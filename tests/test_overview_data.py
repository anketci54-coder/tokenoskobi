import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from services.market import candidate_analyzer as ca
from services.market import outcome_tracker as ot
from services.market import overview_data as ov
from services.market import pair_watcher as pw
from tests.test_pair_watcher import TOK, WBNB

NOW = 1_000_000.0


class OverviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = pw.Store(self.dir / "pairs.sqlite")
        ca.ensure_table(self.store)
        ot.ensure_tables(self.store)
        self.addCleanup(self.store.close)

    def keep(self, pair="0x" + "9" * 40, token=TOK, kept_at=NOW - 3 * 3600):
        target, quote, _ = pw.classify_new_pair(WBNB, token)
        self.store.add({"now": kept_at, "items": [{
            "pair": pair, "target": target, "quote": quote, "token0": WBNB, "token1": token,
            "block": 1, "status": "NEW", "reason": None, "detail": None, "due_at": 0.0}]}, 1)
        self.store.decide(pair, "KEPT", "LIQUIDITY_OK", "10.0 WBNB", kept_at, None, 10.0)

    def analysis(self, decision="REVIEW", at=NOW - 600, warnings=("LP_NOT_BURNED",), token=TOK):
        self.store.db.execute(
            "INSERT INTO analyses(token, analyzed_at, status, decision, risk, warnings, attempts) VALUES(?,?,?,?,?,?,1)",
            (token, at, "OK", decision, 40, json.dumps(list(warnings))))
        self.store.db.commit()

    def test_snapshot_without_explicit_time_is_cached_and_served_stale_while_refreshing(self):
        import time as _t
        calls = []
        orig, old_keep = ov._snapshot, ov.KEEP_WARM_SEC
        ov._snapshot = lambda *a, **k: (calls.append(1), {"available": False, "generated_at": 1.0})[1]
        ov.KEEP_WARM_SEC = 3600.0                                # test: arka plan döngüsü tetiklenmesin
        try:
            ov._CACHE.clear(); ov._USED.clear()
            ov.snapshot(self.dir / "onbellek")
            ov.snapshot(self.dir / "onbellek")
            self.assertEqual(len(calls), 1)                      # ikinci istek önbellekten
            ov.snapshot(self.dir / "onbellek", now=NOW)           # zaman verilirse (testler) önbellek kullanılmaz
            self.assertEqual(len(calls), 2)
            key = (str(self.dir / "onbellek"), "None", "None")
            ov._CACHE[key] = (_t.time() - ov.CACHE_TTL_SEC - 1, {"available": False, "generated_at": 2.0})   # biraz eski
            out = ov.snapshot(self.dir / "onbellek")
            self.assertEqual(out["generated_at"], 2.0)           # eski veri hemen döndü, beklenmedi
            for _ in range(50):
                if len(calls) >= 3:
                    break
                _t.sleep(0.02)
            self.assertEqual(len(calls), 3)                      # yenileme arka planda yapıldı
        finally:
            ov._snapshot, ov.KEEP_WARM_SEC = orig, old_keep
            ov._CACHE.clear(); ov._USED.clear()

    def test_missing_state_dir_is_unavailable_not_an_error(self):
        out = ov.snapshot(self.dir / "yok", now=NOW)
        self.assertEqual(out["available"], False)

    def test_counts_activity_and_recent(self):
        self.keep()
        self.analysis("REVIEW", at=NOW - 600)
        out = ov.snapshot(self.dir, None, now=NOW)
        self.assertTrue(out["available"])
        self.assertEqual(out["decisions"], {"ALLOW": 0, "REVIEW": 1, "WAIT": 0, "BLOCK": 0})
        states = {a["key"]: a["state"] for a in out["activity"]}
        self.assertEqual(states["analyzer"], "taze")
        self.assertEqual(states["watcher"], "eski")      # çift 3 saat önce görüldü
        self.assertEqual(states["series"], "yok")        # hiç kayıt yok
        self.assertEqual(states["news"], "yok")          # haber veritabanı verilmedi
        self.assertEqual(out["recent"][0]["warnings"], ["LP_NOT_BURNED"])

    def test_recent_shows_token_symbol_and_name_from_packet_and_sanitizes_them(self):
        self.keep()
        pid = "a" * 64
        packets = self.dir / "packets"
        packets.mkdir()
        evil = "AB\x00C\n" + "x" * 80
        (packets / f"{pid}.json").write_text(json.dumps(
            {"analysis": {"contract": {"metadata": {"symbol": evil, "name": "Test Token"}}}}), encoding="utf-8")
        self.analysis("REVIEW", at=NOW - 600)
        self.store.db.execute("UPDATE analyses SET packet_id=?", (pid,))
        self.store.db.commit()
        rec = ov.snapshot(self.dir, None, now=NOW, packets_dir=packets)["recent"][0]
        self.assertTrue(rec["symbol"].startswith("ABCx"))
        self.assertLessEqual(len(rec["symbol"]), 24)
        self.assertTrue(rec["symbol"].isprintable())
        self.assertEqual(rec["name"], "Test Token")

    def test_missing_or_bad_packet_gives_no_label_and_never_raises(self):
        self.keep()
        packets = self.dir / "packets"
        packets.mkdir()
        self.analysis("REVIEW", at=NOW - 600)
        for pid in (None, "../../etc/passwd", "b" * 64):          # yok, geçersiz, dosya yok
            self.store.db.execute("UPDATE analyses SET packet_id=?", (pid,))
            self.store.db.commit()
            rec = ov.snapshot(self.dir, None, now=NOW, packets_dir=packets)["recent"][0]
            self.assertEqual((rec["symbol"], rec["name"]), (None, None))
        (packets / ("c" * 64 + ".json")).write_text("{bozuk", encoding="utf-8")
        self.store.db.execute("UPDATE analyses SET packet_id=?", ("c" * 64,))
        self.store.db.commit()
        self.assertIsNone(ov.snapshot(self.dir, None, now=NOW, packets_dir=packets)["recent"][0]["symbol"])
        self.assertIsNone(ov.snapshot(self.dir, None, now=NOW)["recent"][0]["symbol"])           # packets_dir verilmedi

    def test_paper_and_factors_blocks_exist_and_are_empty_without_data(self):
        self.keep()
        self.analysis("REVIEW", at=NOW - 600)
        out = ov.snapshot(self.dir, None, now=NOW)
        self.assertEqual(out["paper"], [])
        self.assertEqual([x["trades"] for x in out["portfolio"]], [0, 0, 0, 0])
        self.assertIsNone(out["signals"])
        self.assertIsNone(out["wallet"])
        self.assertEqual(out["factors"]["n"], 0)

    def test_survival_and_small_samples_are_flagged(self):
        self.keep()
        out = ov.snapshot(self.dir, None, now=NOW)
        horizon60 = next(r for r in out["survival"] if r["horizon"] == 60)
        self.assertEqual((horizon60["n"], horizon60["events"], horizon60["enough"]), (1, 0, False))

    def test_empty_outcomes_have_no_measurements(self):
        out = ov.snapshot(self.dir, None, now=NOW)
        self.assertTrue(all(r["pulled"]["n"] == 0 for r in out["outcomes"]))

    def test_bad_warnings_json_does_not_break_the_page(self):
        self.store.db.execute(
            "INSERT INTO analyses(token, analyzed_at, status, decision, risk, warnings, attempts) VALUES(?,?,?,?,?,?,1)",
            (TOK, NOW - 5, "OK", "BLOCK", 100, "{bozuk", ))
        self.store.db.commit()
        self.assertEqual(ov.snapshot(self.dir, None, now=NOW)["recent"][0]["warnings"], [])

    def test_read_only_never_writes(self):
        before = (self.dir / "pairs.sqlite").stat().st_mtime_ns
        ov.snapshot(self.dir, None, now=NOW)
        db = sqlite3.connect(self.dir / "pairs.sqlite")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM analyses").fetchone()[0], 0)
        db.close()
        self.assertEqual((self.dir / "pairs.sqlite").stat().st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()
