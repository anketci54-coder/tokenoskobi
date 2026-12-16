"""Küçük tutarlı gerçek işlem yürütücüsü (İSTEĞE BAĞLI, VARSAYILAN KAPALI).

Analiz servislerinden AYRI çalışır: sinyal veritabanını yalnızca OKUR, kendi veritabanına yazar, anahtarı kendi dosyasından okur.
Üç kilit: (1) varsayılan mod "dry" (hiçbir şey göndermez, yalnızca "şunu alacaktım" diye kaydeder), (2) canlı mod için hem
TOKENOSKOBI_EXEC_MODE=live hem de ENABLED dosyası gerekir (dosya silinirse yeni alım durur), (3) sert üst sınırlar.
Sınırlar bakiyeye orantılı: işlem başına bakiyenin %10'u, %20'si işlem ücreti için ayrı kalır, en çok 4 açık işlem, işlem başına en çok 0,02 BNB.
Strateji değişmez: yalnızca satış testini geçmiş (PASS) MOM30 sinyali, test sonucundan sonra en geç 5 dakika içinde alınır, 6 saat sonra satılır.
Bilmediğimiz bir durumda (gönderildi mi belli değil) yeni alım durur ve kullanıcıya haber verilir; kendi kendine tahmin etmez.
"""
from __future__ import annotations

import json
import re
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from services.market.sell_sim import ROUTER, SIM_VERSION, WBNB, _a, _path, _u

Rpc = Callable[[str, list[Any]], Any]
CHAIN_ID = 56
SLOT_FRACTION = 0.10               # işlem başına bakiyenin onda biri (kullanıcı kararı, 16 Aralık: bakiyenin 1/10 ile en çok 4 açık işlem)
GAS_RESERVE_FRACTION = 0.20        # bakiyenin bu kadarına hiç dokunulmaz (işlem ücreti)
MAX_OPEN = 4
HOLD_SEC = 6 * 3600                # kural: alımdan 6 saat sonra sat
MAX_DELAY_SEC = 300                # kural: satış testi sonucundan sonra en geç 5 dakika içinde al
MAX_TRADE_WEI = 20_000_000_000_000_000   # işlem başına mutlak üst sınır: 0,02 BNB (satış testindeki miktar)
MIN_TRADE_WEI = 100_000_000_000_000      # bundan küçük işlem yapılmaz (0,0001 BNB)
BUY_SLIPPAGE = 0.10                # alım için, bilinen alış vergisinin üstüne izin verilen fark
GAS_MARGIN = 1.3
RECEIPT_WAIT_SEC = 90
SELL_RETRY_SEC = 300
SELL_MAX_TRIES = 3
STATE_DIR = Path(os.environ.get("TOKENOSKOBI_EXEC_DIR", "/root/.local/state/tokenoskobi/executor"))
SCHEMA = ("CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT UNIQUE, pair TEXT, quote TEXT, status TEXT,"
          " dry INTEGER, signal_sim_at REAL, buy_t REAL, buy_wei INTEGER, buy_tx TEXT, tokens INTEGER, buy_fee_wei INTEGER, sell_due REAL,"
          " sell_t REAL, sell_tx TEXT, out_wei INTEGER, sell_fee_wei INTEGER, sell_tries INTEGER DEFAULT 0, note TEXT, tokens_txt TEXT)")
RISK_MAX = 70                  # panel risk puanı bu değer ve üstündeyse alınmaz (süzgeç sürüm 2; eşik sonuca bakılarak seçilmedi)
BLOCKING = ("BUYING", "UNKNOWN", "SELL_FAILED")   # bunlar varken yeni alım yapılmaz (kural: satış yapılamazsa yeni alım yapılmaz)
MAX_GAS_PRICE = 8 * 10 ** 9        # wei: bundan pahalı gas fiyatında işlem imzalanmaz (BSC normalde 1 gwei civarı)
MAX_GAS_BUY, MAX_GAS_APPROVE, MAX_GAS_SELL = 450_000, 100_000, 500_000   # eth_estimateGas bunu aşarsa işlem imzalanmaz (gas bombası koruması)


class NotSent(RuntimeError):
    """İşlem imzalanmadan ve gönderilmeden reddedildi (örn. gas sınırı): durum belirsiz değil, yeni alımı kilitlemez."""


