"""Sanal portföy (paper trading): 1000 USDT ile, her uygun karar için sabit boyutlu sanal alım, sabit süre sonra sanal satış.

Salt okunur: yalnızca kayıtlı veriden yeniden hesaplanır, hiçbir şey yazmaz. Hesap her çalıştırmada aynıdır (tekrarlanabilir).

Kurallar (sonuca bakılarak değiştirilmez):
- Başlangıç 1000 USDT, her işlem 50 USDT (başlangıcın %5'i), nakit yetmezse işlem atlanır (atlama sonuca bağlı değildir).
- Alım karar anında, satım HOLD_MIN dakika sonra; fiyat = havuz rezervleri (sabit çarpım, %0,25 komisyon),
  varsayılan %10 vergi her bacakta (ölçülen vergi saklanmıyor), gas yok.
- WBNB havuzlarında boyut BNB fiyatıyla dönüştürülür (zincirden okunan WBNB/USDT oranı); BNB fiyatı yoksa işlem atlanır.
- Havuzu ufuktan önce çekilen token: EN KÖTÜ senaryoda tüm pozisyon kayıp, EN İYİ senaryoda son okumadaki rezervle satış.
  Gerçek sonuç ikisinin arasındadır. Başlangıç fiyatı olmayan analiz sonuca bakılmadan dışarıda (hayatta kalma yanlılığı yok).
- Açık pozisyonlar maliyetinden değerlenir (henüz satılmadı).
Bu bir yatırım tavsiyesi değildir; gas, MEV ve satılamama dahil değildir, gerçek sonuç bundan kötü olabilir.
"""
from __future__ import annotations

import argparse
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from services.market.backtest_report import outcome_at
from services.market.pair_watcher import USDT, WBNB
from services.market.paper_report import TOLERANCE_SEC, _nearest, trade

START_CASH = 1000.0
SIZE_USDT = 50.0
HOLD_MIN = 360
BNB_TOLERANCE_SEC = 3600
SCENARIOS = ("worst", "best")
STRATEGIES = ("ALLOW", "WAIT", "REVIEW", "MOM30")   # ALLOW = asıl strateji; WAIT = en düşük çekilme oranı; REVIEW = örnek büyük, karşılaştırma
ROLES = {"ALLOW": "asıl strateji", "WAIT": "ek deneme (çekilme oranı en düşük)", "REVIEW": "karşılaştırma (örnek büyük)",
         "MOM30": "kilitli kural: 30 dk sonra +%10..+50 yükselmişse gir (kural bu verinin bir kısmında bulundu, tam ileri test değil)"}
# MOM30: karar sınıfına bakmaz. Analizden 30 dk sonra fiyat +%10..+50 arasındaysa o anda girer, HOLD_MIN sonra satar.
# Kural 2026-12-04'te geçmiş veride bulundu (örnek <30); bu satır onu İLERİYE doğru sınamak için kilitli tutulur. Değiştirme.
ENTRY_MIN = 30
MOM_LO, MOM_HI = 0.10, 0.50


def _bnb_at(series: list[tuple[float, float]], t: float) -> float | None:
    best = min(series, key=lambda p: abs(p[0] - t), default=None)
    return best[1] if best and abs(best[0] - t) <= BNB_TOLERANCE_SEC else None


