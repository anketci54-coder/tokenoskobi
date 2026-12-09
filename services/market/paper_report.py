"""Kâğıt üstü işlem raporu (paper trading): her karar anında sanal alım, ufukta sanal satış. Salt okunur.

Model (sabit çarpım havuzu, PancakeSwap V2): alım karar anındaki rezervlerle, satış ufuktaki rezervlerle yapılır.
Havuz komisyonu %0,25 ve her bacakta VARSAYILAN token vergisi (ölçülen vergi analiz tablosunda saklanmıyor, bu yüzden
hepsine aynı varsayım) dahildir. Gas DAHİL DEĞİL. Pozisyon boyutu para birimi cinsinden sabit ve ayarlanabilir;
sistem BNB'nin dolar fiyatını bilmez, bu yüzden sonuç yüzde olarak verilir.

Havuzu ufuktan önce çekilen token için iki sonuç: EN KÖTÜ (tamamen kayıp) ve EN İYİ (çekilmenin fark edildiği okumadaki
rezervle satılabilmiş gibi). Gerçek sonuç ikisinin arasındadır. Başlangıç noktası olmayan analiz sonuca bakılmadan
dışarıda kalır (hayatta kalma yanlılığı, bkz. price_report).
Bu bir yatırım tavsiyesi değildir; MEV, satılamama ve gas gerçekte sonucu kötüleştirir.
"""
from __future__ import annotations

import argparse
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path

from services.market.backtest_report import outcome_at
from services.market.pair_watcher import QUOTES, USDT, WBNB

HORIZONS_MIN = (60, 360, 1440)
MIN_SAMPLE = 30
TOLERANCE_SEC = 900
FEE = 0.9975                      # PancakeSwap V2: %0,25
ASSUMED_TAX = 0.10                # her bacakta (alış ve satış) varsayılan token vergisi; ölçülmedi
POSITION = {WBNB: 0.1, USDT: 50.0}  # para birimi cinsinden sabit sanal pozisyon (WBNB için BNB cinsinden)


def trade(q_in: float, t_in: float, q_out: float, t_out: float, size: float, tax: float = ASSUMED_TAX) -> float | None:
    """Net getiri oranı: `size` kadar parayla (q_in, t_in) rezervinden alıp (q_out, t_out) rezervine satmak."""
    if min(q_in, t_in, q_out, t_out) <= 0 or size <= 0:
        return None
    bought = t_in * size * FEE / (q_in + size * FEE)
    delivered = bought * (1 - tax) * (1 - tax)   # alış vergisi + satış vergisi (pooldan çıkan ve havuza giren)
    received = q_out * delivered * FEE / (t_out + delivered * FEE)
    return received / size - 1


def _nearest(points: list[tuple[float, float, float]], target: float):
    best = min(points, key=lambda p: abs(p[0] - target), default=None)
    return best if best and abs(best[0] - target) <= TOLERANCE_SEC else None


def _stats(values: list[float]) -> dict[str, float | int] | None:
    if not values:
        return None
    return {"median": statistics.median(values), "mean": statistics.fmean(values),
            "wins": sum(1 for v in values if v > 0), "count": len(values)}


def _summary(st: dict[str, float | int] | None) -> str:
    if not st:
        return "yok"
    return f"ortanca %{100 * st['median']:+.0f}, ortalama %{100 * st['mean']:+.0f}, kârlı {st['wins']}/{st['count']}"


