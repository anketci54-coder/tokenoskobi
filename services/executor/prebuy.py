"""Alım öncesi güvenlik süzgeci (zincirden okuma, para göndermez).

Kural: alımdan önceki son 60 dakikada tokenı havuza gerçekten satmış en az MIN_SELLERS bağımsız adres ve en az
MIN_BUYERS alıcı olmalı. Veri alınamazsa alım yapılmaz (belirsiz = güvenli değil).
Kayıtlar SONDAN başlayarak küçük parçalarla taranır ve eşik sağlanınca durulur: çok işlem gören tokenların büyük cevapları
(2 MB sınırı) süzgeci bozmaz, hızlı da olur.
SINIRLAR: 5 eşiği sonuca bakılarak ayarlanmadı ve DOĞRULANMADI. Yalnızca "kimse satamıyor" türünü yakalar (CFA: 0 satıcı).
Cüzdanımızı özel olarak engelleyen tokenlar (领头羊: 23 satıcı) geçer. Havuza likidite ekleyen sahip de "satıcı" sayılabilir.
"""
from __future__ import annotations

from typing import Any, Callable

MIN_SELLERS = 5
MIN_BUYERS = 1
WINDOW_SEC = 3600
STEP_BLOCKS = 200


def make_prebuy(rpc: Callable[[str, list[Any]], Any]) -> Callable[[str, str, float], tuple[bool, str]]:
    """rpc: eth_getLogs geniş aralık kabul eden (kamu) uç. Dönen işlev (token, pair, şimdi) -> (geçti mi, not)."""
    from scripts.engineering.sellability_audit import Chain, party_sets

    def check(token: str, pair: str, now: float) -> tuple[bool, str]:
        buyers: set[str] = set()
        sellers: set[str] = set()
        try:
            chain = Chain(rpc)
            first, end = chain.block_at(now - WINDOW_SEC), chain.block_at(now)
            while end >= first and not (len(sellers) >= MIN_SELLERS and len(buyers) >= MIN_BUYERS):
                start = max(first, end - STEP_BLOCKS + 1)
                b, s = party_sets(chain._range(token, start, end), pair, token)
                buyers |= b
                sellers |= s
                end = start - 1
        except Exception as exc:                       # noqa: BLE001 - eşik sağlanmadan veri kesilirse alınmaz
            if not (len(sellers) >= MIN_SELLERS and len(buyers) >= MIN_BUYERS):
                return False, f"satıcı sayısı alınamadı: {str(exc)[:120]}"
        if len(sellers) < MIN_SELLERS or len(buyers) < MIN_BUYERS:
            return False, f"son 60 dk bağımsız satıcı {len(sellers)} (en az {MIN_SELLERS}), alıcı {len(buyers)} (en az {MIN_BUYERS})"
        return True, f"satıcı {len(sellers)}+, alıcı {len(buyers)}+"

    return check