def simulate(db: sqlite3.Connection, decision: str, scenario: str, now: float | None = None,
             start_cash: float = START_CASH, size: float = SIZE_USDT, hold_min: int = HOLD_MIN) -> dict[str, Any] | None:
    now = time.time() if now is None else now
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT a.analyzed_at, p.pair, p.quote, p.status, p.decided_at, p.watch_until FROM analyses a"
            " JOIN pairs p ON p.target = a.token AND p.status IN ('KEPT','PULLED') WHERE a.status='OK'"
            + ("" if decision == "MOM30" else " AND a.decision=?") + " ORDER BY a.analyzed_at",
            () if decision == "MOM30" else (decision,)).fetchall()
        series = db.execute("SELECT pair, t, liq, tok FROM liq_series WHERE tok > 0 AND liq > 0 ORDER BY t").fetchall()
        bnb = [(r["t"], r["usdt"]) for r in db.execute("SELECT t, usdt FROM bnb_price WHERE usdt > 0 ORDER BY t")]
    except sqlite3.OperationalError:
        return None
    points: dict[str, list[tuple[float, float, float]]] = {}
    for r in series:
        points.setdefault(r["pair"], []).append((r["t"], r["liq"], r["tok"]))
    nodata = 0
    trades = []   # (t_in, t_out, proceeds | None = henüz kapanmadı)
    for r in rows:
        pts = points.get(r["pair"])
        entry_min = ENTRY_MIN if decision == "MOM30" else 0
        t_in = r["analyzed_at"] + entry_min * 60
        t_out = t_in + hold_min * 60
        start = _nearest(pts, t_in) if pts else None
        if decision == "MOM30":
            base = _nearest(pts, r["analyzed_at"]) if pts else None
            early = outcome_at(r, ENTRY_MIN, now)
            if t_in > now:
                continue                    # giriş anı henüz gelmedi
            if base is None or start is None or early is None:
                nodata += 1                 # giriş kararı için veri yok
                continue
            if early:
                continue                    # giriş anından önce çekildi: kural girmezdi
            mom = (start[1] / start[2]) / (base[1] / base[2]) - 1
            if not MOM_LO <= mom < MOM_HI:
                continue                    # kural girmez (sonuca değil, girişteki fiyata bakar)
        if start is None or t_in > now:
            nodata += 1
            continue
        units, fx = size, 1.0
        if r["quote"].lower() == WBNB.lower():
            price = _bnb_at(bnb, t_in)
            if price is None:
                nodata += 1
                continue
            units = size / price
            out_price = _bnb_at(bnb, t_out)
            fx = (out_price / price) if out_price else 1.0      # çıkışta WBNB -> USDT kuru; çıkış BNB fiyatı yoksa kur değişmedi varsayılır
        elif r["quote"].lower() != USDT.lower():
            nodata += 1
            continue
        if t_out > now:
            trades.append((t_in, t_out, None))
            continue
        outcome = outcome_at(r, entry_min + hold_min, now)
        if outcome is None:                 # izleme penceresi ufku kapsamıyor: sonuca bakılmadan dışarıda
            nodata += 1
            continue
        if outcome:                         # ufuktan önce çekildi
            ret = -1.0
            if scenario == "best":
                last = [p for p in pts if p[0] <= t_out][-1]
                ret = trade(start[1], start[2], last[1], last[2], units)
                ret = (1 + ret) * fx - 1 if ret is not None else ret
        else:
            end = _nearest(pts, t_out)
            ret = trade(start[1], start[2], end[1], end[2], units) if end else None
            ret = (1 + ret) * fx - 1 if ret is not None else ret
        if ret is None:                     # ufuk noktası yok: en kötüde kayıp, en iyide başa baş
            ret = -1.0 if scenario == "worst" else 0.0
        trades.append((t_in, t_out, size * (1 + ret)))
    events = sorted([(t_in, 1, i) for i, (t_in, _, _) in enumerate(trades)]
                    + [(t_out, 0, i) for i, (_, t_out, pr) in enumerate(trades) if pr is not None])
    cash, taken, skipped, wins, closed = start_cash, set(), 0, 0, 0
    peak = low = start_cash
    max_dd = 0.0
    open_cost = 0.0
    for _, kind, i in events:               # aynı anda önce satım, sonra alım
        if kind == 1:
            if cash >= size:
                cash -= size
                taken.add(i)
                open_cost += size
            else:
                skipped += 1
        elif i in taken:
            proceeds = trades[i][2]
            cash += proceeds
            open_cost -= size
            closed += 1
            wins += 1 if proceeds > size else 0
            equity = cash + open_cost
            peak = max(peak, equity)
            max_dd = max(max_dd, (peak - equity) / peak)
    equity = cash + open_cost
    still_open = sum(1 for i in taken if trades[i][2] is None)
    return {"decision": decision, "scenario": scenario, "start_cash": start_cash, "size": size, "hold_min": hold_min,
            "trades": len(taken), "closed": closed, "open": still_open, "wins": wins, "skipped_cash": skipped,
            "skipped_nodata": nodata, "cash": cash, "equity": equity, "pnl_pct": 100 * (equity / start_cash - 1),
            "max_drawdown_pct": 100 * max_dd, "first_trade": min((trades[i][0] for i in taken), default=None)}


def report(db: sqlite3.Connection, now: float | None = None) -> str:
    now = time.time() if now is None else now
    lines = [f"Sanal portföy: {START_CASH:g} USDT başlangıç, işlem başına {SIZE_USDT:g} USDT, {HOLD_MIN // 60} saat tut, "
             "sat (komisyon %0,25, varsayılan vergi her bacakta %10, gas yok)"]
    for decision in STRATEGIES:
        role = ROLES[decision]
        lines += ["", (f"{decision} kuralıyla alım ({role}):" if decision == "MOM30" else f"{decision} kararlarında alım ({role}):")]
        res = {sc: simulate(db, decision, sc, now) for sc in SCENARIOS}
        if res["worst"] is None:
            lines.append("  gerekli tablo bulunamadı")
            continue
        w = res["worst"]
        if not w["trades"]:
            lines.append(f"  sanal işlem yok (veri yok nedeniyle atlanan: {w['skipped_nodata']})")
            continue
        since = time.strftime("%Y-%m-%d %H:%M", time.gmtime(w["first_trade"])) + " UTC"
        small = "  (az işlem, yorum yapma)" if w["closed"] < 30 else ""
        lines.append(f"  {w['trades']} sanal alım ({w['closed']} kapandı, {w['open']} açık), ilk işlem {since}{small}")
        lines.append(f"  atlanan: {w['skipped_cash']} nakit yetmedi, {w['skipped_nodata']} veri yok")
        for sc, label in (("worst", "en kötü (çekilen = tamamen kayıp)"), ("best", "en iyi  (çekilen = son okumadan satış)")):
            r = res[sc]
            lines.append(f"  {label}: bakiye {r['equity']:.0f} USDT (%{r['pnl_pct']:+.1f}), kârlı {r['wins']}/{r['closed']}, "
                         f"en büyük düşüş %{r['max_drawdown_pct']:.0f}")
    lines += ["", "  Not: yatırım tavsiyesi değil; gas, MEV ve satılamama dahil değil. Açık pozisyonlar maliyetinden değerlenir."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sanal portföy raporu (salt okunur)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tokenoskobi/watcher"))
    args = parser.parse_args(argv)
    path = Path(args.state_dir).expanduser() / "pairs.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        print(report(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
