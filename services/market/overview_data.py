"""Genel bakış verisi (salt okunur): panelin /api/v1/overview ucu için.

Yalnızca mevcut SQLite dosyalarını salt okunur açar; hiçbir şey yazmaz, hiçbir şeyi başlatmaz/durdurmaz.
Her blok bağımsızdır: bir tablo yoksa o blok `None` olur ve sayfa "veri yok" der, tahmin edilmez.
"Taze/eski" yalnızca son etkinlik zamanına bakar; servisin çalıştığının KANITI değil, işaretidir.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from services.market import factor_report, paper_portfolio, paper_report, signal_log, virtual_wallet
from services.market.backtest_report import HORIZONS_MIN as BT_HORIZONS, MIN_SAMPLE, outcome_at
from services.market.outcome_tracker import CRASH_PCT, HORIZONS_MIN as OT_HORIZONS, MAX_DELAY_SEC, PULLED_PCT
from services.market.pair_watcher import survival_table, wilson

# (anahtar, ad, tablo, sütun, taze sayılma süresi sn)
ACTIVITY = (
    ("watcher", "Göz · yeni çift gördü", "pairs", "seen_at", 900),
    ("series", "Likidite kaydı", "liq_series", "t", 900),
    ("analyzer", "Beyin · son analiz", "analyses", "analyzed_at", 6 * 3600),
    ("outcomes", "Hafıza · son ölçüm", "outcome_points", "measured_at", 6 * 3600),
)
NEWS_FRESH_SEC = 1800
DECISIONS = ("ALLOW", "REVIEW", "WAIT", "BLOCK")


def _open(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def _has(db: sqlite3.Connection, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _state(age: float | None, fresh: float) -> str:
    return "yok" if age is None else ("taze" if age <= fresh else "eski")


def _activity(db: sqlite3.Connection, news: sqlite3.Connection | None, now: float) -> list[dict[str, Any]]:
    items = []
    for key, label, table, column, fresh in ACTIVITY:
        last = db.execute(f"SELECT MAX({column}) FROM {table}").fetchone()[0] if _has(db, table) else None
        age = None if last is None else max(0.0, now - last)
        items.append({"key": key, "label": label, "age_sec": age, "fresh_sec": fresh, "state": _state(age, fresh)})
    last = None
    if news is not None and _has(news, "news_collector_runs"):
        last = news.execute("SELECT MAX(run_at) FROM news_collector_runs").fetchone()[0]
    age = None if last is None else max(0.0, now - last)
    items.append({"key": "news", "label": "Kulak · haber turu", "age_sec": age, "fresh_sec": NEWS_FRESH_SEC,
                  "state": _state(age, NEWS_FRESH_SEC)})
    return items


def _rate(events: int, n: int) -> dict[str, Any]:
    low, high = wilson(events, n) if n else (None, None)
    return {"n": n, "events": events, "low": low, "high": high, "enough": n >= MIN_SAMPLE}


def _outcomes(db: sqlite3.Connection) -> list[dict[str, Any]] | None:
    if not (_has(db, "outcomes") and _has(db, "outcome_points")):
        return None
    rows = db.execute(
        "SELECT o.decision, p.horizon, p.price_change_pct AS price, p.liq_change_pct AS liq FROM outcome_points p"
        " JOIN outcomes o ON o.token=p.token AND o.analyzed_at=p.analyzed_at"
        " WHERE p.status='MEASURED' AND p.measured_at - p.due_at <= ?", (MAX_DELAY_SEC,)).fetchall()
    out = []
    for decision in DECISIONS:
        for horizon in OT_HORIZONS:
            sample = [r for r in rows if r["decision"] == decision and r["horizon"] == horizon]
            out.append({"decision": decision, "horizon": horizon,
                        "pulled": _rate(sum(1 for r in sample if r["liq"] <= PULLED_PCT), len(sample)),
                        "crashed": sum(1 for r in sample if r["price"] <= CRASH_PCT)})
    return out


def _backtest(db: sqlite3.Connection, now: float) -> list[dict[str, Any]] | None:
    if not (_has(db, "analyses") and _has(db, "pairs")):
        return None
    rows = db.execute(
        "SELECT a.decision, a.analyzed_at, p.status, p.decided_at, p.watch_until FROM analyses a"
        " JOIN pairs p ON p.target = a.token AND p.status IN ('KEPT','PULLED') WHERE a.status='OK'").fetchall()
    out = []
    for decision in DECISIONS:
        for horizon in BT_HORIZONS:
            known = [o for o in (outcome_at(r, horizon, now) for r in rows if r["decision"] == decision)
                     if o is not None]
            out.append({"decision": decision, "horizon": horizon, "pulled": _rate(sum(known), len(known))})
    return out


def _paper(db: sqlite3.Connection, now: float) -> list[dict[str, Any]] | None:
    data = paper_report.stats(db, now)
    if data is None:
        return None
    keep = ("decision", "horizon", "n", "pulled", "enough", "worst", "best")
    return [{k: x[k] for k in keep} for x in data if x["n"]]


PACKET_ID = re.compile(r"^[a-f0-9]{64}$")


def _clean(value: Any, limit: int) -> str | None:
    """Token adı/sembolü dışarıdan gelir (sahte olabilir): yalnızca düz yazı, kontrol karakteri yok, kısaltılmış."""
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if ch.isprintable()).strip()
    return text[:limit] or None


def _token_label(packets_dir: Path | None, packet_id: Any) -> dict[str, str | None]:
    """Analiz paketinden sembol/ad okur (yalnızca okuma). Her hatada boş döner."""
    empty: dict[str, str | None] = {"symbol": None, "name": None}
    if packets_dir is None or not isinstance(packet_id, str) or not PACKET_ID.fullmatch(packet_id):
        return empty
    try:
        analysis = (json.loads((packets_dir / f"{packet_id}.json").read_text(encoding="utf-8")) or {}).get("analysis") or {}
        meta = (analysis.get("contract") or {}).get("metadata") or {}
        tok = (analysis.get("market") or {}).get("token") or {}
        return {"symbol": _clean(meta.get("symbol") or tok.get("symbol"), 24),
                "name": _clean(meta.get("name") or tok.get("name"), 48)}
    except (OSError, ValueError, AttributeError, TypeError):
        return empty


def _signals(db: sqlite3.Connection, now: float, packets_dir: Path | None) -> dict[str, Any] | None:
    """Canlı sinyal (MOM30) ileri testi; tablo yoksa None."""
    try:
        st = signal_log.stats(db, now)
        if st is None:
            return None
        st["min_sample"] = signal_log.MIN_SAMPLE
        st["recent"] = [{"token": r["token"], "mom": r["mom"], "entry_t": r["entry_t"],
                         **_token_label(packets_dir, r["packet_id"])} for r in signal_log.recent(db)]
        return st
    except (sqlite3.Error, ArithmeticError, ValueError):
        return None


def _wallet(db: sqlite3.Connection, now: float, packets_dir: Path | None = None) -> dict[str, Any] | None:
    """Sanal cüzdan ileri testi; tablo yoksa None."""
    try:
        w = virtual_wallet.simulate(db, now)
        if w is None:
            return None
        for pos in w["positions"]:
            row = db.execute("SELECT packet_id FROM analyses WHERE token = ?", (pos["token"],)).fetchone()
            pos.update(_token_label(packets_dir, row[0] if row else None))
        return w
    except (sqlite3.Error, ArithmeticError, ValueError):
        return None


def _real(state_dir: Path, db: sqlite3.Connection, now: float, wallet: dict[str, Any] | None, packets_dir: Path | None) -> dict[str, Any] | None:
    """Gerçek işlem yürütücüsünün durumu ve işlemleri (yalnızca okunur; anahtar ve cüzdan bağlantısı yok). Yürütücü hiç çalışmadıysa None."""
    ex_dir = state_dir.parent / "executor"
    ex = _open(ex_dir / "executor.sqlite")
    if ex is None:
        return None
    try:
        try:
            st = json.loads((ex_dir / "status.json").read_text())
        except (OSError, ValueError):
            st = {}
        quotes = st.get("quotes") if isinstance(st.get("quotes"), dict) else {}
        sim = {p["token"]: p["pnl"] / p["size"] for p in (wallet or {}).get("positions", []) if p.get("pnl") is not None and p.get("size")}
        if not _has(ex, "trades"):
            return None
        trades, totals = [], {"closed": 0, "wins": 0, "net_wei": 0, "open": 0, "problem": 0, "skipped": 0}
        for r in ex.execute("SELECT * FROM trades ORDER BY id DESC"):
            fees = (r["buy_fee_wei"] or 0) + (r["sell_fee_wei"] or 0)
            net = (r["out_wei"] - r["buy_wei"] - fees) if r["status"] in ("CLOSED", "DRY_CLOSED", "WRITTEN_OFF") and r["out_wei"] is not None and r["buy_wei"] else None
            if r["status"] in ("CLOSED", "DRY_CLOSED", "WRITTEN_OFF"):
                totals["closed"] += 1
                totals["wins"] += 1 if net is not None and net > 0 else 0
                totals["net_wei"] += net or 0
            elif r["status"] in ("OPEN", "DRY_OPEN", "SELLING", "SELL_FAILED", "BUYING"):
                totals["open"] += 1
            if r["status"] in ("UNKNOWN", "SELL_FAILED"):
                totals["problem"] += 1
            if r["status"] == "SKIPPED":
                totals["skipped"] += 1
            if len(trades) < 20 and r["status"] != "SKIPPED":
                row = db.execute("SELECT packet_id FROM analyses WHERE token = ?", (r["token"],)).fetchone()
                trades.append({"token": r["token"], "status": r["status"], "dry": bool(r["dry"]), "buy_t": r["buy_t"], "sell_due": r["sell_due"], "sell_t": r["sell_t"],
                               "buy_bnb": (r["buy_wei"] or 0) / 1e18, "out_bnb": None if r["out_wei"] is None else r["out_wei"] / 1e18,
                               "fee_bnb": fees / 1e18,
                               "now_bnb": None if r["token"].lower() not in quotes or r["status"] not in ("OPEN", "DRY_OPEN") else quotes[r["token"].lower()] / 1e18,
                               "now_pct": None if r["token"].lower() not in quotes or r["status"] not in ("OPEN", "DRY_OPEN") or not r["buy_wei"] else 100 * (quotes[r["token"].lower()] / r["buy_wei"] - 1), "net_pct": None if net is None else 100 * net / r["buy_wei"],
                               "sim_pct": None if r["token"] not in sim else 100 * sim[r["token"]], "note": (r["note"] or "")[:120],
                               **_token_label(packets_dir, row[0] if row else None)})
        age = None if not st.get("t") else max(0.0, now - st["t"])
        return {"mode": st.get("mode"), "address": st.get("address"), "bnb": None if st.get("bnb_wei") is None else st["bnb_wei"] / 1e18,
                "enabled": st.get("enabled"), "age": age, "alive": age is not None and age < 120,
                "trades": trades, "totals": {**{k: v for k, v in totals.items() if k != "net_wei"}, "net_bnb": totals["net_wei"] / 1e18}}
    except sqlite3.Error:
        return None
    finally:
        ex.close()


def _portfolio(db: sqlite3.Connection, now: float) -> list[dict[str, Any]] | None:
    out = []
    for decision in paper_portfolio.STRATEGIES:
        worst = paper_portfolio.simulate(db, decision, "worst", now)
        best = paper_portfolio.simulate(db, decision, "best", now)
        if worst is None or best is None:
            return None
        out.append({"decision": decision, "role": paper_portfolio.ROLES[decision], "start_cash": worst["start_cash"], "size": worst["size"],
                    "hold_min": worst["hold_min"], "trades": worst["trades"], "closed": worst["closed"],
                    "open": worst["open"], "skipped_cash": worst["skipped_cash"], "first_trade": worst["first_trade"],
                    "worst": {k: worst[k] for k in ("equity", "pnl_pct", "wins", "max_drawdown_pct")},
                    "best": {k: best[k] for k in ("equity", "pnl_pct", "wins", "max_drawdown_pct")}})
    return out


def _factors(db: sqlite3.Connection, now: float) -> dict[str, Any] | None:
    return factor_report.table(db, now)


_CACHE: dict[Any, tuple[float, dict[str, Any]]] = {}
_LOCKS: dict[Any, threading.Lock] = {}
_USED: dict[Any, float] = {}
CACHE_TTL_SEC = 60.0          # panel her istekte 157 bin satırı yeniden taramasın (tek hesap ~5 sn CPU)
STALE_MAX_SEC = 600.0         # bundan eskiyse beklenir; daha yeniyse eski veri hemen verilir, yenisi arka planda hazırlanır
KEEP_WARM_SEC = 50.0          # panel açıkken önbellek arka planda bu aralıkla yenilenir: kullanıcı hiç beklemesin


def _refresh(key: Any, state_dir: Path, news_path: Path | None, packets_dir: Path | None) -> None:
    lock = _LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        return                                      # zaten biri yeniliyor
    try:
        t = time.time()
        _CACHE[key] = (t, _snapshot(state_dir, news_path, t, packets_dir))
    except Exception:
        pass                                        # eski veri kalır, sonraki turda yeniden denenir
    finally:
        lock.release()


def _keep_warm(key: Any, state_dir: Path, news_path: Path | None, packets_dir: Path | None) -> None:
    while time.time() - _USED.get(key, 0) < STALE_MAX_SEC:      # son 10 dakikada kullanıldıysa sürdür
        time.sleep(KEEP_WARM_SEC)
        _refresh(key, state_dir, news_path, packets_dir)
    _USED.pop(key, None)


def snapshot(state_dir: Path, news_path: Path | None = None, now: float | None = None,
             packets_dir: Path | None = None) -> dict[str, Any]:
    if now is not None:
        return _snapshot(state_dir, news_path, now, packets_dir)
    key = (str(state_dir), str(news_path), str(packets_dir))
    t = time.time()
    first_use = key not in _USED
    _USED[key] = t
    hit = _CACHE.get(key)
    if hit and t - hit[0] < STALE_MAX_SEC:
        if t - hit[0] >= CACHE_TTL_SEC:
            threading.Thread(target=_refresh, args=(key, state_dir, news_path, packets_dir), daemon=True).start()
        if first_use:
            threading.Thread(target=_keep_warm, args=(key, state_dir, news_path, packets_dir), daemon=True).start()
        return hit[1]
    out = _snapshot(state_dir, news_path, t, packets_dir)
    _CACHE[key] = (t, out)
    if first_use:
        threading.Thread(target=_keep_warm, args=(key, state_dir, news_path, packets_dir), daemon=True).start()
    return out


def _snapshot(state_dir: Path, news_path: Path | None, now: float, packets_dir: Path | None) -> dict[str, Any]:
    db = _open(state_dir / "pairs.sqlite")
    if db is None:
        return {"available": False, "generated_at": now}
    news = _open(news_path) if news_path else None
    try:
        decisions = {d: 0 for d in DECISIONS}
        recent: list[dict[str, Any]] = []
        if _has(db, "analyses"):
            for row in db.execute("SELECT decision, COUNT(*) AS n FROM analyses WHERE status='OK' GROUP BY decision"):
                if row["decision"] in decisions:
                    decisions[row["decision"]] = row["n"]
            for row in db.execute("SELECT token, decision, risk, warnings, analyzed_at, packet_id FROM analyses"
                                  " WHERE status='OK' ORDER BY analyzed_at DESC LIMIT 10"):
                try:
                    warnings = [str(w) for w in json.loads(row["warnings"] or "[]")][:6]
                except ValueError:
                    warnings = []
                recent.append({"token": row["token"], "decision": row["decision"], "risk": row["risk"],
                               "warnings": warnings, "analyzed_at": row["analyzed_at"],
                               **_token_label(packets_dir, row["packet_id"])})
        survival = None
        if _has(db, "pairs"):
            survival = [{"horizon": r["horizon"], **_rate(r["pulled"], r["n"])}
                        for r in survival_table(SimpleNamespace(db=db), now)]
        wallet = _wallet(db, now, packets_dir)
        return {"available": True, "generated_at": now, "activity": _activity(db, news, now),
                "decisions": decisions, "survival": survival, "outcomes": _outcomes(db),
                "backtest": _backtest(db, now), "paper": _paper(db, now), "portfolio": _portfolio(db, now), "factors": _factors(db, now), "signals": _signals(db, now, packets_dir), "wallet": wallet, "real": _real(state_dir, db, now, wallet, packets_dir),
                "recent": recent, "min_sample": MIN_SAMPLE}
    finally:
        db.close()
        if news is not None:
            news.close()


def request_sell(state_dir: Path, token: str) -> tuple[int, dict[str, Any]]:
    """Panelden "SAT": açık bir gerçek işlem için yürütücüye işaret dosyası bırakır (satışı yürütücü yapar; burada anahtar/cüzdan yok)."""
    import re
    if not isinstance(token, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", token):
        return 400, {"error": "INVALID_TOKEN"}
    token = token.lower()
    ex_dir = state_dir.parent / "executor"
    ex = _open(ex_dir / "executor.sqlite")
    if ex is None:
        return 404, {"error": "NO_EXECUTOR"}
    try:
        row = ex.execute("SELECT status FROM trades WHERE lower(token)=?", (token,)).fetchone()
    finally:
        ex.close()
    if row is None or row[0] not in ("OPEN", "DRY_OPEN", "SELL_FAILED"):
        return 409, {"error": "NOT_SELLABLE", "status": row[0] if row else None}
    try:
        (ex_dir / "sell").mkdir(exist_ok=True)
        (ex_dir / "sell" / token).write_text("")
    except OSError as exc:
        return 500, {"error": "WRITE_FAILED", "detail": type(exc).__name__}
    return 200, {"ok": True}
