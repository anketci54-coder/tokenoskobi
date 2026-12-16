import os
import sqlite3
import stat
import sys
import tempfile
from unittest import mock
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.executor import trade_executor as te
from services.market.sell_sim import SIM_VERSION, WBNB

ME = "0x" + "ab" * 20
TOKEN = "0x" + "11" * 20
TOKEN2 = "0x" + "22" * 20
ONE_BNB = 10 ** 18


def w(n: int) -> str:
    return "0x" + format(n, "x").rjust(64, "0")


class FakeSigner(te.Signer):
    address = ME

    def __init__(self):
        self.signed = []

    def sign(self, tx):
        self.signed.append(tx)
        return "0xraw%d" % len(self.signed)

    def tx_hash(self, raw):
        return "0xh" + raw[2:]


class FakeChain:
    """eth_call/eth_getBalance/... için sahte zincir. send_fail: gönderim istisnası."""

    def __init__(self, balance=int(0.01 * ONE_BNB), expected=1000, held=900, out_bnb=0):
        self.balance, self.expected, self.held, self.out_bnb = balance, expected, held, out_bnb
        self.sent, self.send_fail, self.receipt_status = [], False, "0x1"
        self.receipt_errors = 0          # bu kadar kez geçici ağ hatası (OSError) ver
        self.gas_est, self.gas_price = 100000, 5 * 10 ** 9

    def __call__(self, method, params):
        if method == "eth_getBalance":
            return hex(self.balance)
        if method == "eth_call":
            data = params[0]["data"]
            if data.startswith("0xd06ca61f"):
                return w(self.expected)
            if data.startswith("0x70a08231"):
                return w(self.held)
        if method == "eth_getTransactionCount":
            return "0x5"
        if method == "eth_gasPrice":
            return hex(self.gas_price)
        if method == "eth_estimateGas":
            return hex(self.gas_est)
        if method == "eth_sendRawTransaction":
            if self.send_fail:
                raise RuntimeError("rpc koptu")
            self.sent.append(params[0])
            if self.out_bnb and len(self.sent) % 2 == 0:       # satış işlemi: bakiye artar
                self.balance += self.out_bnb
            return "0xtx%d" % len(self.sent)
        if method == "eth_getTransactionReceipt":
            if self.receipt_errors > 0:
                self.receipt_errors -= 1
                raise OSError("HTTP Error 403: Forbidden")
            if params[0] not in ["0xh" + raw[2:] for raw in self.sent]:
                return None                                                        # hiç yayınlanmamış işlemin makbuzu yok
            return {"status": self.receipt_status, "gasUsed": hex(100000), "effectiveGasPrice": hex(5 * 10 ** 9)}
        raise AssertionError(method)


class TradeExecutorTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.src = sqlite3.connect(":memory:")
        self.src.execute("CREATE TABLE signals(pair TEXT, rule TEXT, token TEXT, fired INTEGER, quote TEXT, sim_status TEXT, sim_version INTEGER,"
                         " sim_at REAL, sim_buy_tax REAL)")
        self.src.execute("CREATE TABLE analyses(token TEXT PRIMARY KEY, risk INTEGER)")
        self.db = sqlite3.connect(":memory:")
        self.msgs = []

    def signal(self, token=TOKEN, sim_at=None, status="PASS", version=SIM_VERSION, fired=1, tax=0.0, risk=30):
        if risk is not None:
            self.src.execute("INSERT OR REPLACE INTO analyses VALUES(?,?)", (token, risk))
        self.src.execute("INSERT INTO signals VALUES(?,?,?,?,?,?,?,?,?)",
                         ("pair" + token[-4:], "MOM30", token, fired, WBNB, status, version, self.now - 60 if sim_at is None else sim_at, tax))
        self.src.commit()

    def ex(self, chain, mode="dry", enabled=True):
        signer = FakeSigner() if mode == "live" else None
        e = te.Executor(chain, self.db, ME, mode, signer, self.msgs.append, lambda: enabled, sleep=lambda s: None)
        return e, signer

    def status(self):
        return [r[0] for r in self.db.execute("SELECT status FROM trades ORDER BY id")]

    # ---- boyut ----
    def test_size_is_quarter_capped_and_reserves_gas(self):
        self.assertEqual(te.trade_size_wei(int(0.0018 * ONE_BNB), 0), int(0.0018 * ONE_BNB * 0.25))
        self.assertEqual(te.trade_size_wei(10 * ONE_BNB, 0), te.MAX_TRADE_WEI)           # mutlak üst sınır
        self.assertEqual(te.trade_size_wei(ONE_BNB, te.MAX_OPEN), 0)                    # dolu
        self.assertEqual(te.trade_size_wei(int(0.0001 * ONE_BNB), 0), 0)                # çok küçük
        self.assertLessEqual(te.trade_size_wei(ONE_BNB, 0), int(ONE_BNB * 0.8))

    # ---- deneme modu ----
    def test_dry_mode_records_but_sends_nothing(self):
        self.signal()
        chain = FakeChain()
        e, _ = self.ex(chain)
        self.assertEqual(e.run_once(self.src, self.now)["buys"], 1)
        self.assertEqual(self.status(), ["DRY_OPEN"])
        self.assertEqual(chain.sent, [])
        e.run_once(self.src, self.now + 10)                                              # aynı sinyal ikinci kez alınmaz
        self.assertEqual(self.status(), ["DRY_OPEN"])

    def test_only_fresh_pass_current_version_fired_signals(self):
        self.signal(TOKEN, sim_at=self.now - 400)                                        # çok eski
        self.signal(TOKEN2, status="NO_SELL")
        self.signal("0x" + "33" * 20, version=SIM_VERSION - 1)
        self.signal("0x" + "44" * 20, fired=0)
        e, _ = self.ex(FakeChain())
        self.assertEqual(e.run_once(self.src, self.now)["buys"], 0)

    def test_dry_sell_after_six_hours_uses_quote(self):
        self.signal()
        chain = FakeChain(expected=int(0.00045 * ONE_BNB))
        e, _ = self.ex(chain)
        e.run_once(self.src, self.now)
        e.run_once(self.src, self.now + te.HOLD_SEC - 1)
        self.assertEqual(self.status(), ["DRY_OPEN"])
        e.run_once(self.src, self.now + te.HOLD_SEC)
        self.assertEqual(self.status(), ["DRY_CLOSED"])

    def test_max_open_respected(self):
        for i in range(6):
            self.signal("0x" + format(i + 1, "x").rjust(2, "0") * 20)
        e, _ = self.ex(FakeChain())
        e.run_once(self.src, self.now)
        self.assertEqual(len(self.status()), te.MAX_OPEN)

    # ---- canlı mod ----
    def test_live_requires_enabled_file(self):
        self.signal()
        chain = FakeChain()
        e, signer = self.ex(chain, "live", enabled=False)
        self.assertEqual(e.run_once(self.src, self.now)["buys"], 0)
        self.assertEqual(chain.sent, [])

    def test_live_buy_then_sell_even_if_disabled_later(self):
        self.signal()
        chain = FakeChain(out_bnb=int(0.0005 * ONE_BNB))
        enabled = {"v": True}
        e = te.Executor(chain, self.db, ME, "live", FakeSigner(), self.msgs.append, lambda: enabled["v"], sleep=lambda s: None)
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["OPEN"])
        self.assertEqual(len(chain.sent), 1)
        enabled["v"] = False                                                              # kapatma: yeni alım durur, satış sürer
        e.run_once(self.src, self.now + te.HOLD_SEC)
        self.assertEqual(self.status(), ["CLOSED"])
        self.assertEqual(len(chain.sent), 3)                                              # alım + onay + satış

    def test_buy_value_is_within_caps(self):
        self.signal()
        chain = FakeChain(balance=int(0.01 * ONE_BNB))
        e, signer = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        tx = e.signer.signed[0]
        self.assertLessEqual(tx["value"], int(0.01 * ONE_BNB * 0.25))
        self.assertEqual(tx["to"], te.ROUTER)

    def test_unknown_buy_halts_new_buys(self):
        self.signal(TOKEN)
        self.signal(TOKEN2)
        chain = FakeChain()
        chain.send_fail = True
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["UNKNOWN"])
        chain.send_fail = False
        e.run_once(self.src, self.now + 5)
        self.assertEqual(self.status(), ["UNKNOWN"])                                      # ikinci token alınmadı
        self.assertTrue(any("belirsiz" in m for m in self.msgs))

    def test_failed_sell_retries_then_gives_up(self):
        self.signal()
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        chain.send_fail = True
        t = self.now + te.HOLD_SEC
        for i in range(5):
            e.run_once(self.src, t + i * (te.SELL_RETRY_SEC + 1))
        self.assertEqual(self.status(), ["SELL_FAILED"])
        self.assertEqual(self.db.execute("SELECT sell_tries FROM trades").fetchone()[0], te.SELL_MAX_TRIES)

    def test_status_file_written_without_key_material(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "status.json"
            e = te.Executor(FakeChain(), self.db, ME, "dry", None, self.msgs.append, lambda: True, sleep=lambda s: None, status_path=path)
            e.run_once(self.src, self.now)
            data = json.loads(path.read_text())
            self.assertEqual((data["mode"], data["address"], data["enabled"]), ("dry", ME, True))
            self.assertEqual(set(data), {"t", "mode", "address", "bnb_wei", "enabled", "quotes"})

    def test_transient_receipt_errors_do_not_fail_the_buy(self):
        self.signal()
        chain = FakeChain()
        chain.receipt_errors = 2
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["OPEN"])

    def test_buy_hash_is_saved_before_sending(self):
        self.signal()
        chain = FakeChain()
        chain.send_fail = True
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["UNKNOWN"])
        self.assertTrue(self.db.execute("SELECT buy_tx FROM trades").fetchone()[0].startswith("0xh"))

    def test_unknown_buy_that_was_mined_is_reconciled_to_open(self):
        self.signal()
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.db.execute("UPDATE trades SET status='UNKNOWN', tokens=NULL, sell_due=NULL")      # belirsiz kalmış gibi
        self.db.commit()
        e.run_once(self.src, self.now + 60)
        self.assertEqual(self.status(), ["OPEN"])
        self.assertEqual(self.db.execute("SELECT tokens FROM trades").fetchone()[0], 900)
        self.assertAlmostEqual(self.db.execute("SELECT sell_due FROM trades").fetchone()[0], self.now + te.HOLD_SEC, places=3)

    def test_huge_token_amount_over_sqlite_int_limit_is_stored_exactly_and_sold(self):
        big = 10 ** 25                                                                      # 2^63 (≈9.2e18) sınırını aşar
        self.signal()
        chain = FakeChain(held=big, expected=big, out_bnb=int(0.0005 * ONE_BNB))
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["OPEN"])
        self.assertEqual(self.db.execute("SELECT tokens_txt FROM trades").fetchone()[0], str(big))
        self.assertEqual(e._open_quotes(), {TOKEN: big})
        e.run_once(self.src, self.now + te.HOLD_SEC + 1)
        self.assertEqual(self.status(), ["CLOSED"])

    def test_stuck_buying_row_with_tx_is_reconciled_to_open(self):
        self.signal()
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.db.execute("UPDATE trades SET status='BUYING', tokens=NULL, tokens_txt=NULL, sell_due=NULL")   # kayıt yazılırken hata olmuş gibi
        self.db.commit()
        e.run_once(self.src, self.now + 60)
        self.assertEqual(self.status(), ["OPEN"])

    def test_unknown_buy_that_reverted_is_marked_failed_and_unblocks(self):
        self.signal()
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.db.execute("UPDATE trades SET status='UNKNOWN'")
        self.db.commit()
        chain.receipt_status = "0x0"
        e.run_once(self.src, self.now + 60)
        self.assertEqual(self.status(), ["BUY_FAILED"])

    def test_sell_with_zero_balance_is_closed_as_already_sold(self):
        self.signal()
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        chain.held = 0
        e.run_once(self.src, self.now + te.HOLD_SEC)
        self.assertEqual(self.status(), ["CLOSED"])
        self.assertEqual(len(chain.sent), 1)                                              # yeni işlem gönderilmedi

    def test_resilient_rpc_retries_transient_errors_rotates_and_stops_on_real_errors(self):
        calls = []

        def call(url, method, params):
            calls.append(url)
            if url == "a":
                raise OSError("HTTP Error 403: Forbidden")
            if method == "bad":
                raise RuntimeError("execution reverted")
            return "ok"
        rpc = te.ResilientRpc(["a", "b"], call, sleep=lambda s: None)
        self.assertEqual(rpc("eth_x", []), "ok")
        self.assertEqual(calls, ["a", "b"])
        with self.assertRaises(RuntimeError):
            rpc("bad", [])
        dead = te.ResilientRpc(["a"], call, rounds=2, sleep=lambda s: None)
        with self.assertRaises(OSError):
            dead("eth_x", [])

    def test_status_file_carries_open_trade_quotes(self):
        import json
        self.signal()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "status.json"
            chain = FakeChain(expected=1000)
            e = te.Executor(chain, self.db, ME, "dry", None, self.msgs.append, lambda: True, sleep=lambda s: None, status_path=path)
            e.run_once(self.src, self.now)
            e.run_once(self.src, self.now + 20)
            self.assertEqual(json.loads(path.read_text())["quotes"], {TOKEN: 1000})

    def test_sell_now_flag_sells_open_trade_early_and_is_removed(self):
        self.signal()
        chain = FakeChain(out_bnb=int(0.0005 * ONE_BNB))
        with tempfile.TemporaryDirectory() as d:
            flag = Path(d) / "SELL_NOW"
            e = te.Executor(chain, self.db, ME, "live", FakeSigner(), self.msgs.append, lambda: True, sleep=lambda s: None, sell_now_path=flag)
            e.run_once(self.src, self.now)
            self.assertEqual(self.status(), ["OPEN"])
            e.run_once(self.src, self.now + 600)                                          # bayrak yok: 6 saat dolmadı, satılmaz
            self.assertEqual(self.status(), ["OPEN"])
            flag.write_text("")
            e.run_once(self.src, self.now + 700)
            self.assertEqual(self.status(), ["CLOSED"])
            self.assertFalse(flag.exists())

    def test_panel_sell_flag_sells_only_that_token_and_is_removed(self):
        self.signal()
        chain = FakeChain(out_bnb=int(0.0005 * ONE_BNB))
        with tempfile.TemporaryDirectory() as d:
            sd = Path(d)
            e = te.Executor(chain, self.db, ME, "live", FakeSigner(), self.msgs.append, lambda: True, sleep=lambda s: None, sell_dir=sd)
            e.run_once(self.src, self.now)
            self.assertEqual(self.status(), ["OPEN"])
            (sd / ("0x" + "9" * 40)).write_text("")                                      # başka token: dokunulmaz, silinir
            e.run_once(self.src, self.now + 100)
            self.assertEqual(self.status(), ["OPEN"])
            (sd / TOKEN.lower()).write_text("")
            e.run_once(self.src, self.now + 200)
            self.assertEqual(self.status(), ["CLOSED"])
            self.assertEqual(list(sd.iterdir()), [])                                      # işlenen bayraklar (bilinmeyen token dahil) silinir

    def test_file_signer_gives_checksummed_to_address(self):
        import sys, types
        seen = []
        acct = types.SimpleNamespace(address=ME, sign_transaction=lambda tx: (seen.append(tx), types.SimpleNamespace(raw_transaction=b"\x01"))[1])
        fake_account = types.ModuleType("eth_account"); fake_account.Account = types.SimpleNamespace(from_key=lambda k: acct)
        fake_utils = types.ModuleType("eth_utils"); fake_utils.to_checksum_address = lambda a: "CHK:" + a
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(sys.modules, {"eth_account": fake_account, "eth_utils": fake_utils}):
            p = Path(d) / "k"; p.write_text("ab" * 32); p.chmod(0o600)
            te.FileSigner(p).sign({"to": TOKEN, "value": 0})
        self.assertEqual(seen[0]["to"], "CHK:" + TOKEN)

    def test_failed_sell_blocks_new_buys(self):
        self.signal(TOKEN)
        self.signal(TOKEN2)
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.db.execute("UPDATE trades SET status='SELL_FAILED'")
        self.db.execute("DELETE FROM trades WHERE token=?", (TOKEN2,))
        self.db.commit()
        e.run_once(self.src, self.now + 5)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM trades WHERE token=?", (TOKEN2,)).fetchone()[0], 0)   # ikinci token alınmadı

    def test_absurd_gas_estimate_is_refused_before_sending_and_does_not_lock(self):
        self.signal()
        chain = FakeChain()
        chain.gas_est = 20_000_000                                                         # gas bombası
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["BUY_FAILED"])
        self.assertEqual(chain.sent, [])                                                   # hiçbir şey gönderilmedi

    def test_absurd_gas_price_is_refused_before_sending(self):
        self.signal()
        chain = FakeChain()
        chain.gas_price = 50 * 10 ** 9
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["BUY_FAILED"])
        self.assertEqual(chain.sent, [])

    def test_prebuy_filter_blocks_and_records_skip(self):
        self.signal(TOKEN)
        self.signal(TOKEN2)
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.prebuy = lambda tk, pr, now: (tk == TOKEN2, "yetersiz satıcı" if tk != TOKEN2 else "ok")
        e.run_once(self.src, self.now)
        rows = dict(self.db.execute("SELECT token, status FROM trades").fetchall())
        self.assertEqual(rows[TOKEN], "SKIPPED")
        self.assertEqual(rows[TOKEN2], "OPEN")
        self.assertIn("süzgeç", self.db.execute("SELECT note FROM trades WHERE token=?", (TOKEN,)).fetchone()[0])
        self.assertEqual(len(chain.sent), 1)                                             # yalnızca geçen token için alım gönderildi

    def test_high_or_missing_risk_score_blocks_buy(self):
        self.signal(TOKEN, risk=75)
        self.signal(TOKEN2, risk=None)
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["SKIPPED", "SKIPPED"])
        self.assertEqual(chain.sent, [])
        notes = [r[0] for r in self.db.execute("SELECT note FROM trades ORDER BY id")]
        self.assertIn("risk puanı 75", notes[0])
        self.assertIn("risk puanı yok", notes[1])

    def test_risk_just_below_limit_passes(self):
        self.signal(TOKEN, risk=69)
        e, _ = self.ex(FakeChain(), "live")
        e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["OPEN"])

    def test_prebuy_error_means_no_buy(self):
        from services.executor import prebuy
        self.signal(TOKEN)
        chain = FakeChain()
        e, _ = self.ex(chain, "live")

        def broken(method, params):
            raise RuntimeError("rpc yok")
        e.prebuy = prebuy.make_prebuy(broken)
        with mock.patch("scripts.engineering.sellability_audit.time.sleep"):
            e.run_once(self.src, self.now)
        self.assertEqual(self.status(), ["SKIPPED"])
        self.assertEqual(chain.sent, [])

    def test_write_off_only_for_sell_failed_and_unblocks_buys(self):
        self.signal(TOKEN)
        chain = FakeChain()
        e, _ = self.ex(chain, "live")
        e.run_once(self.src, self.now)
        self.assertIn("SELL_FAILED", te.write_off(self.db, TOKEN))                       # OPEN iken reddedilir
        self.db.execute("UPDATE trades SET status='SELL_FAILED'")
        self.db.commit()
        self.assertEqual(te.write_off(self.db, TOKEN), "zarar yazıldı")
        self.assertEqual(self.status(), ["WRITTEN_OFF"])
        self.assertEqual(self.db.execute("SELECT out_wei FROM trades").fetchone()[0], 0)
        self.assertEqual(te.write_off(self.db, "0x12"), "geçersiz adres")
        self.signal(TOKEN2)
        e.run_once(self.src, self.now + 5)                                               # artık engel yok
        self.assertEqual(self.db.execute("SELECT status FROM trades WHERE token=?", (TOKEN2,)).fetchone()[0], "OPEN")

    def test_live_needs_signer(self):
        with self.assertRaises(ValueError):
            te.Executor(FakeChain(), self.db, ME, "live", None)

    # ---- anahtar dosyası ----
    def test_key_file_with_loose_permissions_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "key"
            p.write_text("00")
            os.chmod(p, 0o644)
            with self.assertRaises(PermissionError):
                te.FileSigner(p)

    def test_calldata_shapes(self):
        path = [WBNB, TOKEN]
        self.assertTrue(te.buy_data(5, path, ME, 99).startswith("0xb6f9de95"))
        self.assertTrue(te.sell_data(5, 1, path[::-1], ME, 99).startswith("0x791ac947"))
        self.assertEqual(len(te.approve_data(7)), 2 + 8 + 128)


if __name__ == "__main__":
    unittest.main()
