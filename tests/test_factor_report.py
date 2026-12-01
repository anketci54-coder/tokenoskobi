import json
import sqlite3
import unittest

from services.market import factor_report as fr
from services.market.pair_watcher import USDT, WBNB

H = 3600.0


def make(rows):
    """rows: (pulled, warnings list, owner status, quote)"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, warnings TEXT)")
    db.execute("CREATE TABLE pairs(target TEXT, quote TEXT, controls TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    for i, (pulled, warnings, owner, quote) in enumerate(rows):
        db.execute("INSERT INTO analyses VALUES(?,?,?,?)", (f"t{i}", 0.0, "OK", json.dumps(warnings)))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?,?)",
                   (f"t{i}", quote, json.dumps({"owner": {"status": owner}}),
                    "PULLED" if pulled else "KEPT", 1 * H if pulled else None, 24 * H))
    return db


class FactorTests(unittest.TestCase):
    def test_distinct_difference_is_marked_and_ordered(self):
        rows = ([(True, ["LP_NOT_BURNED"], "OWNER_ACTIVE_EOA", WBNB)] * 20
                + [(False, [], "OWNER_RENOUNCED", WBNB)] * 20)
        t = fr.table(make(rows), now=30 * H)
        by = {r["key"]: r for r in t["rows"]}
        self.assertTrue(by["W:LP_NOT_BURNED"]["distinct"])
        self.assertEqual(by["W:LP_NOT_BURNED"]["with"]["rate"], 1.0)
        self.assertEqual(by["owner=OWNER_RENOUNCED"]["with"]["rate"], 0.0)
        self.assertIn("* LP yakılmamış", fr.report(make(rows), now=30 * H))

    def test_overlapping_intervals_are_not_marked(self):
        rows = [(i % 2 == 0, ["LP_NOT_BURNED"] if i < 16 else [], "X", WBNB) for i in range(32)]
        self.assertFalse({r["key"]: r for r in fr.table(make(rows), now=30 * H)["rows"]}["W:LP_NOT_BURNED"]["distinct"])

    def test_small_groups_are_hidden(self):
        rows = [(True, ["LP_NOT_BURNED"], "X", WBNB)] * 3 + [(False, [], "X", WBNB)] * 30
        t = fr.table(make(rows), now=30 * H)
        self.assertNotIn("W:LP_NOT_BURNED", {r["key"] for r in t["rows"]})

    def test_quote_and_warning_count_features(self):
        db = make([(False, ["A", "B", "C"], "X", USDT)])
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT a.warnings, p.quote, p.controls FROM analyses a JOIN pairs p ON p.target=a.token").fetchone()
        self.assertEqual(fr.features(row), {"W:A", "W:B", "W:C", "owner=X", "n_warnings>=3", "quote=USDT"})

    def test_unmeasurable_window_is_excluded_regardless_of_outcome(self):
        db = make([(True, [], "X", WBNB)] * 20 + [(False, [], "X", WBNB)] * 20)
        db.execute("UPDATE pairs SET watch_until = ?", (0.5 * H,))
        self.assertEqual(fr.table(db, now=30 * H)["n"], 0)

    def test_missing_table_and_empty_do_not_crash(self):
        self.assertIn("bulunamadı", fr.report(sqlite3.connect(":memory:")))
        self.assertIn("ölçülebilen analiz yok", fr.report(make([]), now=30 * H))