class Signer:
    """Sahte imzalayıcıların uyacağı arayüz: address özelliği ve sign(tx) -> ham işlem (hex)."""
    address: str

    def sign(self, tx: dict[str, Any]) -> str:
        raise NotImplementedError

    def tx_hash(self, raw: str) -> str:
        raise NotImplementedError


class FileSigner(Signer):
    """Anahtarı yalnızca sahibinin okuyabildiği (izin 600 veya daha sıkı) bir dosyadan okur. Anahtar hiçbir yere yazılmaz."""

    def __init__(self, path: str | Path) -> None:
        p = Path(path)
        if p.stat().st_mode & 0o077:
            raise PermissionError("anahtar dosyasının izni gevşek (chmod 600 gerekir)")
        from eth_account import Account                    # yalnızca canlı modda gerekir
        self._account = Account.from_key(p.read_text().strip())
        self.address = self._account.address

    def sign(self, tx: dict[str, Any]) -> str:
        from eth_utils import to_checksum_address          # eth_account küçük harfli "to" adresini reddeder (token adresleri veritabanında küçük harfli)
        raw = self._account.sign_transaction({**tx, "to": to_checksum_address(tx["to"])}).raw_transaction
        return "0x" + bytes(raw).hex()

    def tx_hash(self, raw: str) -> str:
        from eth_utils import keccak
        return "0x" + keccak(bytes.fromhex(raw[2:])).hex()


class ResilientRpc:
    """Birden çok herkese açık RPC arasında dener. Geçici ağ hataları (403, zaman aşımı, bağlantı) yeniden denenir ve sıradaki
    sağlayıcıya geçilir; sağlayıcının verdiği kesin hata (örn. işlem geri alındı) yeniden denenmez."""

    def __init__(self, urls: list[str], call: Callable[[str, str, list[Any]], Any], rounds: int = 3, sleep: Callable[[float], None] = time.sleep) -> None:
        self.urls, self.call, self.rounds, self.sleep = list(urls), call, rounds, sleep

    def __call__(self, method: str, params: list[Any]) -> Any:
        last: Exception | None = None
        for attempt in range(self.rounds):
            for url in self.urls:
                try:
                    return self.call(url, method, params)
                except RuntimeError:
                    raise                                  # sağlayıcı kesin hata verdi (revert vb.): tekrar denemek anlamsız
                except (OSError, ValueError) as exc:       # HTTPError/URLError/zaman aşımı OSError'ın alt sınıfıdır
                    last = exc
            self.sleep(1.0 + attempt)
        raise last if last else RuntimeError("rpc")


def buy_data(min_out: int, path: list[str], to: str, deadline: int) -> str:     # swapExactETHForTokensSupportingFeeOnTransferTokens
    return "0xb6f9de95" + _u(min_out) + _u(0x80) + _a(to) + _u(deadline) + _path(path)


def sell_data(amount: int, min_out: int, path: list[str], to: str, deadline: int) -> str:   # swapExactTokensForETHSupportingFeeOnTransferTokens
    return "0x791ac947" + _u(amount) + _u(min_out) + _u(0xA0) + _a(to) + _u(deadline) + _path(path)


def approve_data(amount: int) -> str:
    return "0x095ea7b3" + _a(ROUTER) + _u(amount)


def trade_size_wei(balance_wei: int, open_count: int) -> int:
    """İşlem miktarı (wei); 0 ise alım yapılmaz."""
    if open_count >= MAX_OPEN:
        return 0
    size = min(int(balance_wei * SLOT_FRACTION), int(balance_wei * (1 - GAS_RESERVE_FRACTION)), MAX_TRADE_WEI)
    return size if size >= MIN_TRADE_WEI else 0


def _word(hexstr: str, index: int = -1) -> int:
    body = hexstr[2:]
    words = [body[i:i + 64] for i in range(0, len(body), 64)]
    return int(words[index], 16)


