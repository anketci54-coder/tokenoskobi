"""Sanal cüzdan (ileri test): 1000 USDT ile, canlı MOM30 sinyallerine göre sanal alım-satım. Yalnızca bilgi, işlem/cüzdan yetkisi yok.

Salt okunur ve tekrarlanabilir: yalnızca `signals` tablosundan yeniden hesaplanır. Kurallar KİLİTLİDİR, sonuca bakılarak değiştirilmez:
- Başlangıç START_CASH USDT, yalnızca START_T anından sonra giriş yapılan sinyaller sayılır (geçmiş veri karışmaz).
- Tutar = en küçüğü(özsermaye x BALANCE_PCT, giriş anındaki havuz (karşı taraf rezervi, USDT) x POOL_PCT, MAX_SIZE).
  Özsermaye = nakit + açık pozisyonların maliyeti (henüz sonuçlanmamış kâr/zarara bakılmaz). Nakit yetmezse işlem atlanır.
- Alım sinyal anında, satım HOLD_MIN dakika sonra. Havuz rezervleriyle sabit çarpım (komisyon %0,25), her bacakta %10 vergi VARSAYIMI,
  swap başına GAS_USDT VARSAYIMI. Ufuktan önce havuzu çekilen = tamamen kayıp (en kötü senaryo).
- MEV, satılamama (honeypot) ve gerçek dolum farkı modellenmez; gerçek sonuç bundan kötü olabilir. Yatırım tavsiyesi değildir.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from services.market import signal_log as sl

START_T = 1796853600.0          # 2026-12-09 22:00 UTC = 2026-12-10 00:00 (UTC+2)
FILTER_START_T = 1796891302.0   # satış testi filtresinin başladığı an (ilk test kaydı; sabit, sonradan kayamaz)
STRICT_FROM_T = 1797026400.0    # 2026-12-12 00:00 (UTC+2) ve sonrası: yalnızca güncel sürüm (SIM_VERSION) testinden PASS alan sinyaller. Öncesi eski kuralla kalır (geçmiş yeniden yazılmaz)
MIN_VERSION_SCHEDULE = ((STRICT_FROM_T, 4),)    # (başlangıç anı, o andan sonra gereken en düşük test sürümü). Yeni sürüm = yeni satır; eski satırlar değişmez, geçmiş yeniden yazılmaz
START_CASH = 1000.0
BALANCE_PCT = 0.05
POOL_PCT = 0.005
MAX_SIZE = 50.0
MIN_SIZE = 5.0                  # bunun altında gas verimi bozar: işlem atlanır
HOLD_MIN = 360
GAS_USDT = sl.GAS_USDT


def _bnb_at(series: list[tuple[float, float]], t: float) -> float | None:
    from services.market import paper_portfolio as pf
    return pf._bnb_at(series, t)


def simulate(db: sqlite3.Connection, now: float | None = None) -> dict[str, Any] | None:
    from services.market import paper_portfolio as pf
    now = time.time() if now is None else now
    try:
        have = {r[1] for r in db.execute("PRAGMA table_info(signals)")}
        sim_cols = ", ".join(("s.sim_status" if "sim_status" in have else "NULL", "s.sim_rt_loss" if "sim_rt_loss" in have else "NULL", "s.evaluated_at",
                              "s.sim_decimals" if "sim_decimals" in have else "NULL", "s.sim_version" if "sim_version" in have else "NULL"))
        rows = db.execute(
            "SELECT s.pair, s.token, s.entry_t, s.entry_liq, s.entry_tok, s.mom, s.quote, p.status, p.decided_at, p.watch_until, " + sim_cols +
            " FROM signals s JOIN pairs p ON p.pair = s.pair WHERE s.rule=? AND s.fired=1 AND s.entry_t>=? ORDER BY s.entry_t",
            (sl.RULE, START_T)).fetchall()
        # satış testi filtresi, ilk test sonucunun kaydedildiği andan itibaren geçerlidir (öncesindeki sinyaller testsizdi, kural geriye işlemez)
        filter_from = FILTER_START_T if "sim_at" in have else None
        bnb = [(r[0], r[1]) for r in db.execute("SELECT t, usdt FROM bnb_price WHERE usdt>0 ORDER BY t")]
    except sqlite3.Error:
        return None
    plans = []      # her biri: giriş zamanı, çıkış zamanı, havuz (USDT), quote türü, ...
    nodata = 0
    skipped_sim = 0
    for pair, token, entry_t, q, tk, mom, quote, status, decided, watch_until, sim_status, sim_loss, evaluated_at, sim_dec, sim_ver in rows:
        need = max([v for t, v in MIN_VERSION_SCHEDULE if evaluated_at >= t], default=0)
        stale = (sim_ver or 0) < need                                                   # eski sürüm testine güvenilmez (kesimden sonra)
        if filter_from is not None and evaluated_at >= filter_from and (sim_status != "PASS" or stale):
            skipped_sim += 1                      # satış testini geçemedi (veya henüz sonuçlanmadı): girilmez
            continue
        ep = sl.realistic_entry(db, pair, evaluated_at, entry_t)       # sinyal ancak değerlendirildiğinde bilinir: giriş o andan sonraki ilk okumadan
        if ep is None:
            nodata += 1
            continue
        entry_t, q, tk = ep
        price, is_usdt = 1.0, True
        if quote.lower() == pf.WBNB.lower():
            is_usdt = False
            price = _bnb_at(bnb, entry_t) or 0.0
        elif quote.lower() != pf.USDT.lower():
            nodata += 1
            continue
        if price <= 0:
            nodata += 1
            continue
        plans.append({"pair": pair, "token": token, "t_in": entry_t, "t_out": entry_t + HOLD_MIN * 60, "q": q, "tk": tk, "price": price,
                      "pool_usdt": q * price, "quote_is_usdt": is_usdt, "sim_status": sim_status, "sim_rt_loss": sim_loss, "mom": mom, "px_scale": (10.0 ** (sim_dec - 18) if sim_dec is not None else None), "status": status, "decided": decided, "watch_until": watch_until})
    events = sorted([(p["t_in"], 1, i) for i, p in enumerate(plans)] + [(p["t_out"], 0, i) for i, p in enumerate(plans)])
    cash, open_cost, unres_cost = START_CASH, 0.0, 0.0
    taken: dict[int, dict[str, Any]] = {}
    skipped_cash = skipped_small = 0
    closed = wins = unresolved = 0
    peak = START_CASH
    max_dd = 0.0
    log: list[dict[str, Any]] = []
    curve: list[tuple[float, float]] = [(START_T, START_CASH)]
    for t, kind, i in events:
        if t > now:
            continue
        p = plans[i]
        if kind == 1:
            equity = cash + open_cost + unres_cost
            size = min(equity * BALANCE_PCT, p["pool_usdt"] * POOL_PCT, MAX_SIZE)
            if size < MIN_SIZE:
                skipped_small += 1
                continue
            if cash < size + GAS_USDT:
                skipped_cash += 1
                continue
            cash -= size + GAS_USDT
            open_cost += size
            taken[i] = {"size": size, "slip_pct": 100 * size / p["pool_usdt"], "token": p["token"], "t_in": p["t_in"], "t_out": p["t_out"],
                        "state": "open", "pnl": None, "sim_status": p["sim_status"], "sim_rt_loss": p["sim_rt_loss"], "i": i, "entry_price": p["q"] / p["tk"] * p["price"],
                        "now_price": None, "exit_price": None, "unrealized": None, "pulled": False}
            continue
        pos = taken.get(i)
        if pos is None or pos.get("done"):
            continue
        end = p["t_out"]
        if p["watch_until"] is None or p["watch_until"] < end:
            unresolved += 1
            pos["done"] = True
            pos["state"] = "unresolved"
            open_cost -= pos["size"]
            unres_cost += pos["size"]
            continue                              # izleme ufku kapsamıyor: bilinmiyor, "belirsiz" olarak maliyetinden ayrı tutulur
        size = pos["size"]
        out = price_out = None
        if p["status"] == "PULLED" and p["decided"] is not None and p["decided"] <= end:
            proceeds = 0.0
        else:
            out = sl._nearest_point(db, p["pair"], end)
            ret = pf.trade(p["q"], p["tk"], out[1], out[2], size / p["price"]) if out else None
            price_out = p["price"] if p["quote_is_usdt"] else _bnb_at(bnb, end)
            if ret is None or price_out is None:
                unresolved += 1
                pos["done"] = True
                pos["state"] = "unresolved"
                open_cost -= size
                unres_cost += size
                continue
            proceeds = size * (1 + ret) * (price_out / p["price"])      # çıkışta WBNB -> USDT kuru
        proceeds = max(proceeds - GAS_USDT, 0.0) if proceeds > 0 else 0.0
        cash += proceeds
        open_cost -= size
        pos["done"] = True
        pos["pulled"] = pos.get("pulled") or (proceeds <= 0)
        pos["state"] = "closed"
        pos["pnl"] = proceeds - size - GAS_USDT
        if proceeds > 0 and out is not None:
            pos["exit_price"] = out[1] / out[2] * price_out
        closed += 1
        wins += 1 if proceeds > size + GAS_USDT else 0
        log.append({"token": p["token"], "t_out": t, "size": size, "pnl": proceeds - size - GAS_USDT})
        equity = cash + open_cost + unres_cost
        curve.append((t, equity))
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
    unrealized_total = 0.0
    for pos in taken.values():                    # açık pozisyonların TAHMİNİ anlık değeri (bakiyeye işlenmez, ayrı gösterilir)
        if pos["state"] != "open":
            continue
        p = plans[pos["i"]]
        size = pos["size"]
        if p["status"] == "PULLED" and p["decided"] is not None and p["decided"] <= now:
            pos["pulled"], pos["unrealized"] = True, -size - GAS_USDT
        else:
            row = db.execute("SELECT t, liq, tok FROM liq_series WHERE pair=? AND tok>0 AND liq>0 AND t<=? ORDER BY t DESC LIMIT 1",
                             (p["pair"], now)).fetchone()
            price_now = p["price"] if p["quote_is_usdt"] else _bnb_at(bnb, now)
            if row is None or price_now is None or now - row[0] > 1800:
                continue                           # güncel okuma yok: tahmin yapılmaz
            ret = pf.trade(p["q"], p["tk"], row[1], row[2], size / p["price"])
            if ret is None:
                continue
            pos["now_price"] = row[1] / row[2] * price_now
            pos["unrealized"] = max(size * (1 + ret) * (price_now / p["price"]) - GAS_USDT, 0.0) - size - GAS_USDT
        unrealized_total += pos["unrealized"] + GAS_USDT      # alım gazı nakitten zaten düşülmüş; tahmini farkta tekrar sayılmaz
    for pos in taken.values():                    # token fiyatı: saklanan rezerv 18 ondalığa göre bölündü; gerçek ondalık biliniyorsa düzelt, bilinmiyorsa gösterme
        scale = plans[pos["i"]]["px_scale"]
        for key in ("entry_price", "now_price", "exit_price"):
            if pos[key] is not None:
                pos[key] = pos[key] * scale if scale is not None else None
    open_n = sum(1 for pos in taken.values() if not pos.get("done"))
    equity = cash + open_cost + unres_cost
    return {"start_cash": START_CASH, "start_t": START_T, "balance_pct": BALANCE_PCT, "pool_pct": POOL_PCT, "max_size": MAX_SIZE,
            "taken": len(taken), "closed": closed, "open": open_n, "unresolved": unresolved, "wins": wins,
            "skipped_cash": skipped_cash, "skipped_small": skipped_small, "skipped_nodata": nodata, "skipped_sim": skipped_sim, "sim_filter": filter_from is not None and now >= filter_from,
            "unrealized": unrealized_total, "equity_est": cash + open_cost + unres_cost + unrealized_total,
            "cash": cash, "open_cost": open_cost, "unresolved_cost": unres_cost, "equity": equity, "equity_worst": cash + open_cost, "pnl_pct": 100 * (equity / START_CASH - 1),
            "max_drawdown_pct": 100 * max_dd, "last": log[-5:], "curve": curve[-80:],
            "positions": sorted(taken.values(), key=lambda x: -x["t_in"])[:12],
            "avg_size": (sum(pos["size"] for pos in taken.values()) / len(taken)) if taken else 0.0,
            "avg_slip_pct": (sum(pos["slip_pct"] for pos in taken.values()) / len(taken)) if taken else 0.0,
            "started": now >= START_T}


def report(db: sqlite3.Connection, now: float | None = None) -> str:
    r = simulate(db, now)
    head = (f"Sanal cüzdan {START_CASH:g} USDT, başlangıç 2026-12-10 00:00 (UTC+2). Tutar = en küçüğü(özsermaye %{BALANCE_PCT*100:g}, "
            f"havuz %{POOL_PCT*100:g}, tavan {MAX_SIZE:g} USDT); {HOLD_MIN // 60} saat tut; gas swap başına {GAS_USDT:.2f} USDT (varsayım).")
    if r is None:
        return head + "\n  gerekli tablo bulunamadı"
    if not r["taken"]:
        return head + f"\n  henüz sanal işlem yok (atlanan: {r['skipped_cash']} nakit, {r['skipped_small']} küçük tutar, {r['skipped_nodata']} veri yok)"
    small = "  (az işlem, yorum yapma)" if r["closed"] < 30 else ""
    return "\n".join([head,
        f"  {r['taken']} sanal alım ({r['closed']} kapandı, {r['open']} açık){small}, ortalama tutar {r['avg_size']:.0f} USDT, ortalama kayma %{r['avg_slip_pct']:.2f}",
        f"  bakiye {r['equity']:.0f} USDT (%{r['pnl_pct']:+.1f}), nakit {r['cash']:.0f}, açıkta {r['open_cost']:.0f}, kârlı {r['wins']}/{r['closed']}, "
        f"en büyük düşüş %{r['max_drawdown_pct']:.0f}",
        f"  atlanan: {r['skipped_cash']} nakit yetmedi, {r['skipped_small']} tutar çok küçük, {r['skipped_nodata']} veri yok, {r['skipped_sim']} satış testinde elendi; belirsiz: {r['unresolved']} ({r['unresolved_cost']:.0f} USDT, en kötü bakiye {r['equity_worst']:.0f})",
        "  Not: yatırım tavsiyesi değil; MEV ve satılamama (honeypot) dahil değil, gerçek sonuç daha kötü olabilir."])


def main(argv: list[str] | None = None) -> int:
    import argparse
    from contextlib import closing
    from pathlib import Path
    parser = argparse.ArgumentParser(description="Sanal cüzdan raporu (salt okunur)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tokenoskobi/watcher"))
    args = parser.parse_args(argv)
    path = Path(args.state_dir).expanduser() / "pairs.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        print(report(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