def stats(db: sqlite3.Connection, now: float | None = None) -> list[dict] | None:
    """Karar x ufuk bazında sanal işlem sonuçları. Tablo yoksa None; örnek yoksa `n` = 0."""
    now = time.time() if now is None else now
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT a.decision, a.analyzed_at, p.pair, p.quote, p.status, p.decided_at, p.watch_until FROM analyses a"
            " JOIN pairs p ON p.target = a.token AND p.status IN ('KEPT','PULLED') WHERE a.status='OK'").fetchall()
        series = db.execute("SELECT pair, t, liq, tok FROM liq_series WHERE tok > 0 AND liq > 0 ORDER BY t").fetchall()
    except sqlite3.OperationalError:
        return None
    points: dict[str, list[tuple[float, float, float]]] = {}
    for r in series:
        points.setdefault(r["pair"], []).append((r["t"], r["liq"], r["tok"]))
    out = []
    for decision in ("ALLOW", "REVIEW", "WAIT", "BLOCK"):
        mine = [r for r in rows if r["decision"] == decision and r["pair"] in points and r["quote"] in POSITION]
        for horizon in HORIZONS_MIN:
            worst: list[float] = []
            best: list[float] = []
            pulled = unmeasured = 0
            for r in mine:
                pts = points[r["pair"]]
                start = _nearest(pts, r["analyzed_at"])
                outcome = outcome_at(r, horizon, now)
                if start is None or outcome is None:
                    continue
                size = POSITION[r["quote"]]
                end_t = r["analyzed_at"] + horizon * 60
                if outcome:                      # ufuktan önce çekildi
                    pulled += 1
                    last = [p for p in pts if p[0] <= end_t][-1]
                    worst.append(-1.0)
                    if (v := trade(start[1], start[2], last[1], last[2], size)) is not None:
                        best.append(v)
                    continue
                end = _nearest(pts, end_t)
                v = trade(start[1], start[2], end[1], end[2], size) if end else None
                if v is None:
                    unmeasured += 1
                    continue
                worst.append(v)
                best.append(v)
            out.append({"decision": decision, "horizon": horizon, "n": len(worst) + unmeasured, "pulled": pulled,
                        "unmeasured": unmeasured, "measured": len(worst), "enough": len(worst) >= MIN_SAMPLE,
                        "worst": _stats(worst), "best": _stats(best), "has_points": bool(mine)})
    return out


def report(db: sqlite3.Connection, now: float | None = None) -> str:
    data = stats(db, now)
    if data is None:
        return "Kâğıt üstü rapor: gerekli tablo ya da fiyat kaydı bulunamadı."
    lines = ["Kâğıt üstü işlem: karar anında sanal alım, ufukta sanal satış (sabit çarpım, komisyon %0,25,"
             f" varsayılan vergi her bacakta %{100 * ASSUMED_TAX:.0f}, gas yok)",
             f"  sanal pozisyon: {POSITION[WBNB]:g} {QUOTES[WBNB]} ya da {POSITION[USDT]:g} {QUOTES[USDT]}"]
    for decision in ("ALLOW", "REVIEW", "WAIT", "BLOCK"):
        lines += ["", f"{decision}:"]
        mine = [x for x in data if x["decision"] == decision]
        if not any(x["has_points"] for x in mine):
            lines.append("  fiyat kaydı olan analiz yok")
            continue
        for x in mine:
            if not x["n"]:
                lines.append(f"  {x['horizon'] // 60:>2} sa: ölçülebilen yok")
                continue
            note = "" if x["enough"] else "  (örnek az, yorum yapma)"
            lines.append(f"  {x['horizon'] // 60:>2} sa: {x['n']} örnek · havuzu çekilen {x['pulled']} · "
                         f"ölçülemeyen {x['unmeasured']}{note}")
            lines.append(f"        en kötü (çekilen = tamamen kayıp): {_summary(x['worst'])}")
            lines.append(f"        en iyi  (çekilen = son okumadan satış): {_summary(x['best'])}")
    lines += ["", "  Not: yatırım tavsiyesi değil. Gas, MEV ve satılamama dahil değil; gerçek sonuç bundan kötü olabilir."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kâğıt üstü işlem raporu (salt okunur)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tokenoskobi/watcher"))
    args = parser.parse_args(argv)
    path = Path(args.state_dir).expanduser() / "pairs.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        print(report(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
