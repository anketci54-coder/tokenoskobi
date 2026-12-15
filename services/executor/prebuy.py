"""Alım öncesi güvenlik süzgeci (zincirden okuma, para göndermez).

Kural: alımdan önceki son 60 dakikada tokenı havuza gerçekten satmış en az MIN_SELLERS bağımsız adres ve en az
MIN_BUYERS alıcı olmalı. Veri alınamazsa alım yapılmaz (belirsiz = güvenli değil).
SINIRLAR: 5 eşiği sonuca bakılarak ayarlanmadı (dört gerçek işlemde 1..24 aynı sonucu verir) ve DOĞRULANMADI.
Yalnızca "kimse satamıyor" türünü yakalar (CFA: 0 satıcı). Cüzdanımızı özel olarak engelleyen tokenlar (领头羊: 25 satıcı)
geçer. Havuza likidite ekleyen sahip de "satıcı" sayılabilir.
"""
from __future__ import annotations

from typing import Any, Callable

MIN_SELLERS = 5
MIN_BUYERS = 1
WINDOW_SEC = 3600


def make_prebuy(rpc: Callable[[str, list[Any]], Any]) -> Callable[[str, str, float], tuple[bool, str]]:
    """rpc: eth_getLogs geniş aralık kabul eden (kamu) uç. Dönen işlev (token, pair, şimdi) -> (geçti mi, not)."""
    from scripts.engineering.sellability_audit import Chain, count_parties

    def check(token: str, pair: str, now: float) -> tuple[bool, str]:
        try:
            logs = Chain(rpc).logs(token, now - WINDOW_SEC, now)
            buyers, sellers = count_parties(logs, pair, token)
        except Exception as exc:                       # noqa: BLE001 - veri yoksa alınmaz
            return False, f"satıcı sayısı alınamadı: {str(exc)[:120]}"
        if sellers < MIN_SELLERS or buyers < MIN_BUYERS:
            return False, f"son 60 dk bağımsız satıcı {sellers} (en az {MIN_SELLERS}), alıcı {buyers} (en az {MIN_BUYERS})"
        return True, f"satıcı {sellers}, alıcı {buyers}"

    return check
