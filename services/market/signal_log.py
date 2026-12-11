"""MOM30 canlı sinyal kaydı: yalnızca bilgi, hiçbir işlem veya cüzdan yetkisi yok.

Kural (2026-12-04'te geçmiş veride bulundu, örnek <30; bu modül onu İLERİYE doğru sınar ve KİLİTLİDİR):
analizden ENTRY_MIN dakika sonra fiyat +%10..+%50 arasındaysa "sinyal" verilir.

Neden ayrı bir kayıt: sanal portföy işlemleri sonradan hesaplar. Burada sinyal, o an görülen fiyatla
KAYDEDİLİR (giriş anı değiştirilemez), sonuç sonradan ölçülür. Değerlendirme çift başına bir kez yapılır ve
sonuca bakmaz: giriş anında çekilmiş (KEPT olmayan) çiftler girilemez, atlanır. Sinyal vermeyenler de
(fired=0) kaydedilir ki ileri testte karşılaştırma grubu olsun.
"""
from __future__ import annotations

import random
import sqlite3
import statistics
import time
from typing import Any

from services.market.sell_sim import SIM_VERSION    # tek kaynak: ölçüm mantığı değişince orada artırılır; eski sürüm sonuçları sayılmaz

RULE = "MOM30"
ENTRY_MIN = 30
MOM_LO, MOM_HI = 0.10, 0.50
EVAL_WINDOW_SEC = 900      # giriş anından sonra en geç bu kadar içinde değerlendirilir
TOLERANCE_SEC = 900        # fiyat noktası hedef ana en çok bu kadar uzak olabilir
HOLD_MIN = (360, 720)      # 6 ve 12 saat
MIN_SAMPLE = 30
DECISION_N = 60            # karar için canlı satış testini geçen en az bu kadar sinyal
DECISION_DAYS = 14         # ve en az bu kadar takvim günü (tek piyasa rejimi riskine karşı)
SIZE_USDT = 10.0
SELLS_OK = "OK:SELLS_OBSERVED"
GAS_USDT = 0.30            # VARSAYIM: BSC'de bir swap için ~0,30 USDT (ölçülmedi); alım ve satım için ayrı düşülür

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS signals(pair TEXT, rule TEXT, token TEXT, analyzed_at REAL, evaluated_at REAL,"
    " entry_t REAL, entry_liq REAL, entry_tok REAL, mom REAL, fired INTEGER, quote TEXT,"
    " PRIMARY KEY(pair, rule)) WITHOUT ROWID")
MIN_GAP_SEC = 900          # taban ve giriş noktaları arasında en az bu kadar süre olmalı (aynı noktayı seçmesinler)


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(SCHEMA)
    if "sell_state" not in {r[1] for r in db.execute("PRAGMA table_info(signals)")}:
        db.execute("ALTER TABLE signals ADD COLUMN sell_state TEXT")    # sinyal anındaki satış davranışı (anlık görüntü)


def _nearest_point(db: sqlite3.Connection, pair: str, target: float) -> tuple[float, float, float] | None:
    row = db.execute(
        "SELECT t, liq, tok FROM liq_series WHERE pair=? AND tok>0 AND liq>0 AND t BETWEEN ? AND ?"
        " ORDER BY ABS(t-?) LIMIT 1", (pair, target - TOLERANCE_SEC, target + TOLERANCE_SEC, target)).fetchone()
    return (row[0], row[1], row[2]) if row else None


def realistic_entry(db: sqlite3.Connection, pair: str, evaluated_at: float | None, entry_t: float) -> tuple[float, float, float] | None:
    """Sinyal ancak değerlendirildiği anda bilinir: giriş, o andan sonraki ilk havuz okumasıyla yapılır (gecikme dahil).
    Henüz böyle bir okuma yoksa None (bilinmiyor)."""
    at = max(entry_t, evaluated_at or entry_t)
    row = db.execute("SELECT t, liq, tok FROM liq_series WHERE pair=? AND t>=? AND t<=? AND liq>0 AND tok>0 ORDER BY t LIMIT 1",
                     (pair, at, at + TOLERANCE_SEC)).fetchone()
    return (row[0], row[1], row[2]) if row else None


