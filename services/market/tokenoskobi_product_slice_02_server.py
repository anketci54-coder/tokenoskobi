#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from core.platform.paths import get_root, product_cache_dir
from services.market.config import validate_config
from services.market.overview_data import request_sell, snapshot as overview_snapshot
from services.market.dex_policy import PoolVerifier, pool_is_verified, target_policy
from services.market.request_validation import validate_json_headers, validate_request_headers
from services.market.rpc_choice import pick_public_rpc
from services.market.lp_status import collect_lp, unavailable as lp_unavailable
from services.market.swap_behavior import collect_swap_behavior, unavailable
from services.market.token_controls import collect_controls
ROOT = get_root()
CFG = json.loads((ROOT / "config/product_slice_02_v1.json").read_text(encoding="utf-8"))
if os.getenv("TOKENOSKOBI_PRODUCT_SLICE_02_PORT"):
    CFG = dict(CFG)
    CFG["port"] = int(os.environ["TOKENOSKOBI_PRODUCT_SLICE_02_PORT"])
validate_config(CFG)

ADDR = re.compile(r"^0x[a-fA-F0-9]{40}$")
SEL = {
    "name": "0x06fdde03",
    "symbol": "0x95d89b41",
    "decimals": "0x313ce567",
    "supply": "0x18160ddd",
    "owner": "0x8da5cb5b",
}
DBS = [
    ROOT / "data/tokenoskobi_news.sqlite",
    ROOT / "data/tokenoskobi_clean_v1.sqlite",
    ROOT / "data/tokenoskobi_v1.sqlite",
    ROOT / "data/tokenoskobi.sqlite",
    ROOT / "tokenoskobi.sqlite",
]
TABLES = (
    "news_raw_feed_events",
    "news_token_match_events",
    "news_signal_events",
    "news_score_events_v1",
)

GT_RATE_DIR = product_cache_dir()
GT_LOCK = GT_RATE_DIR / "tokenoskobi_geckoterminal_rate.lock"
GT_STATE = GT_RATE_DIR / "tokenoskobi_geckoterminal_rate.state"
GT_MIN_INTERVAL_SEC = 6.5
GT_MAX_ATTEMPTS = 4
GT_THREAD_LOCK = threading.Lock()


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def num(value: Any) -> float | None:
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def is_geckoterminal(url: str) -> bool:
    return urllib.parse.urlsplit(url).netloc.lower() == "api.geckoterminal.com"