def telegram_notify(text: str) -> None:
    """Telegram ayarı yoksa sessizce hiçbir şey yapmaz. Anahtar ortam değişkenlerinden okunur, kodda yoktur."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=15).read()
    except Exception:
        pass


class Executor:
    def __init__(self, rpc: Rpc, db: sqlite3.Connection, address: str, mode: str = "dry", signer: Signer | None = None,
                 notify: Callable[[str], None] = lambda text: None, enabled: Callable[[], bool] = lambda: False,
                 sleep: Callable[[float], None] = time.sleep, status_path: Path | None = None, sell_now_path: Path | None = None, sell_dir: Path | None = None,
                 prebuy: Callable[[str, str, float], tuple[bool, str]] | None = None) -> None:
        if mode not in ("dry", "live"):
            raise ValueError("mode")
        if mode == "live" and signer is None:
            raise ValueError("canlı mod için imzalayıcı gerekir")
        self.rpc, self.db, self.address, self.mode, self.signer = rpc, db, address, mode, signer
        self.notify, self.enabled, self.sleep = notify, enabled, sleep
        self.status_path, self.sell_now_path, self.sell_dir = status_path, sell_now_path, sell_dir
        self.prebuy = prebuy                         # alım öncesi süzgeç: (token, pair, şimdi) -> (geçti mi, not); None = süzgeç yok (yalnızca testler)
        self.db.execute(SCHEMA)
        if "tokens_txt" not in {r[1] for r in self.db.execute("PRAGMA table_info(trades)").fetchall()}:
            self.db.execute("ALTER TABLE trades ADD COLUMN tokens_txt TEXT")      # eski veritabanı: büyük token miktarı metin olarak saklanır
        self.db.commit()

    @staticmethod
    def _amt(n: int) -> tuple[int | None, str]:
        """Token miktarı 18 basamaklı tokenlarda SQLite INTEGER sınırını (2^63) aşabilir: tam değer her zaman metin olarak da saklanır."""
        return (n if n < 2 ** 63 else None), str(n)

    # ---- okuma yardımcıları ----
    def _balance(self) -> int:
        return int(self.rpc("eth_getBalance", [self.address, "latest"]), 16)

    def _token_balance(self, token: str) -> int:
        return _word(self.rpc("eth_call", [{"to": token, "data": "0x70a08231" + _a(self.address)}, "latest"]))

    def _quote(self, amount: int, path: list[str]) -> int:
        data = "0xd06ca61f" + _u(amount) + _u(0x40) + _path(path)
        return _word(self.rpc("eth_call", [{"to": ROUTER, "data": data}, "latest"]))

    @staticmethod
    def _paths(token: str, quote: str) -> tuple[list[str], list[str]]:
        pre = [WBNB] if quote.lower() == WBNB.lower() else [WBNB, quote]
        return pre + [token], [token] + list(reversed(pre))

    # ---- zincire yazma (yalnızca canlı) ----
    def _send(self, to: str, data: str, value: int = 0, on_hash: Callable[[str], None] | None = None, max_gas: int = MAX_GAS_SELL) -> tuple[str, dict[str, Any]]:
        price = int(self.rpc("eth_gasPrice", []), 16)
        if price > MAX_GAS_PRICE:
            raise NotSent(f"gas fiyatı çok yüksek: {price / 1e9:.1f} gwei")
        tx = {"to": to, "value": value, "data": data, "chainId": CHAIN_ID,
              "nonce": int(self.rpc("eth_getTransactionCount", [self.address, "pending"]), 16),
              "gasPrice": price}
        est = int(self.rpc("eth_estimateGas", [{"from": self.address, "to": to, "value": hex(value), "data": data}]), 16)
        if est > max_gas:
            raise NotSent(f"gas tahmini çok yüksek: {est} > {max_gas}")
        tx["gas"] = int(est * GAS_MARGIN)
        raw = self.signer.sign(tx)                                 # type: ignore[union-attr]
        txh = self.signer.tx_hash(raw)                             # type: ignore[union-attr]
        if on_hash:
            on_hash(txh)                                           # göndermeden ÖNCE kaydedilir: sonradan ne olursa olsun işlem numarası elde
        try:
            self.rpc("eth_sendRawTransaction", [raw])
        except RuntimeError as exc:
            if "already known" not in str(exc) and "known transaction" not in str(exc):
                raise
        for _ in range(RECEIPT_WAIT_SEC // 3):
            try:
                rec = self.rpc("eth_getTransactionReceipt", [txh])
            except (OSError, ValueError):
                rec = None                                         # geçici ağ hatası: beklemeye devam
            if rec:
                if int(rec.get("status", "0x0"), 16) != 1:
                    raise RuntimeError(f"işlem başarısız: {txh}")
                return txh, rec
            self.sleep(3)
        raise TimeoutError(f"işlem onayı gelmedi: {txh}")

    @staticmethod
    def _fee(rec: dict[str, Any]) -> int:
        return int(rec.get("gasUsed", "0x0"), 16) * int(rec.get("effectiveGasPrice", "0x0"), 16)

    # ---- sinyal -> alım ----
    def _candidates(self, src: sqlite3.Connection, now: float) -> list[tuple]:
        return src.execute(
            "SELECT pair, token, quote, sim_at, COALESCE(sim_buy_tax, 0) FROM signals WHERE rule='MOM30' AND fired=1 AND sim_status='PASS'"
            " AND sim_version>=? AND sim_at>=? ORDER BY sim_at", (SIM_VERSION, now - MAX_DELAY_SEC)).fetchall()

    @staticmethod
    def _risk(src: sqlite3.Connection, token: str) -> int | None:
        try:
            row = src.execute("SELECT risk FROM analyses WHERE token=?", (token,)).fetchone()
        except sqlite3.Error:
            return None
        return None if not row or row[0] is None else int(row[0])

    def buys(self, src: sqlite3.Connection, now: float) -> int:
        if self.mode == "live" and not self.enabled():
            return 0
        if self.db.execute(f"SELECT 1 FROM trades WHERE status IN ({','.join('?' * len(BLOCKING))}) LIMIT 1", BLOCKING).fetchone():
            return 0
        done = 0
        for pair, token, quote, sim_at, tax in self._candidates(src, now):
            if self.db.execute("SELECT 1 FROM trades WHERE token=?", (token,)).fetchone():
                continue
            open_count = self.db.execute("SELECT COUNT(*) FROM trades WHERE status IN ('OPEN','DRY_OPEN','SELLING','SELL_FAILED')").fetchone()[0]
            size = trade_size_wei(self._balance(), open_count)
            if not size:
                return done
            buy_path, _ = self._paths(token, quote)
            try:
                expected = self._quote(size, buy_path)
            except Exception as exc:
                self._record_skip(pair, token, quote, sim_at, f"fiyat alınamadı: {exc}")
                continue
            if expected <= 0:
                self._record_skip(pair, token, quote, sim_at, "fiyat sıfır")
                continue
            risk = self._risk(src, token)
            if risk is None or risk >= RISK_MAX:
                why = "risk puanı yok" if risk is None else f"risk puanı {risk} (en çok {RISK_MAX - 1})"
                self._record_skip(pair, token, quote, sim_at, "süzgeç: " + why)
                self.notify(f"Alım yapılmadı (risk): {token}. {why}")
                continue
            if self.prebuy is not None:
                ok, why = self.prebuy(token, pair, now)
                if not ok:
                    self._record_skip(pair, token, quote, sim_at, "süzgeç: " + why)
                    self.notify(f"Alım yapılmadı (süzgeç): {token}. {why[:120]}")
                    continue
            min_out = int(expected * (1 - min(max(tax, 0.0), 0.5) - BUY_SLIPPAGE))
            if self.mode == "dry":
                self.db.execute("INSERT INTO trades(token,pair,quote,status,dry,signal_sim_at,buy_t,buy_wei,tokens,sell_due) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                (token, pair, quote, "DRY_OPEN", 1, sim_at, now, size, int(expected * (1 - min(max(tax, 0.0), 0.5))), now + HOLD_SEC))
                self.db.commit()
                self.notify(f"[DENEME] Alacaktım: {token} | {size / 1e18:.5f} BNB | 6 saat sonra satış")
                done += 1
                continue
            cur = self.db.execute("INSERT INTO trades(token,pair,quote,status,dry,signal_sim_at,buy_t,buy_wei) VALUES(?,?,?,?,?,?,?,?)",
                                  (token, pair, quote, "BUYING", 0, sim_at, now, size))
            self.db.commit()
            row_id = cur.lastrowid
            try:
                def keep(h: str, row_id: int = row_id) -> None:
                    self.db.execute("UPDATE trades SET buy_tx=? WHERE id=?", (h, row_id))
                    self.db.commit()
                txh, rec = self._send(ROUTER, buy_data(min_out, buy_path, self.address, int(now) + 600), size, keep, MAX_GAS_BUY)
            except NotSent as exc:                       # imzalanmadan reddedildi: para gitmedi, belirsizlik yok
                self.db.execute("UPDATE trades SET status='BUY_FAILED', note=? WHERE id=?", (str(exc)[:300], row_id))
                self.db.commit()
                self.notify(f"Alım yapılmadı (gönderilmedi): {token}. {str(exc)[:120]}")
                continue
            except Exception as exc:
                # gönderilip gönderilmediği belli değil: tahmin edilmez, yeni alım durur
                self.db.execute("UPDATE trades SET status='UNKNOWN', note=? WHERE id=?", (str(exc)[:300], row_id))
                self.db.commit()
                self.notify(f"[DİKKAT] Alım durumu belirsiz: {token}. Yeni alım durduruldu, elle kontrol edin. {str(exc)[:120]}")
                return done
            held = self._token_balance(token)
            self.db.execute("UPDATE trades SET status='OPEN', buy_tx=?, tokens=?, tokens_txt=?, buy_fee_wei=?, sell_due=? WHERE id=?",
                            (txh, *self._amt(held), self._fee(rec), now + HOLD_SEC, row_id))
            self.db.commit()
            self.notify(f"Alındı: {token} | {size / 1e18:.5f} BNB | 6 saat sonra satılacak | {txh}")
            done += 1
        return done

    # ---- belirsiz alımı zincirden doğrula ----
    def reconcile(self, now: float) -> int:
        """İşlem numarası kayıtlı ama durumu belirsiz alımları zincirdeki makbuza göre düzeltir (yeni alım kilidi de böylece açılır)."""
        fixed = 0
        for row_id, token, tx, buy_t in self.db.execute("SELECT id, token, buy_tx, buy_t FROM trades WHERE status IN ('UNKNOWN','BUYING') AND buy_tx IS NOT NULL").fetchall():
            try:
                rec = self.rpc("eth_getTransactionReceipt", [tx])
            except Exception:
                continue
            if not rec:
                continue
            if int(rec.get("status", "0x0"), 16) == 1:
                self.db.execute("UPDATE trades SET status='OPEN', tokens=?, tokens_txt=?, buy_fee_wei=?, sell_due=?, note=? WHERE id=?",
                                (*self._amt(self._token_balance(token)), self._fee(rec), (buy_t or now) + HOLD_SEC, "zincirden doğrulandı", row_id))
                self.notify(f"Belirsiz alım zincirden doğrulandı: {token} | 6 saat sonra satılacak")
            else:
                self.db.execute("UPDATE trades SET status='BUY_FAILED', buy_fee_wei=?, note=? WHERE id=?", (self._fee(rec), "alım zincirde geri alındı", row_id))
                self.notify(f"Alım zincirde geri alınmış, token alınmadı: {token}")
            self.db.commit()
            fixed += 1
        return fixed

    # ---- 6 saat sonra satış ----
    def sells(self, now: float, force: bool = False, only: frozenset[str] = frozenset()) -> int:
        done = 0
        rows = self.db.execute("SELECT id, token, quote, COALESCE(tokens_txt, CAST(tokens AS TEXT)), status, sell_tries, buy_wei FROM trades WHERE status IN ('OPEN','DRY_OPEN','SELL_FAILED')"
                               " AND (sell_due<=? OR ?)", (now, 1 if force else 0)).fetchall()
        if only:                                                              # panelden tek tek "SAT" denen işlemler: vadesini beklemeden satılır
            seen = {r[0] for r in rows}
            rows += [r for r in self.db.execute("SELECT id, token, quote, COALESCE(tokens_txt, CAST(tokens AS TEXT)), status, sell_tries, buy_wei FROM trades WHERE status IN ('OPEN','DRY_OPEN','SELL_FAILED')").fetchall()
                     if r[0] not in seen and r[1].lower() in only]
        for row_id, token, quote, tokens, status, tries, buy_wei in rows:
            manual = force or token.lower() in only
            _, sell_path = self._paths(token, quote)
            if status == "DRY_OPEN":
                try:
                    out = self._quote(int(tokens), sell_path)
                except Exception:
                    out = 0
                self.db.execute("UPDATE trades SET status='DRY_CLOSED', sell_t=?, out_wei=? WHERE id=?", (now, out, row_id))
                self.db.commit()
                self.notify(f"[DENEME] Satacaktım: {token} | {buy_wei / 1e18:.5f} -> {out / 1e18:.5f} BNB ({(out / buy_wei - 1) * 100:+.1f}%)")
                done += 1
                continue
            if status == "SELL_FAILED" and tries >= SELL_MAX_TRIES and not manual:
                continue
            try:
                held = self._token_balance(token)
                if held == 0:                                       # önceki bir deneme aslında satmış (onay makbuzu gelmeden hata verilmiş olabilir)
                    self.db.execute("UPDATE trades SET status='CLOSED', sell_t=?, note=? WHERE id=?", (now, "satış gerçekleşmiş görünüyor (tutar doğrulanamadı)", row_id))
                    self.db.commit()
                    self.notify(f"Satılmış görünüyor: {token} (tutar doğrulanamadı, elle bakın)")
                    done += 1
                    continue
                before = self._balance()
                _, arec = self._send(token, approve_data(held), max_gas=MAX_GAS_APPROVE)
                txh, rec = self._send(ROUTER, sell_data(held, 1, sell_path, self.address, int(now) + 600))
                fee = self._fee(arec) + self._fee(rec)
                out = self._balance() - before + fee
                self.db.execute("UPDATE trades SET status='CLOSED', sell_t=?, sell_tx=?, out_wei=?, sell_fee_wei=? WHERE id=?", (now, txh, out, fee, row_id))
                self.db.commit()
                self.notify(f"Satıldı: {token} | {buy_wei / 1e18:.5f} -> {out / 1e18:.5f} BNB ({(out / buy_wei - 1) * 100:+.1f}%) | ücretler dahil değil")
                done += 1
            except Exception as exc:
                self.db.execute("UPDATE trades SET status='SELL_FAILED', sell_tries=?, sell_due=?, note=? WHERE id=?",
                                (tries + 1, now + SELL_RETRY_SEC, str(exc)[:300], row_id))
                self.db.commit()
                self.notify(f"[DİKKAT] Satış başarısız ({tries + 1}/{SELL_MAX_TRIES}): {token}. {str(exc)[:120]}")
        return done

    def _record_skip(self, pair: str, token: str, quote: str, sim_at: float, note: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO trades(token,pair,quote,status,dry,signal_sim_at,note) VALUES(?,?,?,?,?,?,?)",
                        (token, pair, quote, "SKIPPED", 1 if self.mode == "dry" else 0, sim_at, note[:300]))
        self.db.commit()

    def _open_quotes(self) -> dict[str, int]:
        """Açık işlemlerin şu an satılırsa tahmini BNB karşılığı (havuz fiyatından; satış vergisi ve ücret düşülmemiş). Hata o işlemi atlar."""
        out: dict[str, int] = {}
        for token, quote, tokens in self.db.execute("SELECT token, quote, COALESCE(tokens_txt, CAST(tokens AS TEXT)) FROM trades WHERE status IN ('OPEN','DRY_OPEN')").fetchall():
            try:
                if tokens and int(tokens) > 0:
                    out[token.lower()] = self._quote(int(tokens), self._paths(token, quote)[1])
            except Exception:
                continue
        return out

    def write_status(self, now: float) -> None:
        """Panel için durum dosyası (anahtar içermez): canlı mı, adres, bakiye, yeni alım açık mı. Hata servisi durdurmaz."""
        if self.status_path is None:
            return
        try:
            balance = self._balance()
        except Exception:
            balance = None
        try:
            tmp = self.status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"t": now, "mode": self.mode, "address": self.address, "bnb_wei": balance, "enabled": bool(self.enabled()),
                                       "quotes": self._open_quotes()}))
            tmp.replace(self.status_path)
        except OSError:
            pass

    def _picked_sells(self) -> frozenset[str]:
        """Panelde "SAT"a basılan tokenlar: sell_dir içinde adı 0x… adres olan boş dosyalar."""
        if self.sell_dir is None:
            return frozenset()
        try:
            return frozenset(p.name for p in self.sell_dir.iterdir() if re.fullmatch(r"0x[0-9a-f]{40}", p.name))
        except OSError:
            return frozenset()

    def run_once(self, src: sqlite3.Connection, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        self.reconcile(now)
        force = self.sell_now_path is not None and self.sell_now_path.exists()     # kullanıcı "hemen sat" dedi: tüm açık işlemler 6 saati beklemeden satılır
        picked = self._picked_sells()
        sold = self.sells(now, force, picked)     # önce satışlar: açık işlemler her zaman kapatılabilmeli
        for tok in picked:
            try:
                (self.sell_dir / tok).unlink()                                        # type: ignore[union-attr]
            except OSError:
                pass
        if force:
            try:
                self.sell_now_path.unlink()                                           # type: ignore[union-attr]
            except OSError:
                pass
        bought = self.buys(src, now)
        self.write_status(now)
        return {"buys": bought, "sells": sold}


def write_off(db: sqlite3.Connection, token: str) -> str:
    """Satılamayan (SELL_FAILED) işlemi 'zarar yazıldı' yapar: tam kayıp sayılır, yeni alım engeli kalkar. Yalnızca kullanıcı komutuyla."""
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", token):
        return "geçersiz adres"
    row = db.execute("SELECT id, status FROM trades WHERE lower(token)=?", (token.lower(),)).fetchone()
    if row is None:
        return "bu token için işlem yok"
    if row[1] != "SELL_FAILED":
        return f"durum {row[1]}: yalnızca SELL_FAILED zarar yazılabilir"
    db.execute("UPDATE trades SET status='WRITTEN_OFF', out_wei=0, sell_t=?, note=? WHERE id=?",
               (time.time(), "satılamadı: kullanıcı zarar yazdı", row[0]))
    db.commit()
    return "zarar yazıldı"


def main() -> int:
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--write-off":
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        print(write_off(sqlite3.connect(STATE_DIR / "executor.sqlite"), sys.argv[2]))
        return 0
    from services.market import tokenoskobi_product_slice_02_server as market
    mode = os.environ.get("TOKENOSKOBI_EXEC_MODE", "dry")
    address = os.environ.get("TOKENOSKOBI_EXEC_ADDRESS", "")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    signer = FileSigner(os.environ.get("TOKENOSKOBI_EXEC_KEY_FILE", "/root/.secrets/executor_key")) if mode == "live" else None
    address = signer.address if signer else address
    if not address:
        print("TOKENOSKOBI_EXEC_ADDRESS (herkese açık cüzdan adresi) gerekli", file=sys.stderr)
        return 2
    urls = [u for u in market.CFG["rpc"]]
    if not urls:
        print("RPC listesi boş", file=sys.stderr)
        return 2
    src = sqlite3.connect("file:" + os.environ.get("TOKENOSKOBI_DB", "/root/.local/state/tokenoskobi/watcher/pairs.sqlite") + "?mode=ro", uri=True)
    from services.executor.prebuy import make_prebuy
    log_url = ([u for u in urls if "publicnode" in u] or urls)[0]              # geniş eth_getLogs aralığı kabul eden kamu uç
    ex = Executor(ResilientRpc(urls, market.rpc), sqlite3.connect(STATE_DIR / "executor.sqlite"), address, mode, signer,
                  telegram_notify, lambda: (STATE_DIR / "ENABLED").exists(), status_path=STATE_DIR / "status.json", sell_now_path=STATE_DIR / "SELL_NOW", sell_dir=STATE_DIR / "sell",
                  prebuy=make_prebuy(lambda m, p: market.rpc(log_url, m, p)))
    print(f"yürütücü başladı: mod={mode} adres={address}", flush=True)
    while True:
        try:
            ex.run_once(src)
        except Exception as exc:                       # tek döngü hatası servisi durdurmasın
            print("döngü hatası:", str(exc)[:200], flush=True)
        time.sleep(20)


if __name__ == "__main__":
    raise SystemExit(main())
