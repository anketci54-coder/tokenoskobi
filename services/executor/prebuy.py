"""Alım öncesi güvenlik süzgeci (zincirden okuma, para göndermez).

Kural: alımdan önceki son 60 dakikada tokenı havuza gerçekten satmış en az MIN_SELLERS bağımsız adres ve en az
MIN_BUYERS alıcı olmalı. Veri alınamazsa alım yapılmaz (belirsiz = güvenli değil).
Kayıtlar SONDAN başlayarak küçük parçalarla taranır ve eşik sağlanınca durulur: çok işlem gören tokenların büyük cevapları
(2 MB sınırı) süzgeci bozmaz, hızlı da olur.
SÜZGEÇ SÜRÜMÜ 2: sayım geçtikten sonra son alıcılardan en fazla 3 gerçek adresin (kontrat değil, bakiyesi var) onay + satış işlemi
eth_simulateV1 ile bu adreslerden denenir. Denenen herhangi biri başarısızsa ya da en az 2 adres denenemezse alım yapılmaz.
Bu test "herkes satabiliyor mu"yu ölçer; yalnızca bizim cüzdanı hedefleyen kilitleri (örn. 属猪币: kontrat bizden çıkan transferi
"Token is frozen" ile reddetti) YAKALAMAYABİLİR. Eşikler (3 adres, en az 2, gas<=500k) sonuca bakılarak ayarlanmadı.
SINIRLAR: 5 eşiği sonuca bakılarak ayarlanmadı ve DOĞRULANMADI. Yalnızca "kimse satamıyor" türünü yakalar (CFA: 0 satıcı).
Cüzdanımızı özel olarak engelleyen tokenlar (领头羊: 23 satıcı) geçer. Havuza likidite ekleyen sahip de "satıcı" sayılabilir.
"""
from __future__ import annotations

from typing import Any, Callable

MIN_SELLERS = 5
MIN_BUYERS = 1
WINDOW_SEC = 3600
STEP_BLOCKS = 200
FILTER_VERSION = 2
CANDIDATES = 8                                          # satış denemesi için taranacak en az alıcı adayı
TEST_HOLDERS = 3
MIN_TESTED = 2
MAX_SELL_GAS = 500_000
ROUTER = "0x10ED43C718714eb63d5aA57B78B54704E256024E"
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"


def _pad(x: str) -> str:
    return x.lower().replace("0x", "").rjust(64, "0")


def holder_sell_check(rpc: Callable[[str, list[Any]], Any], token: str, candidates: list[str]) -> tuple[bool, str]:
    """Aday alıcılardan en fazla TEST_HOLDERS gerçek adresin bakiyesini onay + satış olarak simüle eder (para gitmez)."""
    tested = 0
    for h in candidates:
        if tested >= TEST_HOLDERS:
            break
        if rpc("eth_getCode", [h, "latest"]) != "0x":
            continue                                                                       # kontrat adresi: gerçek alıcı sayılmaz
        bal = int(rpc("eth_call", [{"to": token, "data": "0x70a08231" + _pad(h)}, "latest"]), 16)
        if bal == 0:
            continue
        approve = {"from": h, "to": token, "gas": "0xf4240", "data": "0x095ea7b3" + _pad(ROUTER) + "f" * 64}
        swap = {"from": h, "to": ROUTER, "gas": "0x1e8480", "data": "0x791ac947" + _pad(hex(bal)) + _pad("0") + _pad("a0") + _pad(h)
                + _pad(hex(2 ** 40)) + _pad("2") + _pad(token) + _pad(WBNB)}
        res = rpc("eth_simulateV1", [{"blockStateCalls": [{"calls": [approve, swap]}], "validation": False}, "latest"])
        calls = res[0]["calls"]
        tested += 1
        if calls[0].get("status") != "0x1" or calls[1].get("status") != "0x1":
            why = str(calls[1].get("error") or calls[0].get("error") or "")[:80]
            return False, f"gerçek alıcı {h[:10]} satamadı: {why}"
        if int(calls[1].get("gasUsed", "0x0"), 16) > MAX_SELL_GAS:
            return False, f"gerçek alıcı {h[:10]} satışı çok gaz harcıyor"
    if tested < MIN_TESTED:
        return False, f"satış testi için yeterli gerçek alıcı yok ({tested} adres denendi, en az {MIN_TESTED})"
    return True, f"{tested} gerçek alıcı satabildi"


def make_prebuy(rpc: Callable[[str, list[Any]], Any]) -> Callable[[str, str, float], tuple[bool, str]]:
    """rpc: eth_getLogs geniş aralık kabul eden (kamu) uç. Dönen işlev (token, pair, şimdi) -> (geçti mi, not)."""
    from scripts.engineering.sellability_audit import Chain, party_sets

    def check(token: str, pair: str, now: float) -> tuple[bool, str]:
        buyers: set[str] = set()
        sellers: set[str] = set()
        order: list[str] = []                                                                 # en yeni alıcılar önce (sondan taranır)
        try:
            chain = Chain(rpc)
            first, end = chain.block_at(now - WINDOW_SEC), chain.block_at(now)
            while end >= first and not (len(sellers) >= MIN_SELLERS and len(buyers) >= CANDIDATES):
                start = max(first, end - STEP_BLOCKS + 1)
                b, s = party_sets(chain._range(token, start, end), pair, token)
                order += [x for x in b if x not in buyers]
                buyers |= b
                sellers |= s
                end = start - 1
        except Exception as exc:                       # noqa: BLE001 - eşik sağlanmadan veri kesilirse alınmaz
            if not (len(sellers) >= MIN_SELLERS and len(buyers) >= MIN_BUYERS):
                return False, f"satıcı sayısı alınamadı: {str(exc)[:120]}"
        if len(sellers) < MIN_SELLERS or len(buyers) < MIN_BUYERS:
            return False, f"son 60 dk bağımsız satıcı {len(sellers)} (en az {MIN_SELLERS}), alıcı {len(buyers)} (en az {MIN_BUYERS})"
        try:
            ok, why = holder_sell_check(rpc, token, order)
        except Exception as exc:                       # noqa: BLE001 - test yapılamazsa alınmaz
            return False, f"satış testi yapılamadı: {str(exc)[:100]}"
        if not ok:
            return False, why
        return True, f"satıcı {len(sellers)}+, alıcı {len(buyers)}+; {why}"

    return check