def geckoterminal_slot() -> None:
    GT_RATE_DIR.mkdir(parents=True, exist_ok=True)
    with GT_THREAD_LOCK:
        with GT_LOCK.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            last = 0.0
            try:
                last = float(GT_STATE.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                pass
            delay = GT_MIN_INTERVAL_SEC - (time.time() - last)
            if delay > 0:
                time.sleep(delay)
            stamp = time.time()
            temporary = GT_STATE.with_name(
                f"{GT_STATE.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            temporary.write_text(str(stamp), encoding="utf-8")
            os.replace(temporary, GT_STATE)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def request(url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": "Tokenoskobi-Slice02/2"}
    data = None
    method = "GET"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
        method = "POST"

    gecko = is_geckoterminal(url)
    attempts = GT_MAX_ATTEMPTS if gecko else 1
    for attempt in range(1, attempts + 1):
        if gecko:
            geckoterminal_slot()
        query = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(query, timeout=CFG["timeout_sec"]) as response:
                return json.loads(response.read(2_000_000))
        except urllib.error.HTTPError as exc:
            if not (gecko and exc.code == 429 and attempt < attempts):
                raise
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            try:
                delay = max(GT_MIN_INTERVAL_SEC, float(retry_after))
            except (TypeError, ValueError):
                delay = min(60.0, GT_MIN_INTERVAL_SEC * (2**attempt))
            time.sleep(delay)
    raise RuntimeError("GECKOTERMINAL_RETRY_EXHAUSTED")


def rpc(url: str, method: str, params: list[Any]) -> Any:
    result = request(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if result.get("error"):
        raise RuntimeError(str(result["error"])[:160])
    return result["result"]


def _safe(exc: object) -> str:
    """Hata metnindeki URL'leri (API anahtarı içerebilir) gizler."""
    return re.sub(r"https?://\S+", "[url]", str(exc))


def alchemy() -> str | None:
    path = ROOT / ".secrets/alchemy_bnb.env"
    if path.exists():
        for line in path.read_text(errors="ignore").splitlines():
            if line.startswith("BSC_ALCHEMY_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.getenv("BSC_ALCHEMY_URL")


def providers() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    selected = None
    urls: list[tuple[str, str]] = []
    if alchemy_url := alchemy():
        urls.append(("alchemy", alchemy_url))
    urls += [(f"public_{index + 1}", url) for index, url in enumerate(CFG["rpc"])]

    for name, url in urls:
        started = time.monotonic()
        try:
            chain = int(rpc(url, "eth_chainId", []), 16)
            block = int(rpc(url, "eth_blockNumber", []), 16)
            ok = chain == 56
            row = {
                "name": name,
                "ok": ok,
                "block": block,
                "latency_ms": round((time.monotonic() - started) * 1000, 1),
            }
            if ok and selected is None:
                selected = {"name": name, "url": url, "block": block}
        except Exception as exc:
            row = {"name": name, "ok": False, "error": f"{type(exc).__name__}:{_safe(exc)[:120]}"}
        rows.append(row)

    alchemy_ok = any(row.get("name") == "alchemy" and row.get("ok") for row in rows)
    public_ok = sum(
        1 for row in rows if row.get("name", "").startswith("public_") and row.get("ok")
    )
    return {
        "rows": rows,
        "selected": selected,
        "alchemy_http_ok": alchemy_ok,
        "public_rpc_ok": public_ok,
        "hybrid_ready": bool(alchemy_ok and public_ok),
    }


def text(raw: str | None) -> str | None:
    if not raw or raw == "0x":
        return None
    try:
        data = bytes.fromhex(raw[2:])
    except ValueError:
        return None
    if len(data) == 32:
        return data.rstrip(b"\0").decode(errors="ignore").strip() or None
    if len(data) >= 64:
        try:
            offset = int.from_bytes(data[:32], "big")
            length = int.from_bytes(data[offset : offset + 32], "big")
            return (
                data[offset + 32 : offset + 32 + length]
                .decode(errors="ignore")
                .strip()
                or None
            )
        except Exception:
            return None
    return None


def uint(raw: str | None) -> int | None:
    try:
        return int(raw, 16) if raw and raw != "0x" else None
    except ValueError:
        return None


def address(raw: str | None) -> str | None:
    if not raw or raw == "0x":
        return None
    value = "0x" + raw.replace("0x", "")[-40:].lower()
    return None if value == "0x" + "0" * 40 else value


def contract(token: str, provider_state: dict[str, Any]) -> dict[str, Any]:
    selected = provider_state.get("selected")
    output: dict[str, Any] = {"code_exists": None, "metadata": {}, "errors": []}
    if not selected:
        output["errors"].append("NO_RPC")
        return output

    code = None
    try:
        code = rpc(selected["url"], "eth_getCode", [token, "latest"])
        output["code_exists"] = code not in ("0x", "0x0", "")
    except Exception as exc:
        output["errors"].append("CODE:" + _safe(exc)[:100])

    raw: dict[str, str | None] = {}
    for key, selector in SEL.items():
        try:
            raw[key] = rpc(
                selected["url"], "eth_call", [{"to": token, "data": selector}, "latest"]
            )
        except Exception:
            raw[key] = None

    decimals = uint(raw["decimals"])
    supply = uint(raw["supply"])
    output["metadata"] = {
        "name": text(raw["name"]),
        "symbol": text(raw["symbol"]),
        "decimals": decimals,
        "total_supply": (
            supply / (10**decimals)
            if supply is not None and decimals is not None and 0 <= decimals <= 36
            else None
        ),
        "owner": address(raw["owner"]),
    }
    # Advisory hints only: they never feed decide(). Unknown is reported, not hidden.
    output["controls"] = None
    if output["code_exists"] is True:
        url = selected["url"]
        try:
            output["controls"] = collect_controls(
                code,
                raw["owner"],
                lambda data: rpc(url, "eth_call", [{"to": token, "data": data}, "latest"]),
                lambda addr: rpc(url, "eth_getCode", [addr, "latest"]),
                lambda slot: rpc(url, "eth_getStorageAt", [token, slot, "latest"]),
            )
        except Exception as exc:
            output["errors"].append("CONTROLS:" + f"{type(exc).__name__}:{_safe(exc)[:100]}")
    return output


def relationship_address(item: dict[str, Any], key: str) -> str | None:
    relationship = ((item.get("relationships") or {}).get(key) or {}).get("data") or {}
    identity = str(relationship.get("id") or "").lower()
    if not identity.startswith("bsc_"):
        return None
    candidate = identity[4:]
    return candidate if ADDR.fullmatch(candidate) else None


def oriented_pool(item: dict[str, Any], token: str) -> dict[str, Any]:
    token = token.lower()
    attributes = item.get("attributes") or {}
    base = relationship_address(item, "base_token")
    quote = relationship_address(item, "quote_token")
    side = "base" if token == base else "quote" if token == quote else None

    base_price = num(attributes.get("base_token_price_usd"))
    quote_price = num(attributes.get("quote_token_price_usd"))
    base_change = num((attributes.get("price_change_percentage") or {}).get("h24"))
    target_price = base_price if side == "base" else quote_price if side == "quote" else None
    target_change = base_change
    if side == "quote":
        target_change = (
            (1 / (1 + base_change / 100) - 1) * 100
            if base_change is not None and base_change > -100
            else None
        )

    return {
        "address": str(attributes.get("address") or item.get("id", "").split("_")[-1]).lower(),
        "network": "bsc" if base and quote and (
            not item.get("id") or item["id"].lower() == "bsc_" + str(attributes.get("address") or "").lower()
        ) else None,
        "provider_dex_id": (((item.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id"),
        "name": attributes.get("name"),
        "reserve_usd": num(attributes.get("reserve_in_usd")),
        "price_usd": target_price,
        "base_token_price_usd": base_price,
        "quote_token_price_usd": quote_price,
        "base_token_address": base,
        "quote_token_address": quote,
        "target_token_address": token if side else None,
        "target_side": side,
        "orientation_verified": bool(side),
        "volume_24h_usd": num((attributes.get("volume_usd") or {}).get("h24")),
        "change_24h_pct": target_change,
    }


def market(token: str, provider_state: dict[str, Any] | None = None) -> dict[str, Any]:
    token = token.lower()
    base = "https://api.geckoterminal.com/api/v2"
    output: dict[str, Any] = {
        "available": False,
        "target_token_address": token,
        "target_policy": target_policy(token),
        "token": {},
        "pools": [],
        "selected_pool": None,
        "target_orientation_verified": False,
        "errors": [],
    }

    try:
        attributes = request(f"{base}/networks/bsc/tokens/{token}")["data"]["attributes"]
        output["token"] = {
            "name": attributes.get("name"),
            "symbol": attributes.get("symbol"),
        }
        # The token endpoint aggregates other pools. Only verified selected-pool
        # prices may enter this product's market/technical/observation path.
        output["available"] = True
    except Exception as exc:
        output["errors"].append(f"TOKEN:{type(exc).__name__}:{_safe(exc)[:100]}")

    try:
        rows = [
            oriented_pool(item, token)
            for item in request(
                f"{base}/networks/bsc/tokens/{token}/pools?page=1"
            ).get("data", [])
        ]
        if provider_state is None:
            provider_state = providers()
        verifier = PoolVerifier(rpc, provider_state.get("selected"))
        for row in rows:
            row["provenance"] = verifier.verify(row)
        eligible = [row for row in rows if pool_is_verified(row, token)]
        eligible.sort(key=lambda row: row.get("reserve_usd") or 0, reverse=True)
        rejected = [row for row in rows if not pool_is_verified(row, token)]
        output["pools"] = eligible[:8]
        output["rejected_pools"] = rejected[:20]
        output["rejected_pool_count"] = len(rejected)
        output["selected_pool"] = eligible[0] if eligible else None
        output["target_orientation_verified"] = bool(eligible)
        output["available"] = output["available"] or bool(rows)

        selected = output.get("selected_pool") or {}
        token_row = output.setdefault("token", {})
        if (
            pool_is_verified(selected, token)
            and selected.get("price_usd") is not None
        ):
            token_row["price_usd"] = selected["price_usd"]
            token_row["price_source"] = "VERIFIED_PANCAKESWAP_POOL"

        if not eligible:
            output["errors"].append("NO_VERIFIED_PANCAKESWAP_POOL")
    except Exception as exc:
        output["errors"].append(f"POOLS:{type(exc).__name__}:{_safe(exc)[:100]}")

    return output


def technical_row(
    payload: dict[str, Any], token: str, max_age_sec: float = 120,
) -> tuple[list[float], str]:
    metadata = payload.get("meta") or {}
    base_address = str((metadata.get("base") or {}).get("address") or "").lower()
    quote_address = str((metadata.get("quote") or {}).get("address") or "").lower()
    if token not in {base_address, quote_address}:
        raise ValueError("TARGET_TOKEN_NOT_IN_OHLCV_META")
    side = "base" if token == base_address else "quote"
    rows = payload["data"]["attributes"]["ohlcv_list"]
    closes: list[float] = []
    observed_at = time.time()
    previous_timestamp = None
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            raise ValueError("OHLCV_ROW_INVALID")
        timestamp, close = num(row[0]), num(row[4])
        if timestamp is None or isinstance(row[0], bool) or timestamp <= 0:
            raise ValueError("OHLCV_TIMESTAMP_INVALID")
        if timestamp > observed_at:
            raise ValueError("OHLCV_TIMESTAMP_FUTURE")
        if previous_timestamp is None:
            if observed_at - timestamp > max_age_sec:
                raise ValueError("OHLCV_STALE")
        elif timestamp >= previous_timestamp:
            raise ValueError("OHLCV_TIMESTAMP_ORDER_INVALID")
        if close is None or isinstance(row[4], bool) or close <= 0:
            raise ValueError("OHLCV_PRICE_INVALID")
        previous_timestamp = timestamp
        closes.append(close)
    return list(reversed(closes)), side


def tech(pool: str | None, token: str) -> dict[str, Any]:
    specs = {
        "1m": ("minute", 1),
        "5m": ("minute", 5),
        "15m": ("minute", 15),
        "1h": ("hour", 1),
        "4h": ("hour", 4),
        "1d": ("day", 1),
    }
    token = token.lower()
    if not pool:
        return {
            key: {"status": "VERI_YETERSIZ", "target_token_address": token}
            for key in specs
        }

    output: dict[str, Any] = {}
    base = "https://api.geckoterminal.com/api/v2"
    for key, (timeframe, aggregate) in specs.items():
        try:
            selector = urllib.parse.quote(token, safe="")
            url = (
                f"{base}/networks/bsc/pools/{pool}/ohlcv/{timeframe}"
                f"?aggregate={aggregate}&limit=100&currency=usd&token={selector}"
            )
            period_sec = {"minute": 60, "hour": 3600, "day": 86400}[timeframe] * aggregate
            closes, side = technical_row(request(url), token, max_age_sec=2 * period_sec)
            if len(closes) < 3:
                output[key] = {
                    "status": "VERI_YETERSIZ",
                    "bars": len(closes),
                    "target_token_address": token,
                    "target_side": side,
                }
                continue
            change = (closes[-1] / closes[0] - 1) * 100 if closes[0] else None
            fast = sum(closes[-5:]) / min(5, len(closes))
            slow = sum(closes[-20:]) / min(20, len(closes))
            trend = (
                "UP"
                if fast > slow * 1.002
                else "DOWN"
                if fast < slow * 0.998
                else "FLAT"
            )
            output[key] = {
                "status": "OK",
                "bars": len(closes),
                "last": closes[-1],
                "change_pct": round(change, 4) if change is not None else None,
                "trend": trend,
                "target_token_address": token,
                "target_side": side,
            }
        except Exception as exc:
            output[key] = {
                "status": "VERI_YETERSIZ",
                "error": f"{type(exc).__name__}:{_safe(exc)[:120]}",
                "target_token_address": token,
            }
    return output


def news(token: str, metadata: dict[str, Any]) -> dict[str, Any]:
    terms = {token.lower()}
    terms |= {
        str(metadata.get(key)).strip().lower()
        for key in ("name", "symbol")
        if metadata.get(key) and str(metadata[key]).strip()
    }
    database = next((path for path in DBS if path.exists()), None)
    output: dict[str, Any] = {
        "database": str(database.relative_to(ROOT)) if database else None,
        "fresh": False,
        "matches": [],
        "latest": None,
    }
    if not database:
        return _news_verdict(output)

    try:
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            result = _read_news(connection, terms, output)
            if not result.get("matches") and result.get("fresh") is not True:
                result["scan"] = _scan_state(connection)
                result["scanned_clean"] = result["scan"].get("clean") is True
            return _news_verdict(result)
    except Exception as exc:
        output["error"] = f"{type(exc).__name__}:{_safe(exc)[:120]}"
    return _news_verdict(output)


NEWS_REASONS = (
    "NEWS_DB_MISSING",
    "NEWS_READ_ERROR",
    "NEWS_NO_MATCH",
    "NEWS_NO_PUBLISHED_AT",
    "NEWS_STALE",
)
NEWS_LEGACY_WARNING = "NEWS_STALE_OR_UNAVAILABLE"
NEWS_SCAN_FRESH_SEC = 3600.0


def _scan_state(connection) -> dict[str, Any]:
    """Did the collector recently read enough sources? Only then is "no match" a measurement."""
    try:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                                  " AND name='news_collector_runs'").fetchone():
            return {"clean": False, "why": "NO_COLLECTOR_HEARTBEAT"}
        row = connection.execute("SELECT run_at, sources_ok, min_ok FROM news_collector_runs"
                                 " ORDER BY run_at DESC LIMIT 1").fetchone()
    except Exception:
        return {"clean": False, "why": "HEARTBEAT_UNREADABLE"}
    if not row:
        return {"clean": False, "why": "NO_COLLECTOR_RUN"}
    try:
        run_at, ok, min_ok = float(row[0]), int(row[1]), int(row[2])
    except (TypeError, ValueError):
        return {"clean": False, "why": "HEARTBEAT_INVALID"}
    age = time.time() - run_at
    if not 0 <= age <= NEWS_SCAN_FRESH_SEC:
        return {"clean": False, "why": "SCAN_STALE", "age_sec": round(age, 1)}
    if min_ok < 1 or ok < min_ok:
        return {"clean": False, "why": "TOO_FEW_SOURCES", "sources_ok": ok, "min_ok": min_ok}
    return {"clean": True, "age_sec": round(age, 1), "sources_ok": ok}


def _news_verdict(output: dict[str, Any]) -> dict[str, Any]:
    """Explain why news evidence is missing. Diagnostic only: never changes `fresh`."""
    if output.get("fresh") is True:
        output["reason"] = None
        output["hint"] = None
        return output
    if not output.get("database"):
        reason = "NEWS_DB_MISSING"
        hint = ("Haber veritabanı bulunamadı. Haber toplayıcı bu makinede çalışmamış "
                "olabilir; veritabanı gelene kadar karar VERI_YETERSIZ kalır.")
    elif output.get("error"):
        reason = "NEWS_READ_ERROR"
        hint = ("Haber veritabanı okunamadı. Dosya yolunu ve izinleri kontrol edin; "
                "ayrıntı 'error' alanında.")
    elif output.get("scanned_clean") is True:
        reason = "NEWS_SCANNED_NO_MATCH"
        hint = ("Haber kaynakları son 1 saatte tarandı ve bu token için haber çıkmadı. Bu bir "
                "olumlu kanıt değil, yalnızca 'ölçüldü, haber yok' demektir.")
    elif not output.get("matches"):
        reason = "NEWS_NO_MATCH"
        hint = ("Veritabanı okundu ama bu token için eşleşen haber yok. Bu bir hata "
                "değil; güncel kanıt yok demektir.")
    elif not output.get("latest"):
        reason = "NEWS_NO_PUBLISHED_AT"
        hint = ("Eşleşen kayıt var ama geçerli bir yayın zamanı yok (eksik, saat dilimsiz "
                "ya da gelecekte). Tazelik kanıtlanamadı.")
    else:
        reason = "NEWS_STALE"
        age = output.get("age_sec")
        age_text = f"{age / 3600:.1f} saat" if isinstance(age, (int, float)) else "bilinmiyor"
        hint = (f"En yeni eşleşen haber eski (yaş: {age_text}, eşik: "
                f"{CFG['news_stale_sec']} sn). Daha yeni haber gelince güncellenir.")
    output["reason"] = reason
    output["hint"] = hint
    return output


def _read_news(connection, terms: set[str], output: dict[str, Any]) -> dict[str, Any]:
    """Only a matching record's publication time can establish freshness."""
    latest = 0.0
    observed_at = time.time()
    matchers = [re.compile(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])")
                for term in terms]
    connection.execute("PRAGMA query_only=ON")
    for table in TABLES:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        columns = [
            column[1]
            for column in connection.execute(f'PRAGMA table_info("{table}")')
        ]
        for row in connection.execute(
            f'SELECT * FROM "{table}" ORDER BY rowid DESC LIMIT 100'
        ):
            record = {
                columns[index]: (
                    row[index]
                    if isinstance(row[index], (str, int, float, type(None)))
                    else str(row[index])
                )
                for index in range(len(columns))
            }
            text_values = [value.lower() for value in record.values() if isinstance(value, str)]
            if not any(pattern.search(value) for pattern in matchers for value in text_values):
                continue
            if len(output["matches"]) < 20:
                output["matches"].append({"table": table, "record": record})
            # A fetch/processing timestamp must not refresh an old article.
            value = record.get("published_at_utc") or record.get("published_at")
            if not isinstance(value, str):
                continue
            try:
                published = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if published.tzinfo is None or published.utcoffset() is None:
                    continue
                timestamp = published.timestamp()
            except (ValueError, OverflowError):
                continue
            if latest < timestamp <= observed_at:
                latest = timestamp
                output["latest"] = published.astimezone(timezone.utc).isoformat()
    if latest:
        age = observed_at - latest
        output["age_sec"] = round(age, 1)
        output["fresh"] = 0 <= age <= CFG["news_stale_sec"]
    return output


def ratio_ok(left: float | None, right: float | None, low: float, high: float) -> bool:
    return bool(left is not None and right is not None and left > 0 and right > 0
                and low <= left / right <= high)


TAX_WARN_PCT = 10.0
TAX_BLOCK_PCT = 30.0
LP_BURNED_OK_PCT = 90.0  # share of LP supply at burn addresses that counts as "cannot be pulled"


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def observed_taxes(swap: dict[str, Any]) -> dict[str, float | None]:
    """Highest measured tax per side from observed swaps; None when not measured.

    Only ESTIMATED / DETECTED results count. NOT_DETECTED and UNKNOWN are not
    measurements and never become 0.
    """
    result: dict[str, float | None] = {"buy": None, "sell": None}

    def add(side: str, value: Any) -> None:
        number = num(value)
        if number is not None and (result[side] is None or number > result[side]):
            result[side] = number

    if _dict(swap.get("buy_tax")).get("status") == "ESTIMATED":
        add("buy", swap["buy_tax"].get("median_pct"))
    if _dict(swap.get("sell_tax")).get("status") == "ESTIMATED":
        add("sell", swap["sell_tax"].get("median_pct"))
    if _dict(swap.get("sell_fee_events")).get("status") == "DETECTED":
        add("sell", swap["sell_fee_events"].get("median_pct"))
    return result


def decide(
    contract_state: dict[str, Any],
    market_state: dict[str, Any],
    technical_state: dict[str, Any],
    news_state: dict[str, Any],
    provider_state: dict[str, Any],
    swap_state: dict[str, Any] | None = None,
    lp_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blockers: list[str] = []
    warnings: list[str] = []
    evidence: list[str] = []
    score = 50

    if contract_state.get("code_exists") is False:
        blockers.append("CONTRACT_CODE_MISSING")
        score = 100
    elif contract_state.get("code_exists") is True:
        evidence.append("CONTRACT_CODE_PRESENT")
        score -= 10
    else:
        warnings.append("CONTRACT_CODE_UNVERIFIED")
        score += 20

    selected = market_state.get("selected_pool") or {}
    target = market_state.get("target_token_address") or selected.get("target_token_address")
    provenance_verified = pool_is_verified(selected, target)
    if provenance_verified:
        evidence.append("BSC_PANCAKESWAP_POOL_PROVENANCE_VERIFIED")
    else:
        blockers.append("POOL_PROVENANCE_UNVERIFIED")
        score = 100
    stable_target = target_policy(target)["status"] == "STABLECOIN_TARGET_EXCLUDED"
    if stable_target:
        blockers.append("STABLECOIN_TARGET_EXCLUDED")
        score = 100
    orientation = bool(
        market_state.get("target_orientation_verified")
        and selected.get("orientation_verified")
        and target and selected.get("target_token_address") == target
    )
    if orientation:
        evidence.append("TARGET_ASSET_ORIENTATION_VERIFIED")
    else:
        blockers.append("TARGET_ASSET_ORIENTATION_UNVERIFIED")
        score = 100

    liquidity = num(selected.get("reserve_usd"))
    if liquidity is None:
        warnings.append("LIQUIDITY_UNVERIFIED")
        score += 20
    elif liquidity < 5000:
        blockers.append("LIQUIDITY_BELOW_5000_USD")
        score += 35
    elif liquidity < 50000:
        warnings.append("LOW_LIQUIDITY")
        score += 15
    else:
        evidence.append("LIQUIDITY_AT_LEAST_50000_USD")
        score -= 15

    token_price = num((market_state.get("token") or {}).get("price_usd"))
    pool_price = num(selected.get("price_usd"))
    price_source = (market_state.get("token") or {}).get("price_source")
    if orientation and (token_price is None or pool_price is None):
        blockers.append("TARGET_PRICE_UNVERIFIED")
        score = 100
    elif orientation and not ratio_ok(token_price, pool_price, 0.75, 1.25):
        blockers.append("TARGET_PRICE_SOURCE_MISMATCH")
        score = 100
    elif price_source == "SELECTED_POOL_ORIENTED_FALLBACK":
        evidence.append("TARGET_PRICE_FROM_ORIENTED_POOL_FALLBACK")
    elif price_source == "TOKEN_ENDPOINT":
        evidence.append("TARGET_PRICE_FROM_TOKEN_ENDPOINT")
    elif price_source == "VERIFIED_PANCAKESWAP_POOL":
        evidence.append("TARGET_PRICE_FROM_VERIFIED_PANCAKESWAP_POOL")

    wrong_target = sum(
        1
        for row in technical_state.values()
        if row.get("status") == "OK" and row.get("target_token_address") != target
    )
    wrong_price = sum(
        1
        for row in technical_state.values()
        if row.get("status") == "OK"
        and row.get("target_token_address") == target
        and not ratio_ok(num(row.get("last")), pool_price, 0.5, 2.0)
    )
    valid_technical = sum(
        1
        for row in technical_state.values()
        if row.get("status") == "OK"
        and row.get("target_token_address") == target
        and ratio_ok(num(row.get("last")), pool_price, 0.5, 2.0)
    )
    if wrong_target:
        blockers.append("TECHNICAL_TARGET_MISMATCH")
        score = 100
    if wrong_price:
        blockers.append("TECHNICAL_TARGET_PRICE_MISMATCH")
        score = 100
    if valid_technical < 2:
        warnings.append("TECHNICAL_DATA_INSUFFICIENT")
        score += 15
    elif valid_technical >= 4 and orientation and not wrong_target and not wrong_price:
        evidence.append("MULTI_TIMEFRAME_AVAILABLE")
        score -= 5

    if provider_state["public_rpc_ok"]:
        evidence.append("PUBLIC_RPC_FALLBACK_AVAILABLE")
    else:
        blockers.append("NO_BSC_RPC")
        score += 40
    if not provider_state["hybrid_ready"]:
        warnings.append("ALCHEMY_HYBRID_NOT_READY")
        score += 5
    news_fresh = news_state.get("fresh") is True
    news_scanned_clean = not news_fresh and news_state.get("scanned_clean") is True
    if news_scanned_clean:
        evidence.append("NEWS_SCANNED_NO_MATCH")  # measured "nothing found"; adds no risk, no safety
    elif not news_fresh:
        reason = news_state.get("reason")
        warnings.append(reason if reason in NEWS_REASONS else NEWS_LEGACY_WARNING)
        score += 5

    # Token-level evidence. Rules only tighten: no new evidence ever lowers the score,
    # and anything unmeasured is a warning, never neutral or safe.
    controls = _dict(contract_state.get("controls"))
    if not controls:
        warnings.append("TOKEN_CONTROLS_UNVERIFIED")
        score += 10
    else:
        owner_status = _dict(controls.get("owner")).get("status")
        proxy_status = _dict(controls.get("proxy")).get("status")
        hints = controls.get("selector_hints")
        hints = hints if isinstance(hints, list) else []
        if owner_status == "OWNER_RENOUNCED":
            evidence.append("OWNER_RENOUNCED")
        elif owner_status == "OWNER_ACTIVE_CONTRACT":
            evidence.append("OWNER_ACTIVE_CONTRACT")
        elif owner_status == "OWNER_ACTIVE_EOA":
            warnings.append("OWNER_ACTIVE_EOA")
            score += 10
        else:
            warnings.append("OWNER_UNVERIFIED")
            score += 5
        if proxy_status == "EIP1967_PROXY_DETECTED":
            warnings.append("PROXY_UPGRADEABLE")
            score += 10
        elif proxy_status == "EIP1967_PROXY_NOT_DETECTED":
            evidence.append("EIP1967_PROXY_NOT_DETECTED")
        else:
            warnings.append("PROXY_UNVERIFIED")
            score += 5
        if "MINT_SELECTOR_PRESENT" in hints:
            if owner_status in ("OWNER_RENOUNCED", "OWNER_ACTIVE_CONTRACT"):
                evidence.append("MINT_HINT_PRESENT")
            else:
                warnings.append("MINT_HINT_WITH_UNVERIFIED_OWNER")
                score += 5

    swap = _dict(swap_state)
    swap_ok = swap.get("status") == "OK"
    ability = swap.get("sell_ability") if swap_ok else None
    if ability == "NO_SELLS_OBSERVED":
        blockers.append("HONEYPOT_SUSPECTED_NO_SELLS")
        score = 100
    elif ability == "SELLS_OBSERVED":
        evidence.append("SELLS_OBSERVED")
    else:
        warnings.append("SELL_BEHAVIOR_UNVERIFIED")
        score += 10
    taxes = observed_taxes(swap) if swap_ok else {"buy": None, "sell": None}
    for side in ("buy", "sell"):
        pct = taxes[side]
        if pct is None:
            continue
        if pct >= TAX_BLOCK_PCT:
            blockers.append(f"{side.upper()}_TAX_VERY_HIGH")
            score = 100
        elif pct >= TAX_WARN_PCT:
            warnings.append(f"{side.upper()}_TAX_HIGH")
            score += 10
        else:
            evidence.append(f"{side.upper()}_TAX_MEASURED_LOW")
    if ability == "SELLS_OBSERVED" and taxes["sell"] is None:
        warnings.append("SELL_TAX_UNMEASURED")
        score += 5
    lp = _dict(lp_state)
    raw_pct = lp.get("burned_pct")
    # Only a real number counts; a string such as "100" is malformed data, not a measurement.
    lp_pct = (float(raw_pct) if lp.get("status") == "OK" and type(raw_pct) in (int, float)
              and math.isfinite(raw_pct) and 0 <= raw_pct <= 100 else None)
    lp_burned = lp_pct is not None and lp_pct >= LP_BURNED_OK_PCT
    if lp_burned:
        evidence.append("LP_BURNED")
    elif lp_pct is not None:
        warnings.append("LP_NOT_BURNED")  # may still be locked in a contract we do not recognise
        score += 10
    else:
        warnings.append("LP_STATUS_UNVERIFIED")
        score += 5
    token_level_ok = bool(
        controls and ability == "SELLS_OBSERVED" and lp_burned
        and taxes["buy"] is not None and taxes["sell"] is not None
    )

    score = max(0, min(100, score))
    quality = (
        "SUFFICIENT"
        if contract_state.get("code_exists") is True
        and liquidity is not None
        and provenance_verified
        and not stable_target
        and orientation
        and token_price is not None
        and pool_price is not None
        and not wrong_target
        and not wrong_price
        and valid_technical >= 2
        and (news_fresh or news_scanned_clean)
        and token_level_ok
        else "VERI_YETERSIZ"
    )
    decision = (
        "BLOCK"
        if blockers
        else "REVIEW"
        if quality != "SUFFICIENT" or len(warnings) >= 3 or score >= 65
        or "OWNER_ACTIVE_EOA" in warnings
        else "WAIT"
        if score >= 45
        else "ALLOW"
    )
    return {
        "decision": decision,
        "risk_score": score,
        "data_quality": quality,
        "blockers": blockers,
        "warnings": warnings,
        "evidence": evidence,
        "authority": "ADVISORY_ONLY",
    }


def observed_swap_behavior(
    token: str, pool: str | None, provider_state: dict[str, Any]
) -> dict[str, Any]:
    """Advisory hint from recent swaps; never feeds decide(). Failure means UNKNOWN."""
    if not provider_state.get("selected") or not isinstance(pool, str) or not ADDR.match(pool):
        return unavailable("NO_RPC_OR_POOL")
    try:
        # Swap analysis reads many log ranges. Metered keys (Alchemy's free plan allows only 10-block
        # eth_getLogs ranges) are the wrong tool, so it always uses a public BSC endpoint.
        url = pick_public_rpc(CFG["rpc"], rpc)
        return collect_swap_behavior(token, pool, lambda method, params: rpc(url, method, params))
    except Exception as exc:
        state = unavailable("COLLECT_ERROR")
        state["error"] = f"{type(exc).__name__}:{_safe(exc)[:100]}"
        return state


def observed_lp_status(pool: str | None, provider_state: dict[str, Any]) -> dict[str, Any]:
    selected = provider_state.get("selected")
    if not selected or not isinstance(pool, str) or not ADDR.match(pool):
        return lp_unavailable("NO_RPC_OR_POOL")
    return collect_lp(
        pool, lambda to, data: rpc(selected["url"], "eth_call", [{"to": to, "data": data}, "latest"])
    )


def analyze(token: str) -> dict[str, Any]:
    token = token.lower()
    provider_state = providers()
    contract_state = contract(token, provider_state)
    market_state = market(token, provider_state)
    metadata = contract_state["metadata"]
    metadata["name"] = metadata.get("name") or (market_state.get("token") or {}).get("name")
    metadata["symbol"] = metadata.get("symbol") or (market_state.get("token") or {}).get(
        "symbol"
    )
    technical_state = tech((market_state.get("selected_pool") or {}).get("address"), token)
    news_state = news(token, metadata)
    swap_state = observed_swap_behavior(
        token, (market_state.get("selected_pool") or {}).get("address"), provider_state
    )
    lp_state = observed_lp_status((market_state.get("selected_pool") or {}).get("address"), provider_state)
    decision = decide(
        contract_state, market_state, technical_state, news_state, provider_state, swap_state, lp_state
    )
    safe_provider = {
        key: value for key, value in provider_state.items() if key != "selected"
    }
    safe_provider["selected"] = {
        key: value
        for key, value in (provider_state.get("selected") or {}).items()
        if key != "url"
    } or None
    return {
        "schema": "tokenoskobi.product_slice_02.packet.v1",
        "generated_at_utc": now(),
        "chain": "BSC",
        "token_address": token,
        "provider": safe_provider,
        "contract": contract_state,
        "market": market_state,
        "technical_timeframes": technical_state,
        "news": news_state,
        "swap_behavior": swap_state,
        "lp_status": lp_state,
        "decision": decision,
        "authority": {
            "paper": False,
            "live": False,
            "wallet": False,
            "signing": False,
            "order": False,
            "broadcast": False,
            "human_action_required": True,
        },
    }


OVERVIEW_HTML = (Path(__file__).resolve().parents[2] / "web/overview.html").read_text(encoding="utf-8")


def overview_page() -> str:
    """Panel sayfası, ilk veriyle birlikte (önbellekli anlık görüntü): açılırken boş kutu görünmesin. Veri alınamazsa boş sayfa."""
    try:
        boot = json.dumps(overview_snapshot(WATCHER_STATE_DIR, ROOT / "data/tokenoskobi_news.sqlite"), ensure_ascii=False, default=str)
    except Exception:
        return OVERVIEW_HTML
    return OVERVIEW_HTML.replace("/*__BOOT__*/null", boot.replace("</", "<\\/").replace("<!--", "<\\!--"), 1)
WATCHER_STATE_DIR = Path(os.getenv("TOKENOSKOBI_WATCHER_STATE_DIR") or Path.home() / ".local/state/tokenoskobi/watcher")


class H(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_: Any) -> None:
        pass

    def sendj(
        self,
        code: int,
        obj: dict[str, Any] | str,
        content_type: str = "application/json; charset=utf-8",
    ) -> None:
        body = (
            json.dumps(obj, ensure_ascii=False) if not isinstance(obj, str) else obj
        ).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        try:
            validate_request_headers(self.headers, CFG)
        except ValueError as exc:
            return self.sendj(400, {"error": str(exc)})
        path = urllib.parse.urlsplit(self.path).path
        if path == "/healthz":
            return self.sendj(200, {"ok": True, "authority": "READ_ONLY_ADVISORY"})
        if path in ("/", "/overview", "/overview/", "/panel", "/panel/", "/panel/panel_v2", "/panel/panel_v2/"):
            return self.sendj(200, overview_page(), "text/html; charset=utf-8")
        if path == "/api/v1/overview":
            try:
                return self.sendj(200, overview_snapshot(WATCHER_STATE_DIR, ROOT / "data/tokenoskobi_news.sqlite"))
            except Exception as exc:
                return self.sendj(500, {"error": "OVERVIEW_FAILED", "detail": f"{type(exc).__name__}:{_safe(exc)[:140]}"})
        self.sendj(404, {"error": "NOT_FOUND"})

    def do_POST(self) -> None:
        try:
            validate_json_headers(self.headers, CFG)
        except ValueError as exc:
            return self.sendj(400, {"error": str(exc)})
        post_path = urllib.parse.urlsplit(self.path).path
        if post_path == "/api/v1/sell":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024:
                    return self.sendj(400, {"error": "INVALID_REQUEST_SIZE"})
                payload = json.loads(self.rfile.read(length))
                token = payload.get("token_address") if isinstance(payload, dict) else None
            except (ValueError, UnicodeDecodeError):
                return self.sendj(400, {"error": "INVALID_JSON_OR_CONTENT_LENGTH"})
            code, body = request_sell(WATCHER_STATE_DIR, token)
            return self.sendj(code, body)
        if post_path != "/api/v1/analyze":
            return self.sendj(404, {"error": "NOT_FOUND"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self.sendj(400, {"error": "INVALID_REQUEST_SIZE"})
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                return self.sendj(400, {"error": "JSON_OBJECT_REQUIRED"})
            token_address = payload.get("token_address", "")
            if not isinstance(token_address, str) or not ADDR.fullmatch(token_address):
                return self.sendj(400, {"error": "INVALID_BSC_TOKEN_ADDRESS"})
        except (ValueError, UnicodeDecodeError):
            return self.sendj(400, {"error": "INVALID_JSON_OR_CONTENT_LENGTH"})
        try:
            self.sendj(200, analyze(token_address))
        except Exception as exc:
            self.sendj(
                500,
                {
                    "error": "ANALYSIS_FAILED",
                    "detail": f"{type(exc).__name__}:{_safe(exc)[:140]}",
                },
            )


AUTHORITY = CFG["authority"]
if __name__ == "__main__":
    validate_config(CFG)
    with ThreadingHTTPServer((CFG["host"], CFG["port"]), H) as server:
        server.serve_forever()