def record_signals(db: sqlite3.Connection, now: float | None = None) -> int:
    """Giriş anı gelmiş ve henüz değerlendirilmemiş çiftleri değerlendirir. Hata fırlatmaz; sinyal sayısını döner."""
    now = time.time() if now is None else now
    try:
        _ensure_schema(db)
        lo, hi = now - (ENTRY_MIN * 60 + EVAL_WINDOW_SEC), now - ENTRY_MIN * 60
        rows = db.execute(
            "SELECT a.token, a.analyzed_at, p.pair, p.quote, a.sell_state FROM analyses a"
            " JOIN pairs p ON p.target = a.token AND p.status = 'KEPT'"
            " WHERE a.status='OK' AND a.analyzed_at BETWEEN ? AND ?"
            " AND NOT EXISTS (SELECT 1 FROM signals s WHERE (s.pair = p.pair OR s.token = a.token) AND s.rule = ?)",
            (lo, hi, RULE)).fetchall()
        fired = 0
        seen: set[str] = set()
        for token, analyzed_at, pair, quote, sell_state in rows:
            if token in seen:
                continue                       # bir token için tek sinyal (birden çok çift olsa da)
            seen.add(token)
            base = _nearest_point(db, pair, analyzed_at)
            entry = _nearest_point(db, pair, analyzed_at + ENTRY_MIN * 60)
            if base is None or entry is None or entry[0] - base[0] < MIN_GAP_SEC:
                continue                       # veri yok: değerlendirme yapılmaz (tahmin etmiyoruz)
            mom = (entry[1] / entry[2]) / (base[1] / base[2]) - 1
            hit = 1 if MOM_LO <= mom < MOM_HI else 0
            db.execute("INSERT OR IGNORE INTO signals(pair, rule, token, analyzed_at, evaluated_at, entry_t, entry_liq, entry_tok, mom, fired,"
                       " quote, sell_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (pair, RULE, token, analyzed_at, now, entry[0], entry[1], entry[2], mom, hit, quote, sell_state))
            fired += hit
        db.commit()
        return fired
    except sqlite3.Error:
        return 0


def _boot_ci(values: list[float], runs: int = 2000) -> tuple[float, float]:
    rng = random.Random(7)
    means = sorted(statistics.fmean(rng.choice(values) for _ in values) for _ in range(runs))
    return means[int(0.025 * runs)], means[int(0.975 * runs)]


def _diff_ci(a: list[float], b: list[float], runs: int = 2000) -> dict[str, Any]:
    """Ortalama farkı (a - b) ve bootstrap %95 aralığı: piyasanın genel yükselişini eler."""
    rng = random.Random(11)
    diffs = sorted(statistics.fmean(rng.choice(a) for _ in a) - statistics.fmean(rng.choice(b) for _ in b) for _ in range(runs))
    return {"diff": statistics.fmean(a) - statistics.fmean(b), "ci": (diffs[int(0.025 * runs)], diffs[int(0.975 * runs)])}


def _group(returns: list[float], pending: int) -> dict[str, Any]:
    out: dict[str, Any] = {"n": len(returns), "pending": pending, "enough": len(returns) >= MIN_SAMPLE}
    if returns:
        out.update(mean=statistics.fmean(returns), median=statistics.median(returns),
                   wins=sum(r > 0 for r in returns), total_loss=sum(r <= -0.99 for r in returns))
        out["ci"] = _boot_ci(returns) if len(returns) >= 5 else None
        ordered = sorted(returns, reverse=True)
        total = sum(returns)
        out["top_share"] = ordered[0] / total if total > 0 else None                    # en iyi tek işlemin toplam kazançtaki payı
        out["mean_ex3"] = statistics.fmean(ordered[3:]) if len(ordered) > 6 else None   # en iyi 3 işlem çıkarılınca ortalama
    return out


def stats(db: sqlite3.Connection, now: float | None = None) -> dict[str, Any] | None:
    """İleri test sonuçları: sinyal verenler ve vermeyenler, 6 ve 12 saat. Tablo yoksa None."""
    from services.market import paper_portfolio as pf    # gecikmeli içe aktarma: pair_watcher ile döngü olmasın
    now = time.time() if now is None else now
    try:
        have = {r[1] for r in db.execute("PRAGMA table_info(signals)")}      # eski şemada (watcher henüz geçirmediyse) sütun olmayabilir
        sim_expr = "s.sim_status" if "sim_status" in have else "NULL"
        retro_expr = "s.retro_status" if "retro_status" in have else "NULL"
        ver_expr = ("s.sim_version, " if "sim_version" in have else "NULL, ") + ("s.retro_version" if "retro_version" in have else "NULL")
        sell_expr = ("COALESCE(s.sell_state, CASE WHEN a.attempts <= 1 THEN a.sell_state END)" if "sell_state" in have
                     else "CASE WHEN a.attempts <= 1 THEN a.sell_state END")
        rows = db.execute(
            "SELECT s.pair, s.token, s.entry_t, s.entry_liq, s.entry_tok, s.mom, s.fired, s.quote,"
            " p.status, p.decided_at, p.watch_until,"
            " " + sell_expr + ", " + sim_expr + ", s.evaluated_at, " + retro_expr + ", " + ver_expr +
            " FROM signals s JOIN pairs p ON p.pair = s.pair"
            " LEFT JOIN analyses a ON a.token = s.token WHERE s.rule=?",
            (RULE,)).fetchall()
        bnb = [(r[0], r[1]) for r in db.execute("SELECT t, usdt FROM bnb_price WHERE usdt>0 ORDER BY t")]
    except sqlite3.Error:
        return None
    sims: dict[str, int] = {}
    for r in rows:
        if r[6]:
            key = "UNTESTED" if not r[12] else (r[12] if (r[15] or 0) >= SIM_VERSION else "OLD_VERSION")    # eski (tek bloklu) sürümün kaydı güvenilmez
            sims[key] = sims.get(key, 0) + 1
    result: dict[str, Any] = {"rule": RULE, "total": len(rows), "fired": sum(r[6] for r in rows), "holds": {}, "sim": sims,
                              "decision": {"n": DECISION_N, "days": DECISION_DAYS, "max_top_share": 0.30}}
    for hold in HOLD_MIN:
        buckets: dict[int, list[float]] = {1: [], 0: []}
        pending = {1: 0, 0: 0}
        missing = {1: 0, 0: 0}
        pend_pass = {1: 0, 0: 0}      # canlı satış testini geçmiş ama 6/12 saati dolmamış sinyaller (karar grubunun bekleyenleri)
        passed_t: list[float] = []
        passed_nf: list[float] = []   # kontrol: sinyal VERMEYEN, aynı canlı satış testinden geçenler
        clean: list[float] = []    # canlı satış testini VEYA geriye dönük testi geçenler
        passed: list[float] = []   # sinyal verenlerden satış testini geçenler
        sold: list[float] = []   # yalnızca sinyal verenlerden, havuzda gerçek satış görülmüş olanlar
        for pair, _t, entry_t, q, tk, _m, fired, quote, status, decided, watch_until, sell_state, sim, evaluated_at, retro, sim_ver, retro_ver in rows:
            live_pass = sim == "PASS" and (sim_ver or 0) >= SIM_VERSION
            ep = realistic_entry(db, pair, evaluated_at, entry_t)
            if ep is None:
                if live_pass and now <= max(entry_t, evaluated_at or entry_t) + TOLERANCE_SEC:
                    pend_pass[fired] += 1
                if now > max(entry_t, evaluated_at or entry_t) + TOLERANCE_SEC:
                    missing[fired] += 1         # okuma gelmedi ve süre doldu: kalıcı eksik veri (bekleyen değil)
                else:
                    pending[fired] += 1         # sinyalden sonraki ilk fiyat okuması henüz yok
                continue
            entry_t, q, tk = ep
            retro_pass = sim is None and retro == "PASS" and (retro_ver or 0) >= SIM_VERSION
            end = entry_t + hold * 60
            if now < end or watch_until is None or watch_until < end:
                pending[fired] += 1             # ufuk dolmadı veya izleme kapsamıyor: bilinmiyor
                if live_pass:
                    pend_pass[fired] += 1       # canlı testten geçmiş, sonucu henüz bilinmeyen
                continue
            if status == "PULLED" and decided is not None and decided <= end:
                buckets[fired].append(-1.0 - GAS_USDT / SIZE_USDT)   # en kötü durum: çekildi = tamamen kayıp, alım gazı da gitti
                if fired and sell_state == SELLS_OK:
                    sold.append(-1.0 - GAS_USDT / SIZE_USDT)
                if fired and live_pass:
                    passed.append(-1.0 - GAS_USDT / SIZE_USDT)
                    passed_t.append(entry_t)
                if not fired and live_pass:
                    passed_nf.append(-1.0 - GAS_USDT / SIZE_USDT)
                if fired and (live_pass or retro_pass):
                    clean.append(-1.0 - GAS_USDT / SIZE_USDT)
                continue
            size, fx = SIZE_USDT, 1.0
            if quote.lower() == pf.WBNB.lower():
                price = pf._bnb_at(bnb, entry_t)
                price_out = pf._bnb_at(bnb, end)
                if price is None or price_out is None:
                    pending[fired] += 1
                    continue
                size = SIZE_USDT / price
                fx = price_out / price                 # çıkışta WBNB -> USDT kuru (BNB fiyat değişimi)
            elif quote.lower() != pf.USDT.lower():
                continue
            out = _nearest_point(db, pair, end)
            ret = pf.trade(q, tk, out[1], out[2], size) if out else None
            if ret is None:
                pending[fired] += 1
                continue
            ret = (1 + ret) * fx - 1
            ret -= 2 * GAS_USDT / SIZE_USDT      # alım + satım gazı (varsayım)
            buckets[fired].append(ret)
            if fired and sell_state == SELLS_OK:
                sold.append(ret)
            if fired and live_pass:
                passed.append(ret)
                passed_t.append(entry_t)
            if not fired and live_pass:
                passed_nf.append(ret)
            if fired and (live_pass or retro_pass):
                clean.append(ret)
        gp = _group(passed, pend_pass[1])
        gp["days"] = (max(passed_t) - min(passed_t)) / 86400 if passed_t else 0.0
        gc = _group(passed_nf, pend_pass[0])
        gp["control"] = gc                                                         # aynı testten geçen sinyal vermeyenler
        gp["vs_control"] = _diff_ci(passed, passed_nf) if len(passed) >= 5 and len(passed_nf) >= 5 else None
        result["holds"][str(hold)] = {"fired": _group(buckets[1], pending[1]), "not_fired": _group(buckets[0], pending[0]),
                                  "fired_sold": _group(sold, 0),
                                  "fired_pass": gp, "fired_clean": _group(clean, 0)}
        result["holds"][str(hold)]["fired"]["missing"] = missing[1]
        result["holds"][str(hold)]["not_fired"]["missing"] = missing[0]
    return result


def recent(db: sqlite3.Connection, limit: int = 5) -> list[dict[str, Any]]:
    try:
        return [{"token": r[0], "mom": r[1], "entry_t": r[2], "packet_id": r[3]} for r in db.execute(
            "SELECT s.token, s.mom, s.entry_t, a.packet_id FROM signals s LEFT JOIN analyses a ON a.token = s.token"
            " WHERE s.rule=? AND s.fired=1 ORDER BY s.entry_t DESC LIMIT ?", (RULE, limit))]
    except sqlite3.Error:
        return []


def report(db: sqlite3.Connection, now: float | None = None) -> str:
    st = stats(db, now)
    if st is None:
        return "Canlı sinyal: kayıt yok (henüz değerlendirme yapılmadı)."
    lines = [f"Canlı sinyal {st['rule']}: 30 dk sonra fiyat +%{MOM_LO*100:.0f}..+%{MOM_HI*100:.0f} ise sinyal (yalnızca bilgi). "
             f"Değerlendirilen {st['total']}, sinyal veren {st['fired']}.", ""]
    for hold, groups in st["holds"].items():
        for name, label in (("fired", "sinyal veren"), ("fired_sold", "sinyal veren, satış görülmüş"), ("fired_pass", "sinyal veren, canlı satış testini geçen"), ("fired_clean", "sinyal veren, temizlenmiş (eski sinyaller bugünkü testle, yanlılık olabilir)"), ("not_fired", "vermeyen")):
            g = groups[name]
            if not g["n"]:
                lines.append(f"  {int(hold)//60} sa, {label}: ölçülebilen yok (bekleyen {g['pending']})")
                continue
            ci = g.get("ci")
            note = "" if g["enough"] else f"  (örnek az: karar için {DECISION_N} canlı sonuç ve {DECISION_DAYS} gün gerekir)"
            lines.append(f"  {int(hold)//60} sa, {label}: {g['n']} işlem, ortalama %{g['mean']*100:+.0f}"
                         + (f" (aralık %{ci[0]*100:+.0f}..%{ci[1]*100:+.0f})" if ci else "")
                         + f", ortanca %{g['median']*100:+.0f}, kârlı {g['wins']}/{g['n']}, tam kayıp {g['total_loss']}{note}")
    lines += ["", f"Not: yatırım tavsiyesi değil; gas varsayımla (swap başına {GAS_USDT:.2f} USDT) düşüldü, MEV ve satılamama (honeypot) modellenmedi. Çekilen havuz = tamamen kayıp varsayılır."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse
    from contextlib import closing
    from pathlib import Path
    parser = argparse.ArgumentParser(description="Canlı sinyal raporu (salt okunur)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tokenoskobi/watcher"))
    args = parser.parse_args(argv)
    path = Path(args.state_dir).expanduser() / "pairs.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        print(report(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
