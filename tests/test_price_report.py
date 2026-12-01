import sqlite3
import unittest

from services.market import price_report as pr

H = 3600.0


def make(pairs):
    """pairs: list of (decision, status, decided_at, series[(t, liq, tok)])"""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, decision TEXT)")
    db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, status TEXT, decided_at REAL, watch_until REAL)")
    db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL, tok REAL)")
    for i, (decision, status, decided_at, pts) in enumerate(pairs):
        db.execute("INSERT INTO analyses VALUES(?,?,?,?)", (f"t{i}", 0.0, "OK", decision))
        db.execute("INSERT INTO pairs VALUES(?,?,?,?,?)", (f"p{i}", f"t{i}", status, decided_at, 24 * H))
        db.executemany("INSERT INTO liq_series VALUES(?,?,?,?)", [(f"p{i}", t, l, k) for t, l, k in pts])
    return db


class PriceReportTests(unittest.TestCase):
    def test_price_change_uses_ratio_and_ignores_decimals(self):
        # fiyat = liq/tok: 10/100 -> 20/100 = %+100; token ondalığı oranı değiştirmez
        db = make([("REVIEW", "KEPT", None, [(0.0, 10.0, 100.0), (H, 20.0, 100.0)])])
        text = pr.report(db, now=30 * H)
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 0 · fiyatı ölçülen 1 (ortanca %+100, yükselen 1, düşen 0, yatay 0)", text)
        self.assertIn("örnek az", text)

    def test_pulled_token_is_counted_separately_not_as_price(self):
        db = make([("BLOCK", "PULLED", 0.5 * H, [(0.0, 10.0, 100.0)])])
        text = pr.report(db, now=30 * H)
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 1 · fiyatı ölçülen 0", text)

    def test_no_survivorship_bias_when_window_too_short(self):
        db = make([("REVIEW", "KEPT", None, [(0.0, 10.0, 100.0)])])
        db.execute("UPDATE pairs SET watch_until = ?", (0.5 * H,))
        self.assertIn("1 sa: ölçülebilen yok", pr.report(db, now=30 * H))

    def test_point_too_far_from_horizon_is_unknown(self):
        db = make([("REVIEW", "KEPT", None, [(0.0, 10.0, 100.0), (1.5 * H, 20.0, 100.0)])])
        text = pr.report(db, now=30 * H)
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 0 · fiyatı ölçülen 0", text)

    def test_zero_token_reserve_is_skipped(self):
        db = make([("REVIEW", "KEPT", None, [(0.0, 10.0, 100.0), (H, 20.0, 0.0)])])
        self.assertIn("1 sa: 1 örnek · havuzu çekilen 0 · fiyatı ölçülen 0", pr.report(db, now=30 * H))
        db = make([("REVIEW", "KEPT", None, [(0.0, 10.0, 0.0), (H, 20.0, 100.0)])])   # başlangıç geçersiz: dışarıda
        self.assertIn("1 sa: ölçülebilen yok", pr.report(db, now=30 * H))

    def test_analysis_without_baseline_is_excluded_regardless_of_outcome(self):
        # kayıt analizden sonra başlamış: ayakta kalanın sonraki noktaları var, çekilenin yok. İkisi de dışarıda kalmalı,
        # yoksa yalnızca ayakta kalanlar sayılır ve çekilme oranı olduğundan düşük görünür.
        late = [(2 * H, 10.0, 100.0), (3 * H, 12.0, 100.0)]   # analiz t=0'da, ilk nokta 2 saat sonra
        db = make([("REVIEW", "KEPT", None, late), ("REVIEW", "PULLED", 1.5 * H, late)])
        self.assertIn("1 sa: ölçülebilen yok", pr.report(db, now=30 * H))

    def test_missing_tables_do_not_crash(self):
        self.assertIn("bulunamadı", pr.report(sqlite3.connect(":memory:")))

    def test_old_series_table_without_tok_is_reported_not_crashed(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE analyses(token TEXT, analyzed_at REAL, status TEXT, decision TEXT)")
        db.execute("CREATE TABLE pairs(pair TEXT, target TEXT, status TEXT, decided_at REAL, watch_until REAL)")
        db.execute("CREATE TABLE liq_series(pair TEXT, t REAL, liq REAL)")
        self.assertIn("bulunamadı", pr.report(db))
