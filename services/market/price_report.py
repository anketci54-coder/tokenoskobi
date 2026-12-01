"""Fiyat raporu: verilmiş kararlardan sonra fiyat ne yaptı? (salt okunur)

Fiyat = havuzdaki para rezervi / token rezervi (watcher her okumada ikisini de kaydeder). Yalnızca oran değişimi
kullanılır, token ondalığı sonucu etkilemez. Kayıt yalnızca bu özellikten SONRA başlayan analizler için vardır.

Yanlılığı önlemek için backtest ile aynı kural: bir analiz o ufukta ölçülebilir sayılması SONUCA bağlı değildir
(izleme penceresi ufku kapsamalı, ufuk geçmiş olmalı). Havuzu çekilen token ayrı sayılır (izleme durur, fiyat yok).
Bu raporda fiyat değişimi "token cüzdana alınsaydı" kâr değildir: vergi, kayma ve çıkış sorunu hesaba katılmaz.
"""
from __future__ import annotations

import argparse
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path

from services.market.backtest_report import outcome_at

HORIZONS_MIN = (60, 360, 1440)
MIN_SAMPLE = 30
TOLERANCE_SEC = 900      # başlangıç ve ufuk noktası hedefe en fazla bu kadar uzak olabilir
UP, DOWN = 0.10, -0.10   # "yükseldi" / "düştü" eşikleri


def _price(liq: float | None, tok: float | None) -> float | None:
    return liq / tok if liq and tok and liq > 0 and tok > 0 else None


def _nearest(points: list[tuple[float, float]], target: float) -> float | None:
    """(t, price) listesinden hedefe en yakın fiyat; tolerans dışıysa None."""
    best = min(points, key=lambda p: abs(p[0] - target), default=None)
    return best[1] if best and abs(best[0] - target) <= TOLERANCE_SEC else None


def change(points: list[tuple[float, float]], analyzed_at: float, horizon_min: int) -> float | None:
    start = _nearest(points, analyzed_at)
    end = _nearest(points, analyzed_at + horizon_min * 60)
    return None if start is None or end is None else end / start - 1


def report(db: sqlite3.Connection, now: float | None = None) -> str:
    now = time.time() if now is None else now
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT a.decision, a.analyzed_at, p.pair, p.status, p.decided_at, p.watch_until FROM analyses a"
            " JOIN pairs p ON p.target = a.token AND p.status IN ('KEPT','PULLED') WHERE a.status='OK'").fetchall()
        series = db.execute("SELECT pair, t, liq, tok FROM liq_series WHERE tok IS NOT NULL ORDER BY t").fetchall()
    except sqlite3.OperationalError:
        return "Fiyat raporu: gerekli tablo ya da fiyat kaydı bulunamadı."
    points: dict[str, list[tuple[float, float]]] = {}
    for r in series:
        if (price := _price(r["liq"], r["tok"])) is not None:
            points.setdefault(r["pair"], []).append((r["t"], price))
    lines = ["Fiyat raporu: karardan sonra fiyat ne yaptı (fiyat = para rezervi / token rezervi)", "",
             f"  fiyat kaydı olan havuz: {len(points)}"]
    for decision in ("ALLOW", "REVIEW", "WAIT", "BLOCK"):
        lines += ["", f"{decision}:"]
        mine = [r for r in rows if r["decision"] == decision and r["pair"] in points]
        if not mine:
            lines.append("  fiyat kaydı olan analiz yok")
            continue
        for horizon in HORIZONS_MIN:
            eligible = [(r, outcome_at(r, horizon, now)) for r in mine]
            # Başlangıç fiyatı olmayan analiz sonuca bakılmadan dışarıda kalır: fiyat kaydı başlamadan önce
            # yapılan analizlerde yalnızca ayakta kalanların sonraki kaydı vardır (çekilenlerinki yoktur), bunları
            # saymak çekilme oranını olduğundan düşük gösterir (hayatta kalma yanlılığı).
            eligible = [(r, o) for r, o in eligible
                        if o is not None and _nearest(points[r["pair"]], r["analyzed_at"]) is not None]
            if not eligible:
                lines.append(f"  {horizon // 60:>2} sa: ölçülebilen yok")
                continue
            pulled = sum(1 for _, o in eligible if o)
            moves = [c for r, o in eligible if not o
                     if (c := change(points[r["pair"]], r["analyzed_at"], horizon)) is not None]
            note = "  (örnek az, yorum yapma)" if len(eligible) < MIN_SAMPLE else ""
            text = (f"  {horizon // 60:>2} sa: {len(eligible)} örnek · havuzu çekilen {pulled} · "
                    f"fiyatı ölçülen {len(moves)}")
            if moves:
                up = sum(1 for c in moves if c >= UP)
                down = sum(1 for c in moves if c <= DOWN)
                text += (f" (ortanca %{100 * statistics.median(moves):+.0f}, yükselen {up}, düşen {down}, "
                         f"yatay {len(moves) - up - down})")
            lines.append(text + note)
    lines += ["", "  Not: havuzu çekilen tokenın fiyatı bu tabloda yok; kâr değil yalnızca fiyat oranı (vergi/kayma yok)."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fiyat raporu (salt okunur)")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/tokenoskobi/watcher"))
    args = parser.parse_args(argv)
    path = Path(args.state_dir).expanduser() / "pairs.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        print(report(db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
