"""Batanların ortak özellikleri (salt okunur): karar anında bilinen özelliğe göre 6 saatte havuz çekilme oranı.

Özellik VAR ↔ YOK iki grubun çekilme oranı karşılaştırılır; Wilson aralıkları çakışıyorsa fark kanıtlanmış sayılmaz.
Yalnızca karar anında bilinen özellikler kullanılır (sonradan öğrenilen bir şey kullanılmaz). Eligibility sonuca
bağlı değildir (backtest_report.outcome_at). Bu bir nedensellik iddiası değildir: özellikler birbirine bağlıdır
(örn. sahip aktif cüzdansa LP genelde yakılmamıştır) ve küçük örnekte etki zamanla küçülebilir.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from services.market.backtest_report import outcome_at
from services.market.pair_watcher import USDT, wilson

HORIZON_MIN = 360
MIN_GROUP = 15
# (anahtar, ad)
FACTORS = (
    ("owner=OWNER_RENOUNCED", "Sahip vazgeçmiş"),
    ("owner=OWNER_ACTIVE_CONTRACT", "Sahip bir kontrat"),
    ("owner=OWNER_ACTIVE_EOA", "Sahip tek bir cüzdan"),
    ("owner=OWNER_UNKNOWN", "Sahip bilinmiyor"),
    ("W:LP_NOT_BURNED", "LP yakılmamış"),
    ("n_warnings>=3", "3 ya da daha çok uyarı"),
    ("quote=USDT", "USDT ile eşleşmiş"),
)


def features(row: sqlite3.Row) -> set[str]:
    """Bir analizin karar anında bilinen özellik anahtarları."""
    try:
        warnings = set(json.loads(row["warnings"] or "[]"))
    except ValueError:
        warnings = set()
    try:
        controls = json.loads(row["controls"]) if row["controls"] else {}
    except ValueError:
        controls = {}
    owner = (controls.get("owner") or {}).get("status") or "NONE"
    found = {"W:" + w for w in warnings} | {"owner=" + owner}
    if len(warnings) >= 3:
        found.add("n_warnings>=3")
    if (row["quote"] or "").lower() == USDT.lower():
        found.add("quote=USDT")
    return found


def _group(values: list[int]) -> dict[str, Any]:
    n = len(values)
    low, high = wilson(sum(values), n) if n else (None, None)
    return {"n": n, "pulled": sum(values), "rate": sum(values) / n if n else None, "low": low, "high": high}


def table(db: sqlite3.Connection, now: float | None = None, horizon: int = HORIZON_MIN) -> dict[str, Any] | None:
    now = time.time() if now is None else now
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT a.analyzed_at, a.warnings, p.quote, p.controls, p.status, p.decided_at, p.watch_until FROM analyses a"
            " JOIN pairs p ON p.target = a.token AND p.status IN ('KEPT','PULLED') WHERE a.status='OK'").fetchall()
    except sqlite3.OperationalError:
        return None
    data = [(features(r), 1 if o else 0) for r in rows if (o := outcome_at(r, horizon, now)) is not None]
    out = []
    for key, label in FACTORS:
        a = [y for f, y in data if key in f]
        b = [y for f, y in data if key not in f]
        if len(a) < MIN_GROUP or len(b) < MIN_GROUP:
            continue
        ga, gb = _group(a), _group(b)
        distinct = not (ga["low"] <= gb["high"] and gb["low"] <= ga["high"])
        out.append({"key": key, "label": label, "with": ga, "without": gb, "distinct": distinct})
    total = [y for _, y in data]
    return {"horizon": horizon, "n": len(total), "pulled": sum(total), "rows": out}


def report(db: sqlite3.Connection, now: float | None = None) -> str:
    t = table(db, now)
    if t is None:
        return "Faktör raporu: analiz tablosu bulunamadı."
    if not t["n"]:
        return "Faktör raporu: ölçülebilen analiz yok."
    lines = [f"Batanların ortak özellikleri ({t['horizon'] // 60} sa): ölçülebilen {t['n']}, havuzu çekilen {t['pulled']} "
             f"(%{100 * t['pulled'] / t['n']:.0f})",
             f"  özellik VAR ↔ YOK çekilme oranı; * = aralıklar çakışmıyor (her iki grupta en az {MIN_GROUP})"]
    for r in sorted(t["rows"], key=lambda r: r["with"]["rate"] - r["without"]["rate"], reverse=True):
        a, b = r["with"], r["without"]
        lines.append(f"  {'*' if r['distinct'] else ' '} {r['label']:26s} var %{100 * a['rate']:3.0f} ({a['n']:3d}) ↔ "
                     f"yok %{100 * b['rate']:3.0f} ({b['n']:3d})")
    if not t["rows"]:
        lines.append("  yeterli örneği olan özellik yok")
    lines.append("  Not: nedensellik değil; özellikler birbirine bağlı ve küçük örnekte etki zamanla küçülebilir.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Faktör raporu (salt okunur)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tokenoskobi/watcher"))
    args = parser.parse_args(argv)
    path = Path(args.state_dir).expanduser() / "pairs.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        print(report(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
