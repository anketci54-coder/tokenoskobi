"""Satılabilirlik denetimi (SALT OKUNUR, hiçbir şey almaz, cüzdana/anahtara dokunmaz).

Soru: Sanal sonuçlarda (signal_log, 6 saat tutma) görünen kâr, satılamayan tokenlarla şişmiş mi?
Yöntem: Her sonuçlanmış sinyalde (sinyal veren ve kontrol grubu, canlı satış testini geçenler), girişten 6 saat sonrasına kadar
zincirde token Transfer kayıtlarına bakılır. Havuza token gönderen (havuz, router, sıfır ve ölü adres hariç) her benzersiz adres
"bağımsız satıcı" sayılır; havuzdan token alan benzersiz adresler "alıcı"dır. Başarısız işlem kayıt bırakmaz, yani kayıt = gerçekten satılabildi.

ÖNCEDEN YAZILMIŞ KURALLAR (sonuçlara bakmadan sabitlendi; değiştirilirse yeni sürüm olarak raporlanır):
  - ANA SINIF: alıcı >= 1 ve bağımsız satıcı == 0  -> "satılamaz sayılır"  -> getiri -1,03 (kodun PULLED varsayımıyla aynı).
  - DUYARLILIK: bağımsız satıcı < 3 de "satılamaz sayılır".
  - Alıcı da satıcı da yok -> "ETKİNLİK YOK": ayrı sayılır, iki hesapta da raporlanır (ana hesapta getirisi olduğu gibi kalır).
  - Zincirden ölçülemeyenler (RPC hatası, eski kayıt yok) ayrı sayılır, sessizce atılmaz; ana hesapta getirisi olduğu gibi kalır.
  - Aynı kural sinyal verenlere ve kontrol grubuna aynen uygulanır.
  - Karar (önceden): düzeltilmiş ortalamanın %95 aralığının alt sınırı > 0 ve medyan > 0 değilse "al-sat botu" hedefi bırakılır.
Sınırlar: bağımsız satıcı yokluğu satılamazlığın kanıtı değil, güçlü bir işaretidir (ilgi olmadığı için de olabilir); beyaz listeli
satıcılar "bağımsız" görünebilir; havuza ek likidite ekleyen sahip satıcı gibi sayılabilir. Bootstrap aralıkları örtüşen pencereleri
bağımsız sayar, bu yüzden olduğundan dar çıkar.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ROUTER = "0x10ed43c718714eb63d5aa57b78b54704e256024e"
ZERO = "0x" + "0" * 40
DEAD = "0x000000000000000000000000000000000000dead"
MIN_SPLIT = 25                      # hata alınca aralık en çok bu kadar bloğa kadar bölünür
CHUNK = 9_999                       # publicnode tek sorguda en çok 10.000 blok kabul eder
HOLD_SEC = 6 * 3600
LOSS = -1.03                        # signal_log.py: çekilen havuz = -1 - GAS_USDT / SIZE_USDT
SELLER_MIN_SENSITIVITY = 3
DB_PATH = "/root/.local/state/tokenoskobi/watcher/pairs.sqlite"
STORE_PATH = "/root/.local/state/tokenoskobi/audit/sellability.json"
FINAL = {"SELLABLE", "UNSELLABLE", "FEW_SELLERS", "NO_ACTIVITY"}
EXPIRE_SEC = 44 * 3600               # ücretsiz RPC ~42 saatlik geçmiş tutar; bundan eski ölçülemez ("EXPIRED")
KEEP = ("cls", "buyers", "sellers", "logs", "error")

Rpc = Callable[[str, list[Any]], Any]


def _addr(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def classify(buyers: int, sellers: int) -> str:
    """Önceden yazılmış sınıflandırma (modül açıklamasına bakın)."""
    if buyers == 0 and sellers == 0:
        return "NO_ACTIVITY"
    if sellers == 0:
        return "UNSELLABLE"
    if sellers < SELLER_MIN_SENSITIVITY:
        return "FEW_SELLERS"
    return "SELLABLE"


def party_sets(logs: list[dict[str, Any]], pair: str, token: str) -> tuple[set[str], set[str]]:
    """(alıcı adresleri, bağımsız satıcı adresleri): havuza token gönderen = satıcı, havuzdan alan = alıcı."""
    skip = {pair.lower(), ROUTER, ZERO, DEAD, token.lower()}
    sellers: set[str] = set()
    buyers: set[str] = set()
    for lg in logs:
        topics = lg.get("topics", [])
        if len(topics) < 3:
            continue
        frm, to = _addr(topics[1]), _addr(topics[2])
        if to == pair.lower() and frm not in skip:
            sellers.add(frm)
        if frm == pair.lower() and to not in skip:
            buyers.add(to)
    return buyers, sellers


def count_parties(logs: list[dict[str, Any]], pair: str, token: str) -> tuple[int, int]:
    """(benzersiz alıcı, benzersiz bağımsız satıcı)."""
    buyers, sellers = party_sets(logs, pair, token)
    return len(buyers), len(sellers)


class Chain:
    """Zaman damgasından blok bulma ve parçalı getLogs (yalnızca okuma)."""

    def __init__(self, rpc: Rpc, sleep: Callable[[float], None] = time.sleep) -> None:
        self.rpc, self.sleep = rpc, sleep
        self._ts: dict[int, int] = {}
        head = int(self._call("eth_blockNumber", []), 16) - 5      # yük dengeleyici arkasındaki başka düğüm henüz en yeni bloğu bilmeyebilir
        t_head = self._block_ts(head)
        t_old = self._block_ts(head - 2000)
        self.head, self.t_head, self.dt = head, t_head, max((t_head - t_old) / 2000, 0.1)

    def _call(self, method: str, params: list[Any]) -> Any:
        last: Exception | None = None
        for attempt in range(3):
            try:
                return self.rpc(method, params)
            except Exception as exc:                      # noqa: BLE001 - ağ/RPC hataları yeniden denenir
                last = exc
                self.sleep(1.0 + attempt)
        raise RuntimeError(str(last)[:120])

    def _block_ts(self, n: int) -> int:
        if n not in self._ts:
            for attempt in range(4):
                blk = self._call("eth_getBlockByNumber", [hex(n), False])
                if blk:
                    self._ts[n] = int(blk["timestamp"], 16)
                    break
                self.sleep(1.0 + attempt)                  # düğüm bloğu henüz bilmiyor (null): biraz bekleyip yeniden dene
            else:
                raise RuntimeError(f"blok bulunamadı: {n}")
        return self._ts[n]

    def block_at(self, ts: float) -> int:
        b = max(self.head - int((self.t_head - ts) / self.dt), 1)
        for _ in range(4):
            b = min(max(b + int((ts - self._block_ts(b)) / self.dt), 1), self.head)
        return b

    def _range(self, token: str, a: int, b: int) -> list[dict[str, Any]]:
        try:
            return self._call("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b), "address": token, "topics": [TRANSFER]}])
        except RuntimeError as exc:
            if b - a >= MIN_SPLIT:      # çok kayıt / yarım kesilen cevap: aralığı ikiye böl
                mid = (a + b) // 2
                return self._range(token, a, mid) + self._range(token, mid + 1, b)
            raise

    def logs(self, token: str, t0: float, t1: float) -> list[dict[str, Any]]:
        a, b = self.block_at(t0), self.block_at(t1)
        out: list[dict[str, Any]] = []
        start = a
        while start <= b:
            end = min(start + CHUNK, b)
            out += self._range(token, start, end)
            start = end + 1
            self.sleep(0.2)
        return out


def load_records(db: sqlite3.Connection, now: float) -> list[dict[str, Any]]:
    """signal_log.stats ile aynı seçim: 6 saatlik tutma, canlı satış testini geçen, sonuçlanmış sinyaller ve getirileri."""
    from services.market import paper_portfolio as pf
    from services.market import signal_log as sl
    from services.market.sell_sim import SIM_VERSION
    rows = db.execute(
        "SELECT s.pair, s.token, s.entry_t, s.fired, s.quote, p.status, p.decided_at, p.watch_until, s.sim_status, s.evaluated_at, s.sim_version"
        " FROM signals s JOIN pairs p ON p.pair = s.pair WHERE s.rule=?", (sl.RULE,)).fetchall()
    bnb = [(r[0], r[1]) for r in db.execute("SELECT t, usdt FROM bnb_price WHERE usdt>0 ORDER BY t")]
    out: list[dict[str, Any]] = []
    for pair, token, entry_t, fired, quote, status, decided, watch_until, sim, evaluated_at, sim_ver in rows:
        if not (sim == "PASS" and (sim_ver or 0) >= SIM_VERSION):
            continue
        ep = sl.realistic_entry(db, pair, evaluated_at, entry_t)
        if ep is None:
            continue
        entry_t, q, tk = ep
        end = entry_t + sl.HOLD_MIN[0] * 60
        if now < end or watch_until is None or watch_until < end:
            continue
        if status == "PULLED" and decided is not None and decided <= end:
            ret: float | None = -1.0 - sl.GAS_USDT / sl.SIZE_USDT
        else:
            size, fx = sl.SIZE_USDT, 1.0
            if quote.lower() == pf.WBNB.lower():
                price, price_out = pf._bnb_at(bnb, entry_t), pf._bnb_at(bnb, end)
                if price is None or price_out is None:
                    continue
                size, fx = sl.SIZE_USDT / price, price_out / price
            elif quote.lower() != pf.USDT.lower():
                continue
            o = sl._nearest_point(db, pair, end)
            r = pf.trade(q, tk, o[1], o[2], size) if o else None
            if r is None:
                continue
            ret = (1 + r) * fx - 1 - 2 * sl.GAS_USDT / sl.SIZE_USDT
        out.append({"pair": pair, "token": token, "fired": int(fired), "entry_t": entry_t, "end": end, "ret": ret})
    return out


def adjust(records: list[dict[str, Any]], strict: bool) -> list[float]:
    """Getirileri kurala göre düzeltir: UNSELLABLE (duyarlılıkta FEW_SELLERS de) -> LOSS. Ölçülemeyen ve etkinliksiz kayıtlar olduğu gibi kalır."""
    bad = {"UNSELLABLE", "FEW_SELLERS"} if strict else {"UNSELLABLE"}
    return [LOSS if r.get("cls") in bad else r["ret"] for r in records]


def summarize(values: list[float]) -> dict[str, Any]:
    from services.market import signal_log as sl
    return sl._group(values, 0)


def measure(records: list[dict[str, Any]], chain: Chain) -> None:
    for r in records:
        try:
            lg = chain.logs(r["token"], r["entry_t"], r["entry_t"] + HOLD_SEC)
            if not lg:      # fiyat transfersiz oynamaz: kayıt yoksa RPC o eski aralığı vermiyordur -> ölçülemedi
                r["cls"], r["error"], r["logs"] = "UNMEASURED", "NO_LOGS", 0
                continue
            r["buyers"], r["sellers"] = count_parties(lg, r["pair"], r["token"])
            r["cls"] = classify(r["buyers"], r["sellers"])
            r["logs"] = len(lg)
        except Exception as exc:                          # noqa: BLE001 - ölçülemeyen ayrı sayılır
            r["cls"], r["error"] = "UNMEASURED", str(exc)[:80]


def merge_store(records: list[dict[str, Any]], store: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """Daha önce kesin ölçülenleri yeniden kullanır; süresi dolanları EXPIRED işaretler; geri kalanı ölçülecek listesi olarak döndürür."""
    todo: list[dict[str, Any]] = []
    for r in records:
        r["key"] = f"{r['pair']}:{int(r['entry_t'])}"
        old = store.get(r["key"])
        if old and old.get("cls") in FINAL:
            r.update({k: old[k] for k in KEEP if k in old})
        elif old and old.get("error") == "EXPIRED":
            r.update({k: old[k] for k in KEEP if k in old})
        elif now - r["entry_t"] > EXPIRE_SEC:
            r["cls"], r["error"] = "UNMEASURED", "EXPIRED"
        else:
            todo.append(r)
    return todo


def report(records: list[dict[str, Any]]) -> dict[str, Any]:
    from services.market import signal_log as sl
    res: dict[str, Any] = {"records": len(records)}
    for name, fired in (("sinyal_veren", 1), ("kontrol", 0)):
        rs = [r for r in records if r["fired"] == fired]
        counts: dict[str, int] = {}
        for r in rs:
            counts[r["cls"]] = counts.get(r["cls"], 0) + 1
        orig = [r["ret"] for r in rs]
        res[name] = {"n": len(rs), "siniflar": counts, "orijinal": summarize(orig),
                     "ana_duzeltme": summarize(adjust(rs, False)), "duyarlilik_duzeltme": summarize(adjust(rs, True))}
    f, c = [r for r in records if r["fired"] == 1], [r for r in records if r["fired"] == 0]
    if len(f) >= 5 and len(c) >= 5:
        res["fark_ana"] = sl._diff_ci(adjust(f, False), adjust(c, False))
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--limit", type=int, default=0, help="denemek için en fazla bu kadar kayıt")
    ap.add_argument("--out", default="", help="ayrıntı JSON dosyası")
    ap.add_argument("--store", default=STORE_PATH, help="kalıcı ölçüm kaydı (günlük çalıştırmada birikir)")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from services.market import signal_log as sl
    from services.market import tokenoskobi_product_slice_02_server as market
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    now = time.time()
    records = load_records(db, now)
    check = sl.stats(db, now)["holds"]["360"]["fired_pass"]
    mine = [r["ret"] for r in records if r["fired"] == 1]
    print(f"KONTROL: panel fired_pass n={check['n']} ort={check['mean']:.6f} | burada n={len(mine)} ort={statistics.fmean(mine):.6f}" if mine else "KONTROL: sinyal veren yok")
    if args.limit:
        records = records[: args.limit]
    urls = [u for u in market.CFG["rpc"] if "publicnode" in u] or list(market.CFG["rpc"])    # yalnızca eski kayıt veren sağlayıcı
    chain = Chain(lambda m, p: market.rpc(urls[0], m, p))
    store: dict[str, Any] = {}
    try:
        store = json.loads(Path(args.store).read_text())
    except (OSError, ValueError):
        pass
    todo = merge_store(records, store, now)
    measure(todo, chain)
    for r in records:
        store[r["key"]] = {k: r[k] for k in KEEP if k in r} | {"fired": r["fired"], "ret": r["ret"], "entry_t": r["entry_t"], "token": r["token"]}
    try:
        Path(args.store).parent.mkdir(parents=True, exist_ok=True)
        Path(args.store).write_text(json.dumps(store, ensure_ascii=False))
    except OSError as exc:
        print("UYARI: kayıt dosyası yazılamadı:", exc, file=sys.stderr)
    print(f"Yeni ölçülen: {len(todo)}, kayıttan alınan/süresi dolan: {len(records) - len(todo)}")
    rep = report(records)
    print(json.dumps(rep, indent=1, ensure_ascii=False, default=str))
    if args.out:
        Path(args.out).write_text(json.dumps(records, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
