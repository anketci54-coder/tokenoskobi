"""Satış testi: bir tokeni gerçekten alıp satabilir miydik? Zincir durumunu kopyalayarak (eth_simulateV1) "al, sonra hemen sat" simüle edilir.

Gerçek işlem, cüzdan, imza veya anahtar YOK: sahte bir adrese geçici bakiye verilir, hiçbir şey zincire yazılmaz. Yalnızca bilgi.
Ölçüm: alış vergisi (beklenen çıktı ile gelen miktar) ve gidiş-dönüş kayıp (komisyon, fiyat etkisi ve vergiler dahil).
Sınırlar: kontrat simülasyonu fark edip farklı davranabilir; vergiyi sonradan değiştirebilir; beyaz listeli cüzdanlar yalnızca burada farklı görünebilir.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

Rpc = Callable[[str, list[Any]], Any]

ROUTER = "0x10ED43C718714eb63d5aA57B78B54704E256024E"        # PancakeSwap V2
WBNB = "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c"
FAKE = "0x1111111111111111111111111111111111111111"           # yalnızca simülasyonda geçici bakiye verilen adres
AMT_WEI = 20_000_000_000_000_000                              # 0,02 BNB
FAKE_BALANCE = "0x56bc75e2d63100000"                          # 100 BNB (yalnızca simülasyonda)
PASS_MAX_LOSS = 0.30                                          # gidiş-dönüş kayıp bunun altındaysa "geçti"
WINDOW_SEC = 2 * 3600                                         # sinyalden sonra en geç bu kadar içinde denenir
MAX_PER_CYCLE = 4
MAX_TRIES = 3

DECIMALS_CALL = "0x313ce567"
SIM_VERSION = 4                                               # 1 = tek bloklu (PR #71), 2 = iki bloklu ama bozuk ince havuz probu, 3 = prob düzeltildi ama alımdan SONRA okunuyordu, 4 = prob alımdan ÖNCE. Ölçüm mantığı değişince artırılır
PROBE_DIV = 10                                                # fiyat etkisi: 0,02 BNB'lik alım, 0,002 BNB'lik alımın 10 katıyla karşılaştırılır (çok küçük miktar yuvarlamayı bozar)
THIN_IMPACT = 0.10                                            # 0,02 BNB'lik alım fiyatı bundan fazla oynatıyorsa havuz ince sayılır
COLUMNS = (("sim_status", "TEXT"), ("sim_buy_tax", "REAL"), ("sim_rt_loss", "REAL"), ("sim_at", "REAL"), ("sim_tries", "INTEGER DEFAULT 0"), ("sim_decimals", "INTEGER"), ("retro_status", "TEXT"), ("sim_version", "INTEGER"), ("retro_version", "INTEGER"))


def _u(n: int) -> str:
    return format(n, "x").rjust(64, "0")


def _a(addr: str) -> str:
    return addr.lower()[2:].rjust(64, "0")


def _path(path: list[str]) -> str:
    return _u(len(path)) + "".join(_a(p) for p in path)


def _data_buy(path: list[str]) -> str:     # swapExactETHForTokensSupportingFeeOnTransferTokens(0, path, FAKE, deadline)
    return "0xb6f9de95" + _u(0) + _u(0x80) + _a(FAKE) + _u(2 ** 40) + _path(path)


def _data_get_out(amount: int, path: list[str]) -> str:    # getAmountsOut(amount, path)
    return "0xd06ca61f" + _u(amount) + _u(0x40) + _path(path)


def _data_balance(who: str) -> str:
    return "0x70a08231" + _a(who)


def _data_approve() -> str:
    return "0x095ea7b3" + _a(ROUTER) + _u(2 ** 255)


def _data_sell(amount: int, path: list[str]) -> str:       # swapExactTokensForTokensSupportingFeeOnTransferTokens(amount, 0, path, FAKE, deadline)
    return "0x5c11d795" + _u(amount) + _u(0) + _u(0xA0) + _a(FAKE) + _u(2 ** 40) + _path(path)


def _simulate(rpc: Rpc, block: str, blocks: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """Sabit bir blokta, art arda gelen bloklarla simülasyon. İlk bloğa sahte adrese geçici bakiye verilir."""
    states = [{"stateOverrides": {FAKE: {"balance": FAKE_BALANCE}}, "calls": blocks[0]}] + [{"calls": c} for c in blocks[1:]]
    out = rpc("eth_simulateV1", [{"blockStateCalls": states, "validation": False}, block])
    if not isinstance(out, list) or len(out) != len(blocks):
        raise ValueError("unexpected simulation result")
    return [b["calls"] for b in out]


def _ok(call: dict[str, Any]) -> bool:
    return call.get("status") == "0x1"


def _word(call: dict[str, Any]) -> int | None:
    data = (call.get("returnData") or "0x")[2:]
    return int(data[-64:], 16) if len(data) >= 64 else None


def check_token(rpc: Rpc, token: str, quote: str, usdt: str) -> dict[str, Any]:
    """Alım ve satım simülasyonu. status: PASS | NO_BUY | NO_SELL | HIGH_LOSS. RPC hatasında istisna fırlatır.
    Hepsi tek bir sabit blok üzerinde; alım ve satım AYRI bloklarda (bazı tokenlar aynı blokta satışı reddeder ya da tersi)."""
    pre = [WBNB] if quote.lower() == WBNB.lower() else [WBNB, quote]
    if quote.lower() not in (WBNB.lower(), usdt.lower()):
        raise ValueError("unsupported quote")
    buy_path, sell_path = pre + [token], [token] + list(reversed(pre))
    block = rpc("eth_blockNumber", [])
    first = _simulate(rpc, block, [[
        {"from": FAKE, "to": ROUTER, "data": _data_get_out(AMT_WEI, buy_path)},
        {"from": FAKE, "to": ROUTER, "data": _data_get_out(AMT_WEI // PROBE_DIV, buy_path)},     # prob alımdan ÖNCE: alım havuzu değiştirir
        {"from": FAKE, "to": token, "data": _data_balance(FAKE)},
        {"from": FAKE, "to": ROUTER, "value": hex(AMT_WEI), "data": _data_buy(buy_path)},
        {"from": FAKE, "to": token, "data": _data_balance(FAKE)},
        {"from": FAKE, "to": token, "data": DECIMALS_CALL}]])[0]
    decimals = _word(first[5]) if _ok(first[5]) else None
    if decimals is not None and not 0 <= decimals <= 36:
        decimals = None
    if not _ok(first[0]) or not _ok(first[2]) or not _ok(first[3]) or not _ok(first[4]):
        return {"status": "NO_BUY", "buy_tax": None, "rt_loss": None, "decimals": decimals}
    expected, before, after = _word(first[0]), _word(first[2]) or 0, _word(first[4])
    if not after or after <= before or not expected:
        return {"status": "NO_BUY", "buy_tax": None, "rt_loss": None, "decimals": decimals}
    got = after - before
    buy_tax = 1 - got / expected
    small = _word(first[1]) if _ok(first[1]) else None
    impact = (1 - expected / (PROBE_DIV * small)) if small else None       # küçük alıma göre fiyat etkisi: havuz inceliği ölçüsü
    thin = impact is None or impact > THIN_IMPACT or impact < -0.05     # sabit çarpımda etki >= 0 olmalı; negatifse okuma güvenilmez
    buy_block, sell_block = _simulate(rpc, block, [
        [{"from": FAKE, "to": WBNB, "data": _data_balance(FAKE)},
         {"from": FAKE, "to": ROUTER, "value": hex(AMT_WEI), "data": _data_buy(buy_path)},
         {"from": FAKE, "to": token, "data": _data_approve()}],
        [{"from": FAKE, "to": ROUTER, "data": _data_sell(got, sell_path)},
         {"from": FAKE, "to": WBNB, "data": _data_balance(FAKE)}]])
    if not (_ok(buy_block[0]) and _ok(buy_block[1])):
        return {"status": "NO_BUY", "buy_tax": buy_tax, "rt_loss": None, "decimals": decimals}
    approved = _word(buy_block[2])
    if not (_ok(buy_block[2]) and _ok(sell_block[0])) or approved == 0:      # approve false dönerse de satış yok sayılır
        return {"status": "NO_SELL", "buy_tax": buy_tax, "rt_loss": None, "decimals": decimals}
    if not _ok(sell_block[1]):
        raise ValueError("balance read failed")
    start, end = _word(buy_block[0]), _word(sell_block[1])
    if start is None or end is None:
        raise ValueError("no balance reading")
    loss = 1 - (end - start) / AMT_WEI
    status = "THIN_POOL" if thin else "PASS" if loss < PASS_MAX_LOSS else "HIGH_LOSS"    # ince havuzda kendi alımımız vergiyi gizler: PASS verilmez
    return {"status": status, "buy_tax": buy_tax, "rt_loss": loss, "decimals": decimals, "impact": impact}


def ensure_columns(db: sqlite3.Connection) -> None:
    have = {r[1] for r in db.execute("PRAGMA table_info(signals)")}
    for name, kind in COLUMNS:
        if name not in have:
            db.execute(f"ALTER TABLE signals ADD COLUMN {name} {kind}")


def run_pending(db: sqlite3.Connection, rpc: Rpc, usdt: str, now: float | None = None) -> int:
    """Sinyal vermiş ve henüz test edilmemiş tokenları dener (döngü başına en fazla MAX_PER_CYCLE). Hata fırlatmaz; yazılan sonuç sayısını döner."""
    now = time.time() if now is None else now
    try:
        ensure_columns(db)
        rows = db.execute(
            "SELECT pair, token, quote, COALESCE(sim_tries, 0) FROM signals WHERE rule='MOM30' AND sim_status IS NULL AND entry_t > ?"
            " ORDER BY fired DESC, entry_t LIMIT ?", (now - WINDOW_SEC, MAX_PER_CYCLE)).fetchall()
        done = 0
        for pair, token, quote, tries in rows:
            try:
                res = check_token(rpc, token, quote, usdt)
            except Exception:                                   # geçici RPC hatası: sonra yeniden denenir
                tries += 1
                db.execute("UPDATE signals SET sim_tries=?, sim_status=CASE WHEN ?>=? THEN 'ERROR' END, sim_at=CASE WHEN ?>=? THEN ? END,"
                           " sim_version=CASE WHEN ?>=? THEN ? END WHERE pair=? AND rule='MOM30'",
                           (tries, tries, MAX_TRIES, tries, MAX_TRIES, now, tries, MAX_TRIES, SIM_VERSION, pair))
                continue
            db.execute("UPDATE signals SET sim_status=?, sim_buy_tax=?, sim_rt_loss=?, sim_decimals=?, sim_version=?, sim_at=? WHERE pair=? AND rule='MOM30'",
                       (res["status"], res["buy_tax"], res["rt_loss"], res.get("decimals"), SIM_VERSION, now, pair))
            done += 1
        db.commit()
        return done
    except sqlite3.Error:
        return 0


def run_retro(db: sqlite3.Connection, rpc: Rpc, usdt: str, limit: int = 200, now: float | None = None) -> int:
    """Satış testi başlamadan ÖNCE verilmiş sinyaller için BUGÜNKÜ durumla ölçüm (retro_status, canlı sonuçlardan ayrı).
    Dikkat: bugünkü durum o günkü durum olmayabilir (sonradan kilitlenen/çekilen tokenlar, boşalmış havuzlar -> THIN_POOL).
    Canlı pencerede olan sinyaller atlanır; eski sürümle ölçülenler yeniden ölçülür."""
    now = time.time() if now is None else now
    ensure_columns(db)
    rows = db.execute("SELECT pair, token, quote FROM signals WHERE rule='MOM30' AND fired=1 AND sim_status IS NULL AND entry_t <= ?"
                      " AND (retro_status IS NULL OR COALESCE(retro_version, 1) < ?) ORDER BY entry_t LIMIT ?",
                      (now - WINDOW_SEC, SIM_VERSION, limit)).fetchall()
    done = 0
    for pair, token, quote in rows:
        try:
            res = check_token(rpc, token, quote, usdt)
        except Exception:
            continue
        db.execute("UPDATE signals SET retro_status=?, retro_version=?, sim_decimals=COALESCE(sim_decimals, ?) WHERE pair=? AND rule='MOM30'",
                   (res["status"], SIM_VERSION, res.get("decimals"), pair))
        done += 1
    db.commit()
    return done


def main() -> int:
    import sys
    from services.market import tokenoskobi_product_slice_02_server as market
    from services.market.pair_watcher import USDT, pick_public_rpc
    if "--retro" not in sys.argv:
        print("kullanım: python3 -m services.market.sell_sim --retro   (eski sinyalleri bugünkü durumla bir kez test eder)")
        return 2
    path = Path(os.environ.get("TOKENOSKOBI_DB", "/root/.local/state/tokenoskobi/watcher/pairs.sqlite"))
    db = sqlite3.connect(path)
    url = pick_public_rpc(market.CFG["rpc"], market.rpc)
    n = run_retro(db, lambda method, params: market.rpc(url, method, params), USDT)
    print(f"{n} eski sinyal test edildi")
    for row in db.execute("SELECT retro_status, COUNT(*) FROM signals WHERE fired=1 AND retro_status IS NOT NULL GROUP BY 1"):
        print(row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
