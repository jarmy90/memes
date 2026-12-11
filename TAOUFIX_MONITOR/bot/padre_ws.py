from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

import msgpack
import websockets

from bot.models import Candle, HolderRow, OutsideCard, SecurityPanel, TokenSnapshot
from bot.padre_cdp import (
    discover_padre_target,
    parse_dom_dump_to_snapshot,
)

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
SCHEMA_SEEN_PATH = WORKSPACE_DIR / "data" / "ws_schema_seen.json"

DOM_QUICK_ENRICH_JS = r"""
(() => {
  const url = location.href;
  const title = document.title;
  const cards = [];
  const seenRoots = new Set();
  const seenAddrs = new Set();
  const MINT_RE = /([1-9A-HJ-NP-Za-km-z]{32,44})/;
  const SHORT_RE = /([1-9A-HJ-NP-Za-km-z]{3,5})(?:…|\.\.\.)([1-9A-HJ-NP-Za-km-z]{4})/;

  const extractMintFromRoot = (root) => {
    const candidates = [
      ...root.querySelectorAll("a[href*='pump.fun/coin/']"),
      ...root.querySelectorAll("a[href*='x.com/search?q=']"),
      ...Array.from(root.querySelectorAll("a[href*='/trade/']")).filter(
        a => !(a.getAttribute("href") || "").includes("tpo=quotePill")
      ),
    ];
    for (const a of candidates) {
      const h = a.getAttribute("href") || "";
      if (h.includes("tpo=quotePill")) continue;
      const m = h.match(MINT_RE);
      if (m) return { address: m[1], href: h };
    }
    return { address: "", href: "" };
  };

  document
    .querySelectorAll("[class*='_tokenSocials_'], [class*='tokenSocials'], [data-testid='tax-dropdown']")
    .forEach(el => {
      if (cards.length >= 120) return;
      let root = el;
      for (let i = 0; i < 8 && root && root.parentElement; i++) {
        const txt = root.innerText || "";
        if (txt.includes("SOL") && txt.includes("%") && txt.includes("MC") && txt.length < 750) {
          break;
        }
        root = root.parentElement;
      }
      if (!root || seenRoots.has(root)) return;
      seenRoots.add(root);

      const { address, href } = extractMintFromRoot(root);
      const rawText = root.innerText || "";
      const fullText = rawText.replace(/\s+/g, " ").trim();
      const shortM = fullText.match(SHORT_RE);
      const shortAddr = shortM ? `${shortM[1]}...${shortM[2]}` : "";
      if (!address && !shortAddr) return;
      if (address) seenAddrs.add(address);

      const lines = rawText
        .split(/\n+/)
        .map(s => s.trim())
        .filter(Boolean)
        .slice(0, 35);
      const infoEl = root.querySelector("[class*='_tokenInfo_']");
      const infoText = infoEl ? (infoEl.innerText || "").replace(/\s+/g, " ").trim() : "";
      const socialsEl = root.querySelector("[class*='_tokenSocials_'], [class*='tokenSocials']");
      const socialsText = socialsEl ? (socialsEl.innerText || "").replace(/\s+/g, " ").trim() : "";
      const pills = Array.from(root.querySelectorAll("[class*='_pill_']"))
        .map(p => (p.innerText || "").replace(/\s+/g, " ").trim())
        .filter(Boolean);

      cards.push({
        address,
        href,
        shortAddr,
        lines,
        pills,
        text: fullText.slice(0, 220),
        infoText: infoText.slice(0, 140),
        socialsText: socialsText.slice(0, 140),
      });
    });

  document.querySelectorAll("a[href*='/trade/']").forEach(a => {
    if (cards.length >= 140) return;
    const href = a.getAttribute("href") || "";
    if (!href || href.includes("tpo=quotePill")) return;
    const m = href.match(MINT_RE);
    const addr = m ? m[1] : "";
    if (!addr || seenAddrs.has(addr)) return;
    seenAddrs.add(addr);
    const cardRoot = a.closest("[class*='card'], [role='row'], div") || a;
    const infoEl = cardRoot.querySelector("[class*='_tokenInfo_']") || a;
    const infoText = (infoEl.innerText || "").replace(/\s+/g, " ").trim();
    const socialsEl = cardRoot.querySelector("[class*='_tokenSocials_'], [class*='tokenSocials']");
    const socialsText = socialsEl ? (socialsEl.innerText || "").replace(/\s+/g, " ").trim() : "";
    const pills = Array.from(cardRoot.querySelectorAll("[class*='_pill_']"))
      .map(p => (p.innerText || "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
    cards.push({
      address: addr,
      href,
      shortAddr: "",
      lines: [],
      pills,
      text: (infoText || socialsText).slice(0, 180),
      infoText: infoText.slice(0, 140),
      socialsText: socialsText.slice(0, 140),
    });
  });

  const tables = Array.from(document.querySelectorAll("table, [role='table']")).slice(0, 3).map(tbl => {
    const headers = Array.from(tbl.querySelectorAll("th, [role='columnheader']"))
      .map(el => (el.innerText || "").trim())
      .filter(Boolean);
    const rows = Array.from(tbl.querySelectorAll("tbody tr, [role='row']"))
      .slice(0, 55)
      .map(row =>
        Array.from(row.querySelectorAll("td, [role='cell']"))
          .map(cell => (cell.innerText || "").replace(/\s+/g, " ").trim())
      )
      .filter(cells => cells.length > 0);
    return { headers, rows };
  });
  return { url, title, cards, tables };
})()
"""


def decode_msgpack_frame(b64_payload: str) -> Any:
    """Decode a base64-encoded MessagePack frame from Chrome CDP Network events."""
    if not b64_payload:
        return None
    padded = b64_payload + "=" * ((4 - len(b64_payload) % 4) % 4)
    try:
        raw = base64.b64decode(padded)
        return msgpack.unpackb(raw, raw=False, strict_map_key=False)
    except Exception:
        return None


def _pick_float(data: dict[str, Any], keys: tuple[str, ...], default: float = 0.0) -> float:
    for k in keys:
        if k in data and data[k] is not None:
            val = data[k]
            if isinstance(val, dict):
                for subk in ("current", "value", "pcnt", "pct", "amount", "sol", "ath"):
                    if subk in val and val[subk] is not None:
                        try:
                            return float(val[subk])
                        except (TypeError, ValueError):
                            continue
                continue
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return default


def _pick_int(data: dict[str, Any], keys: tuple[str, ...], default: int = 0) -> int:
    for k in keys:
        if k in data and data[k] is not None:
            val = data[k]
            if isinstance(val, dict):
                for subk in ("count", "current", "value", "total"):
                    if subk in val and val[subk] is not None:
                        try:
                            return int(float(val[subk]))
                        except (TypeError, ValueError):
                            continue
                continue
            try:
                return int(float(val))
            except (TypeError, ValueError):
                continue
    return default


def _pick_str(data: dict[str, Any], keys: tuple[str, ...], default: str = "") -> str:
    for k in keys:
        val = data.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _parse_epoch_seconds(val: Any) -> float:
    """Parse Unix seconds, Unix milliseconds, or ISO-8601 timestamp strings."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        num = float(val)
        return (num / 1000.0) if num > 1e11 else num
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0.0
        try:
            num = float(s)
            return (num / 1000.0) if num > 1e11 else num
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _extract_activity_m5(state: dict[str, Any]) -> dict[str, Any]:
    """Return Padre activityStats.m5 (or m1 fallback) dictionary if present."""
    act = state.get("activityStats")
    if isinstance(act, dict):
        m5 = act.get("m5")
        if isinstance(m5, dict):
            return m5
        m1 = act.get("m1")
        if isinstance(m1, dict):
            return m1
    return {}


def _parse_dom_age_minutes(text: str) -> Optional[float]:
    m = re.search(r"\b([0-9]+(?:\.[0-9]+)?)\s*(s|m|h|d|mo)\b", (text or "").lower())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    mult = {"s": 1.0 / 60.0, "m": 1.0, "h": 60.0, "d": 1440.0, "mo": 43200.0}[unit]
    return round(val * mult, 2)


def _parse_dom_security_pills(pills: list[str]) -> dict[str, Any]:
    """Parse Padre Trenches bottom security pills anchored around `snipers • pct%`."""
    parsed: dict[str, Any] = {}
    if not pills:
        return parsed

    anchor_idx: Optional[int] = None
    for idx, pill in enumerate(pills):
        m = re.search(r"(\d+)\s*[•·]\s*([0-9]+(?:\.[0-9]+)?)\s*%", pill)
        if m:
            anchor_idx = idx
            parsed["snipers_count"] = int(m.group(1))
            parsed["snipers_pct"] = float(m.group(2))
            break

    if anchor_idx is None:
        return parsed

    if anchor_idx - 1 >= 0:
        dev_pill = pills[anchor_idx - 1].upper()
        if "DS" in dev_pill:
            parsed["dev_pct"] = 0.0
        else:
            m_dev = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", dev_pill)
            if m_dev:
                parsed["dev_pct"] = float(m_dev.group(1))

    if anchor_idx - 2 >= 0:
        m_t10 = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", pills[anchor_idx - 2])
        if m_t10:
            parsed["top10_pct"] = float(m_t10.group(1))

    if anchor_idx + 1 < len(pills):
        m_ins = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", pills[anchor_idx + 1])
        if m_ins:
            parsed["insiders_pct"] = float(m_ins.group(1))

    if anchor_idx + 2 < len(pills):
        m_bun = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", pills[anchor_idx + 2])
        if m_bun:
            parsed["bundles_pct"] = float(m_bun.group(1))
    else:
        parsed["bundles_pct"] = 0.0

    return parsed


def _extract_records(
    node: Any,
    out_tokens: list[dict[str, Any]],
    out_wallets: list[dict[str, Any]],
) -> None:
    """Recursively collect token updates and wallet rows from decoded Padre payload."""
    if isinstance(node, dict):
        if "walletAddress" in node and any(k in node for k in ("tokenAddress", "address", "mint")):
            out_wallets.append(node)
        elif any(k in node for k in ("tokenAddress", "address", "mint")):
            out_tokens.append(node)
        for k, v in node.items():
            if k == "imageBase64":
                continue
            if isinstance(v, (dict, list)):
                _extract_records(v, out_tokens, out_wallets)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _extract_records(item, out_tokens, out_wallets)


def _to_num(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _normalized_supply_and_scale(state: dict[str, Any]) -> tuple[float, float]:
    """Return `(normalized_total_supply, token_decimals_scale)` for Padre token metadata.

    Padre WS sends `totalSupply` in raw integer units (e.g. `1e15` for 1B tokens
    at 6 decimals), while market cap and UI prices use normalized token units.
    """
    decimals = _pick_int(state, ("decimals",), 6)
    scale = float(10 ** decimals) if 0 <= decimals <= 12 else 1_000_000.0
    raw_supply = _pick_float(state, ("totalSupply",))
    if raw_supply <= 0:
        return 0.0, scale
    if raw_supply > 1e12:
        return raw_supply / scale, scale
    return raw_supply, scale


def parse_padre_all_entries(
    all_entries: list[Any],
    mint: str,
    state: dict[str, Any],
    now_ts: Optional[float] = None,
    bundler_addrs: Optional[set[str]] = None,
    sniper_addrs: Optional[set[str]] = None,
) -> list[HolderRow]:
    """Decode Padre's 28-element `allEntries` holder tuples into `HolderRow` list."""
    ts = now_ts if now_ts is not None else time.time()
    mc_usd = _pick_float(state, ("fdvInUsd", "fdvInUsdUi", "marketCapInUsd", "marketCapUsd", "mcInUsd"))
    norm_supply, tok_scale = _normalized_supply_and_scale(state)
    total_supply = norm_supply if norm_supply > 0 else 1_000_000_000.0
    price_usd = (mc_usd / total_supply) if (mc_usd > 0 and total_supply > 0) else _pick_float(
        state, ("basePriceInUsdUi", "priceInUsd", "priceInUsdUi", "markPriceInUsdUi")
    )

    parsed: list[HolderRow] = []
    for entry in all_entries:
        if not isinstance(entry, (list, tuple)) or len(entry) < 19:
            continue
        addr = str(entry[1] or "").strip()
        if not addr:
            continue

        tok_bal = _to_num(entry[2]) / tok_scale
        is_pool = bool(entry[4])
        bought_usd = _to_num(entry[5])
        sold_usd = _to_num(entry[6])
        sol_bal = _to_num(entry[12])
        bought_tok = _to_num(entry[13]) / tok_scale
        transfer_flag = bool(entry[15])
        first_buy_ts = _to_num(entry[16]) if len(entry) > 16 else 0.0
        funded_by_addr = str(entry[18] or "").strip() if len(entry) > 18 else ""
        funded_at_ts = _to_num(entry[20]) if len(entry) > 20 else 0.0
        cex_label = str(entry[21] or "").strip() if len(entry) > 21 and entry[21] else ""
        username = str(entry[23] or "").strip() if len(entry) > 23 and entry[23] else ""

        remaining_usd = tok_bal * price_usd if price_usd > 0 else 0.0
        remaining_pct = (tok_bal / total_supply) * 100.0 if total_supply > 0 else 0.0
        bought_avg_mc = (bought_usd / bought_tok) * total_supply if (bought_tok > 0 and bought_usd > 0) else 0.0
        if bought_usd <= 0.01 and remaining_usd > 0:
            upnl = remaining_usd
        else:
            upnl = remaining_usd + sold_usd - bought_usd

        funded_by = cex_label or funded_by_addr
        funded_age_hours: Optional[float] = (
            max(0.0, (ts - funded_at_ts) / 3600.0) if funded_at_ts > 1e9 else None
        )
        is_fresh = bool(
            (not is_pool)
            and (
                (funded_age_hours is not None and funded_age_hours < 24.0)
                or (transfer_flag and bought_tok > 0 and tok_bal > bought_tok * 1.05)
            )
        )
        is_bundler = bool(
            (not is_pool)
            and ((bundler_addrs is not None and addr in bundler_addrs) or (bought_usd <= 0.01 and remaining_usd > 5.0))
        )
        is_sniper = bool((not is_pool) and sniper_addrs is not None and addr in sniper_addrs)
        held_sec = max(0.0, ts - first_buy_ts) if first_buy_ts > 1e9 else None

        parsed.append(
            HolderRow(
                rank=0,
                address=addr,
                label="PUMPFUN POOL" if is_pool else username,
                is_pool=is_pool,
                is_bundler=is_bundler,
                is_fresh=is_fresh,
                is_sniper=is_sniper,
                sol_balance=round(sol_bal, 3),
                bought_usd=round(bought_usd, 2),
                bought_avg_mc_usd=round(bought_avg_mc, 2),
                sold_usd=round(sold_usd, 2),
                unrealized_pnl_usd=round(upnl, 2),
                remaining_usd=round(remaining_usd, 2),
                remaining_pct=round(remaining_pct, 2),
                funded_by=funded_by,
                funded_age_hours=round(funded_age_hours, 2) if funded_age_hours is not None else None,
                held_seconds=round(held_sec, 1) if held_sec is not None else None,
            )
        )

    parsed.sort(key=lambda h: (0 if h.is_pool else 1, -h.remaining_usd))
    top50 = parsed[:50]
    for i, row in enumerate(top50, start=1):
        row.rank = i
    return top50


class LivePadreTracker:
    """Maintains per-token live state, 15s OHLCV candles, and DOM/WS holder merges."""

    def __init__(self, candle_seconds: int = 15, max_candles: int = 120) -> None:
        self.candle_seconds = candle_seconds
        self.max_candles = max_candles
        self.tokens: dict[str, dict[str, Any]] = {}
        self.prev_metrics: dict[str, tuple[int, float, float]] = {}
        self.candles: dict[str, list[Candle]] = {}
        self.holders_by_token: dict[str, list[HolderRow]] = {}
        self.ws_wallets_by_token: dict[str, dict[str, dict[str, Any]]] = {}
        self.last_dom_updated_addrs: list[str] = []
        self.seen_keys: set[str] = set()
        self._last_schema_flush = 0.0

    def _record_schema_keys(self, rec: dict[str, Any], now_ts: float) -> None:
        added = False
        for k in rec.keys():
            if k not in self.seen_keys and k != "imageBase64":
                self.seen_keys.add(str(k))
                added = True
        if added and (now_ts - self._last_schema_flush) > 3.0:
            self._last_schema_flush = now_ts
            try:
                SCHEMA_SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
                SCHEMA_SEEN_PATH.write_text(
                    json.dumps(sorted(self.seen_keys), indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass

    def _update_candle(self, address: str, mc_usd: float, vol_usd: float, now_ts: float) -> None:
        if mc_usd <= 0:
            return
        bucket = float(int(now_ts // self.candle_seconds) * self.candle_seconds)
        series = self.candles.setdefault(address, [])
        if not series or series[-1].timestamp < bucket:
            series.append(
                Candle(
                    timestamp=bucket,
                    open_mc=mc_usd,
                    high_mc=mc_usd,
                    low_mc=mc_usd,
                    close_mc=mc_usd,
                    volume_usd=vol_usd,
                )
            )
            if len(series) > self.max_candles:
                del series[: len(series) - self.max_candles]
        else:
            c = series[-1]
            c.high_mc = max(c.high_mc, mc_usd)
            c.low_mc = min(c.low_mc, mc_usd)
            c.close_mc = mc_usd
            if vol_usd > c.volume_usd:
                c.volume_usd = vol_usd

    def _seed_candles_from_sparkline(
        self, address: str, state: dict[str, Any], mc_usd: float, now_ts: float
    ) -> None:
        series = self.candles.get(address, [])
        if len(series) >= 4:
            return
        spark = state.get("sparkline")
        if not isinstance(spark, list) or len(spark) < 4:
            return
        vals: list[float] = []
        for item in spark:
            if isinstance(item, (int, float)) and item > 0:
                vals.append(float(item))
            elif isinstance(item, dict):
                v = _pick_float(item, ("value", "price", "mc", "y"))
                if v > 0:
                    vals.append(v)
        if len(vals) < 4:
            return

        # Convert sparkline prices to Market Cap USD if sparkline values are token prices
        last_val = vals[-1]
        scale = 1.0
        if last_val < 50.0 and mc_usd > 500.0:
            scale = mc_usd / last_val

        seeded: list[Candle] = []
        n = len(vals)
        for i in range(n):
            v_cur = vals[i] * scale
            v_prev = vals[i - 1] * scale if i > 0 else v_cur
            t = now_ts - (n - i) * self.candle_seconds
            seeded.append(
                Candle(
                    timestamp=t,
                    open_mc=v_prev,
                    high_mc=max(v_prev, v_cur) * 1.02,
                    low_mc=min(v_prev, v_cur) * 0.98,
                    close_mc=v_cur,
                    volume_usd=0.0,
                )
            )
        self.candles[address] = seeded[-self.max_candles :]

    def ingest_ws_payload(self, b64_payload: str, now_ts: Optional[float] = None) -> list[str]:
        ts = now_ts if now_ts is not None else time.time()
        decoded = decode_msgpack_frame(b64_payload)
        if decoded is None:
            return []

        token_recs: list[dict[str, Any]] = []
        wallet_recs: list[dict[str, Any]] = []
        _extract_records(decoded, token_recs, wallet_recs)

        updated_addrs: list[str] = []

        for rec in token_recs:
            addr = _pick_str(rec, ("tokenAddress", "address", "mint"))
            if not addr:
                continue
            self._record_schema_keys(rec, ts)
            state = self.tokens.setdefault(addr, {"tokenAddress": addr, "_first_seen": ts})

            prev_h = _pick_int(state, ("totalHolders", "holdersCount", "holders", "holderCount"))
            prev_l = _pick_float(state, ("liqInUsd", "liquidityInUsd", "liquidityUsd", "liquidity"))
            prev_act = _extract_activity_m5(state)
            if "volUsd" in prev_act and prev_act["volUsd"] is not None:
                prev_v5 = _pick_float(prev_act, ("volUsd",))
            else:
                prev_v5 = _pick_float(state, ("vol5mInUsd", "volume5mInUsd", "m5VolumeInUsd"))
            if prev_h > 0 or prev_l > 0 or prev_v5 > 0:
                self.prev_metrics[addr] = (prev_h, prev_l, prev_v5)

            for k, v in rec.items():
                if k == "imageBase64" or v is None:
                    continue
                if k == "tokenInfo" and isinstance(v, dict):
                    for tk in ("symbol", "name"):
                        if isinstance(v.get(tk), str) and v[tk].strip():
                            state[tk] = v[tk].strip()
                state[k] = v
            state["_last_seen"] = ts

            mc_usd = _pick_float(state, ("fdvInUsd", "fdvInUsdUi", "marketCapInUsd", "marketCapUsd", "mcInUsd"))
            cur_act = _extract_activity_m5(state)
            vol_5m = _pick_float(cur_act, ("volUsd",)) or _pick_float(
                state, ("vol5mInUsd", "volume5mInUsd", "volumeInUsd", "m5VolumeInUsd")
            )
            self._seed_candles_from_sparkline(addr, state, mc_usd, ts)
            self._update_candle(addr, mc_usd, vol_5m, ts)
            if addr not in updated_addrs:
                updated_addrs.append(addr)

        for wrec in wallet_recs:
            addr = _pick_str(wrec, ("tokenAddress", "address", "mint"))
            w_addr = _pick_str(wrec, ("walletAddress",))
            if not addr or not w_addr:
                continue
            self._record_schema_keys(wrec, ts)
            w_map = self.ws_wallets_by_token.setdefault(addr, {})
            w_state = w_map.setdefault(w_addr, {"walletAddress": w_addr})
            for k, v in wrec.items():
                if v is not None:
                    w_state[k] = v
            if addr not in updated_addrs and addr in self.tokens:
                updated_addrs.append(addr)

        return updated_addrs

    def merge_dom_context(self, dom_ctx: dict[str, Any]) -> Optional[str]:
        """Merge visible symbol/name, Trenches security pills, and Top-50 holders table."""
        if not isinstance(dom_ctx, dict):
            return None
        url = dom_ctx.get("url", "")
        addr_m = re.search(r"([1-9A-HJ-NP-Za-km-z]{32,44})", url)
        active_addr = addr_m.group(1) if addr_m else None
        self.last_dom_updated_addrs = []

        now = time.time()
        for card in dom_ctx.get("cards", []):
            raw_addr = card.get("address", "") or ""
            href = card.get("href", "") or ""
            short_addr = card.get("shortAddr", "") or ""
            info_text = card.get("infoText", "") or card.get("text", "") or ""
            lines: list[str] = [str(x).strip() for x in (card.get("lines") or []) if str(x).strip()]

            c_addr: Optional[str] = None
            m_raw = re.search(r"([1-9A-HJ-NP-Za-km-z]{32,44})", raw_addr)
            if m_raw:
                c_addr = m_raw.group(1)
            elif href and "tpo=quotePill" not in href:
                m_href = re.search(r"([1-9A-HJ-NP-Za-km-z]{32,44})", href)
                if m_href:
                    c_addr = m_href.group(1)
            if not c_addr and "..." in short_addr:
                pref, suff = short_addr.split("...", 1)
                for known in self.tokens.keys():
                    if known.startswith(pref) and known.endswith(suff):
                        c_addr = known
                        break
            if not c_addr:
                continue

            already_tracked = c_addr in self.tokens
            state = self.tokens.setdefault(c_addr, {"tokenAddress": c_addr, "_first_seen": now})

            dom_sym = ""
            dom_name = ""
            short_idx: Optional[int] = None
            for idx, ln in enumerate(lines):
                if re.search(r"[1-9A-HJ-NP-Za-km-z]{3,5}(?:…|\.\.\.)[1-9A-HJ-NP-Za-km-z]{4}", ln):
                    short_idx = idx
                    break
            if short_idx is not None:
                cand = [x for x in lines[short_idx + 1 :] if x not in ("MC", "V", "F")]
                for stop_i, x in enumerate(cand):
                    if x.startswith("$") or x in ("MC", "V", "F"):
                        cand = cand[:stop_i]
                        break
                if cand:
                    dom_sym = cand[0][:16]
                if len(cand) > 1:
                    dom_name = cand[1][:40]
            if not dom_sym and info_text:
                parts = info_text.split()
                if parts:
                    dom_sym = parts[0][:16]
                if len(parts) > 1:
                    dom_name = " ".join(parts[1:5])[:40]

            if dom_sym and (not state.get("symbol") or state.get("symbol") == c_addr[:6]):
                state["symbol"] = dom_sym
            if dom_name and (not state.get("name") or state.get("name") == state.get("symbol")):
                state["name"] = dom_name

            dom_age: Optional[float] = None
            if "F" in lines:
                f_idx = lines.index("F")
                for ln in lines[f_idx + 1 : f_idx + 4]:
                    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?\s*(?:s|m|h|d|mo)", ln.lower()):
                        dom_age = _parse_dom_age_minutes(ln)
                        break
            if dom_age is None:
                dom_age = _parse_dom_age_minutes(card.get("socialsText", ""))
            if dom_age is not None:
                state["_dom_age_min"] = dom_age
                state["_dom_age_ts"] = now

            pills = [str(p) for p in (card.get("pills") or [])]
            sec = _parse_dom_security_pills(pills)
            if sec:
                if "top10_pct" in sec and (
                    "top10HoldingPcnt" not in state
                    or (_pick_float(state, ("top10HoldingPcnt",)) == 0.0 and sec["top10_pct"] > 0.0)
                ):
                    state["top10HoldingPcnt"] = sec["top10_pct"]
                if "dev_pct" in sec and (
                    "devHoldingPcnt" not in state
                    or (_pick_float(state, ("devHoldingPcnt",)) == 0.0 and sec["dev_pct"] > 0.0)
                ):
                    state["devHoldingPcnt"] = sec["dev_pct"]
                if "snipers_count" in sec and (
                    "totalSnipers" not in state
                    or (_pick_int(state, ("totalSnipers",)) == 0 and sec["snipers_count"] > 0)
                ):
                    state["totalSnipers"] = sec["snipers_count"]
                if "snipers_pct" in sec and (
                    "snipersHoldingPcnt" not in state
                    or (_pick_float(state, ("snipersHoldingPcnt",)) == 0.0 and sec["snipers_pct"] > 0.0)
                ):
                    state["snipersHoldingPcnt"] = sec["snipers_pct"]
                if "insiders_pct" in sec and (
                    "insidersHoldingPcnt" not in state
                    or (_pick_float(state, ("insidersHoldingPcnt",)) == 0.0 and sec["insiders_pct"] > 0.0)
                ):
                    state["insidersHoldingPcnt"] = sec["insiders_pct"]
                if "bundles_pct" in sec and (
                    "bundlesHoldingPcnt" not in state
                    or (_pick_float(state, ("bundlesHoldingPcnt",)) == 0.0 and sec["bundles_pct"] > 0.0)
                ):
                    state["bundlesHoldingPcnt"] = sec["bundles_pct"]

            if already_tracked and c_addr not in self.last_dom_updated_addrs:
                self.last_dom_updated_addrs.append(c_addr)

        if active_addr and dom_ctx.get("tables"):
            snap = parse_dom_dump_to_snapshot(
                {"url": url, "title": dom_ctx.get("title", ""), "bodyLines": [], "tables": dom_ctx["tables"]}
            )
            if snap.holders:
                self.holders_by_token[active_addr] = snap.holders
            state = self.tokens.setdefault(active_addr, {"tokenAddress": active_addr, "_first_seen": time.time()})
            if snap.card.symbol and snap.card.symbol != "TOKEN":
                state["symbol"] = snap.card.symbol

        return active_addr

    def _ws_wallets_to_rows(self, address: str, state: dict[str, Any]) -> list[HolderRow]:
        w_map = self.ws_wallets_by_token.get(address)
        if not w_map:
            return []

        mc_usd = _pick_float(state, ("fdvInUsd", "fdvInUsdUi", "marketCapInUsd"))
        price_usd = _pick_float(state, ("priceInUsd", "priceInUsdUi", "markPriceInUsdUi"))
        total_supply, _ = _normalized_supply_and_scale(state)
        if total_supply <= 0 and mc_usd > 0 and price_usd > 0:
            total_supply = mc_usd / price_usd
        if total_supply <= 0:
            total_supply = 1_000_000_000.0

        rows: list[HolderRow] = []
        sorted_wallets = sorted(
            w_map.values(),
            key=lambda w: _pick_float(w, ("currentValueInUsdUi",)),
            reverse=True,
        )[:50]

        for idx, w in enumerate(sorted_wallets, start=1):
            bought = _pick_float(w, ("totalInvestedInUsdUi",))
            sold = _pick_float(w, ("totalSoldInUsdUi",))
            rem = _pick_float(w, ("currentValueInUsdUi",))
            upnl = _pick_float(w, ("unrealizedPnlInUsdUi",))
            if w.get("wasAirdropped") and bought <= 0.01 and upnl <= 0 and rem > 0:
                upnl = rem
            avg_buy_px = _pick_float(w, ("avgBuyPriceInUsdUi",))
            avg_mc = (avg_buy_px * total_supply) if (avg_buy_px > 0 and total_supply > 0) else 0.0
            rows.append(
                HolderRow(
                    rank=idx,
                    address=_pick_str(w, ("walletAddress",), f"W{idx}"),
                    label=_pick_str(w, ("label",)),
                    is_bundler=bool(w.get("isConfirmedBot", False)),
                    sol_balance=_pick_float(w, ("balance",)),
                    bought_usd=bought,
                    bought_avg_mc_usd=round(avg_mc, 2),
                    sold_usd=sold,
                    unrealized_pnl_usd=upnl,
                    remaining_usd=rem,
                    held_seconds=_pick_float(w, ("holdTimeInSeconds",)) or None,
                )
            )
        return rows

    def ingest_holders_snapshot(
        self,
        mint: str,
        all_entries: list[Any],
        bundler_addrs: Optional[set[str]] = None,
        sniper_addrs: Optional[set[str]] = None,
        extra_state: Optional[dict[str, Any]] = None,
        now_ts: Optional[float] = None,
    ) -> list[HolderRow]:
        """Merge audited 50-holder `allEntries` + token gaze fields into tracker state."""
        ts = now_ts if now_ts is not None else time.time()
        state = self.tokens.setdefault(mint, {"tokenAddress": mint, "_first_seen": ts})
        if isinstance(extra_state, dict):
            for k, v in extra_state.items():
                if v is not None and k != "imageBase64":
                    state[k] = v
            liq_ui = extra_state.get("liquidityInUsdUi")
            if liq_ui is not None and "liqInUsd" not in state:
                state["liqInUsd"] = liq_ui
            if extra_state.get("burnedLiquidityPcnt") is not None:
                state["lpBurned"] = _to_num(extra_state.get("burnedLiquidityPcnt")) >= 95.0
        rows = parse_padre_all_entries(
            all_entries,
            mint,
            state,
            now_ts=ts,
            bundler_addrs=bundler_addrs,
            sniper_addrs=sniper_addrs,
        )
        if rows:
            self.holders_by_token[mint] = rows
        return rows

    def build_snapshot(self, address: str, now_ts: Optional[float] = None) -> Optional[TokenSnapshot]:
        state = self.tokens.get(address)
        if not state:
            return None
        ts = now_ts if now_ts is not None else time.time()

        symbol = _pick_str(state, ("symbol", "ticker", "tokenSymbol"), address[:6])
        name = _pick_str(state, ("name", "tokenName"), symbol)
        mc_usd = _pick_float(state, ("fdvInUsd", "fdvInUsdUi", "marketCapInUsd", "marketCapUsd", "mcInUsd"))
        vol_total = _pick_float(state, ("volumeInUsd", "volumeUsd", "totalVolumeInUsd"))
        act_m5 = _extract_activity_m5(state)
        if "volUsd" in act_m5 and act_m5["volUsd"] is not None:
            vol_5m = _pick_float(act_m5, ("volUsd",))
        elif any(k in state and state[k] is not None for k in ("vol5mInUsd", "volume5mInUsd", "m5VolumeInUsd")):
            vol_5m = _pick_float(state, ("vol5mInUsd", "volume5mInUsd", "m5VolumeInUsd"))
        else:
            vol_5m = vol_total
        liq_usd = _pick_float(state, ("liqInUsd", "liquidityInUsd", "liquidityUsd", "liquidity"))
        holders_cnt = _pick_int(state, ("totalHolders", "holdersCount", "holders", "holderCount"))
        pro_holders = _pick_int(state, ("totalProHolders",))
        viewers = _pick_int(state, ("recentVisitorsCount", "activeViewers"))

        dev_pct = _pick_float(state, ("devHoldingPcnt", "devHoldingPct", "devPcnt"))
        top10_pct = _pick_float(state, ("top10HoldingPcnt", "top10HoldingPct", "top10Pcnt"))
        insiders_pct = _pick_float(state, ("insidersHoldingPcnt", "insidersPcnt", "insidersPct"))
        bundles_pct = _pick_float(state, ("bundlesHoldingPcnt", "bundlersHoldingPcnt", "bundlesPcnt"))
        snipers_pct = _pick_float(state, ("snipersHoldingPcnt", "snipersPcnt", "snipersPct"))
        snipers_cnt = _pick_int(state, ("totalSnipers", "snipersCount", "sniperCount"))
        fresh_pct = _pick_float(state, ("freshWalletsHoldingPcnt", "freshHoldingPcnt", "freshWalletsPcnt", "freshPct"))
        fresh_buys = _pick_int(state, ("freshWalletBuys", "freshBuysCount", "freshBuys"))
        dev_migrated = _pick_int(state, ("totalDevMigrationsCount",))
        dev_total = _pick_int(state, ("totalDevCreatedCount",))

        buys_cnt = _pick_int(act_m5, ("buys",)) or _pick_int(state, ("totalBuys",))
        sells_cnt = _pick_int(act_m5, ("sells",)) or _pick_int(state, ("totalSells",))
        buys_usd = _pick_float(state, ("m5BuyVolumeInUsd", "buysInUsd", "buyVolumeInUsd"))
        sells_usd = _pick_float(state, ("m5SellVolumeInUsd", "sellsInUsd", "sellVolumeInUsd"))
        if "netBuyUsd" in act_m5 and act_m5["netBuyUsd"] is not None:
            net_vol = _pick_float(act_m5, ("netBuyUsd",))
        else:
            net_vol = _pick_float(state, ("m5NetVolumeInUsd", "netVolumeInUsd"), buys_usd - sells_usd)

        app_split = act_m5.get("appVolUsd") or state.get("appVolumeInUsdSplit") or state.get("appVolUsd")
        app_vol_count = 0
        if isinstance(app_split, dict):
            app_vol_count = sum(1 for v in app_split.values() if isinstance(v, (int, float)) and v > 0)

        deployed_sec = 0.0
        for age_key in ("deployedAt", "createdAt"):
            if age_key in state:
                deployed_sec = _parse_epoch_seconds(state.get(age_key))
                if deployed_sec > 0:
                    break
        if deployed_sec > 0:
            age_min = max(0.0, (ts - deployed_sec) / 60.0)
            age_verified = True
        elif "_dom_age_min" in state:
            elapsed_dom = max(0.0, (ts - float(state.get("_dom_age_ts", ts))) / 60.0)
            age_min = float(state["_dom_age_min"]) + elapsed_dom
            age_verified = True
        else:
            age_min = max(0.0, (ts - float(state.get("_first_seen", ts))) / 60.0)
            age_verified = False

        prev_h, prev_l, prev_v5 = self.prev_metrics.get(address, (None, None, None))
        holders = self.holders_by_token.get(address) or self._ws_wallets_to_rows(address, state)
        candles = list(self.candles.get(address, []))

        return TokenSnapshot(
            timestamp=ts,
            card=OutsideCard(
                symbol=symbol,
                name=name,
                address=address,
                age_minutes=round(age_min, 2),
                volume_usd=max(vol_total, vol_5m),
                market_cap_usd=mc_usd,
                holders=holders_cnt if holders_cnt > 0 else len(holders),
                active_viewers=viewers,
                dev_sold=(dev_pct <= 0.05),
                top10_pct=top10_pct,
                snipers_count=snipers_cnt,
                snipers_pct=snipers_pct,
                insiders_pct=insiders_pct,
                bundlers_or_fresh_pct=max(bundles_pct, fresh_pct),
                dev_migrated=dev_migrated,
                dev_total_tokens=dev_total,
                pro_holders=pro_holders,
                is_likely_scam=bool(state.get("isLikelyScam", False)),
                curve_progress=_pick_float(state, ("curveProgress",)),
                app_vol_count=app_vol_count,
                age_verified=age_verified,
            ),
            security=SecurityPanel(
                vol_5m_usd=vol_5m,
                buys_count=buys_cnt,
                buys_usd=buys_usd,
                sells_count=sells_cnt,
                sells_usd=sells_usd,
                net_vol_usd=net_vol,
                liquidity_usd=liq_usd,
                top10_pct=top10_pct,
                dev_holding_pct=dev_pct,
                snipers_pct=snipers_pct,
                snipers_count=snipers_cnt,
                insiders_pct=insiders_pct,
                bundles_pct=bundles_pct,
                burned_liq_pct=100.0 if state.get("lpBurned", True) else 0.0,
                fresh_buys=fresh_buys,
                fresh_holding_pct=fresh_pct,
                mint_auth=bool(state.get("mintAuthority", False)),
                freeze_auth=bool(state.get("everFreezable", False) or state.get("freezeAuthority", False)),
            ),
            holders=holders,
            candles=candles,
            prev_holders=prev_h if prev_h and prev_h > 0 else None,
            prev_liquidity_usd=prev_l if prev_l and prev_l > 0 else None,
            prev_vol_5m_usd=prev_v5 if prev_v5 and prev_v5 > 0 else None,
        )


class PadreLiveRunner:
    """Connects over Chrome CDP to stream live Padre WebSocket + DOM updates."""

    def __init__(
        self,
        cdp_port: int = 9222,
        on_snapshot: Optional[Callable[[TokenSnapshot], Awaitable[None]]] = None,
    ) -> None:
        self.cdp_port = cdp_port
        self.on_snapshot = on_snapshot
        self.tracker = LivePadreTracker()
        self.connected = False
        self.target_url = ""
        self.last_error = ""
        self.frames_received = 0

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        msg_id = 0
        while not stop_event.is_set():
            try:
                target = discover_padre_target(self.cdp_port)
                ws_url = target["webSocketDebuggerUrl"]
                self.target_url = target.get("url", "")
                async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
                    self.connected = True
                    self.last_error = ""
                    msg_id += 1
                    await ws.send(json.dumps({"id": msg_id, "method": "Network.enable", "params": {}}))
                    last_dom_poll = 0.0

                    while not stop_event.is_set():
                        now = time.time()
                        if now - last_dom_poll >= 2.5:
                            last_dom_poll = now
                            msg_id += 1
                            await ws.send(
                                json.dumps(
                                    {
                                        "id": msg_id,
                                        "method": "Runtime.evaluate",
                                        "params": {
                                            "expression": DOM_QUICK_ENRICH_JS,
                                            "returnByValue": True,
                                        },
                                    }
                                )
                            )

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        except asyncio.TimeoutError:
                            continue

                        msg = json.loads(raw)
                        if msg.get("method") == "Network.webSocketFrameReceived":
                            self.frames_received += 1
                            payload = msg.get("params", {}).get("response", {}).get("payloadData", "")
                            addrs = self.tracker.ingest_ws_payload(payload, now_ts=time.time())
                            for addr in addrs:
                                snap = self.tracker.build_snapshot(addr)
                                if snap and snap.card.market_cap_usd > 0 and self.on_snapshot:
                                    await self.on_snapshot(snap)
                        elif "result" in msg:
                            val = msg.get("result", {}).get("result", {}).get("value")
                            if isinstance(val, dict) and "url" in val:
                                self.target_url = val.get("url", self.target_url)
                                active_addr = self.tracker.merge_dom_context(val)
                                to_emit: list[str] = []
                                if active_addr:
                                    to_emit.append(active_addr)
                                for a in self.tracker.last_dom_updated_addrs:
                                    if a not in to_emit:
                                        to_emit.append(a)
                                if self.on_snapshot:
                                    for emit_addr in to_emit:
                                        snap = self.tracker.build_snapshot(emit_addr)
                                        if snap and snap.card.market_cap_usd > 0:
                                            await self.on_snapshot(snap)
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                await asyncio.sleep(2.0)


def _is_holders_all_entries(entries: list[Any]) -> bool:
    """Verify `allEntries` comes from Padre Holders table (contains solBalance/fundedBy/fundedAt)."""
    if not isinstance(entries, list) or not entries:
        return False
    return any(
        isinstance(e, (list, tuple))
        and len(e) >= 21
        and (e[18] is not None or e[20] is not None or e[12] is not None)
        for e in entries
    )


class PadreWalletAuditor:
    """Read-only background CDP auditor that opens token pages to read Top 50 Holders."""

    def __init__(
        self,
        cdp_port: int,
        tracker: LivePadreTracker,
        on_audited: Optional[Callable[[str], Awaitable[None]]] = None,
        cooldown_sec: float = 120.0,
        queue_size: int = 40,
        workers: int = 1,
        audit_timeout: float = 70.0,
    ) -> None:
        self.cdp_port = cdp_port
        self.tracker = tracker
        self.on_audited = on_audited
        self.cooldown_sec = cooldown_sec
        self.queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue(maxsize=queue_size)
        self.workers = max(1, int(workers))
        self.audit_timeout = float(audit_timeout)
        self._seq = 0
        self.last_audited: dict[str, float] = {}
        self.queued_or_busy: set[str] = set()
        self.running_count = 0
        self.tabs_closed = 0
        # Monedas que se estan auditando ahora. Cualquier pestana de moneda que
        # no este aqui es una pestana huerfana y se cierra.
        self._active_mints: set[str] = set()
        self.audits_completed = 0
        self.audits_attempted = 0
        self.audits_empty = 0
        self.audits_timeout = 0
        self.audits_error = 0
        self.last_error = ""
        self._last_note = ""
        self._notes: dict[str, str] = {}
        self._empty_ts: dict[str, float] = {}
        self.empty_reasons: dict[str, int] = {}
        self.last_audited_symbol = ""

    def request_audit(self, mint: str, priority: int = 2, now_ts: Optional[float] = None) -> bool:
        if not mint or len(mint) < 25:
            return False
        ts = now_ts if now_ts is not None else time.time()
        last_ts = self.last_audited.get(mint, 0.0)
        cd = min(self.cooldown_sec, 90.0) if priority <= 1 else max(self.cooldown_sec, 180.0)
        if ts - last_ts < cd:
            return False
        # Si la ficha ya fallo antes, no se repite cada 3 minutos: se espera 10.
        # Asi los turnos van a monedas nuevas en vez de a las que no dan datos.
        if priority > 1 and ts - self._empty_ts.get(mint, 0.0) < 600.0:
            return False
        if mint in self.queued_or_busy or self.queue.full():
            return False
        self.queued_or_busy.add(mint)
        self._seq += 1
        try:
            self.queue.put_nowait((int(priority), self._seq, mint))
            return True
        except asyncio.QueueFull:
            self.queued_or_busy.discard(mint)
            return False

    async def _audit_single_mint(self, mint: str) -> int:
        """Audita una moneda. Si la pestana muere o no navega, reintenta una vez."""
        rows, reason = await self._audit_attempt(mint)
        # El motivo puede llevar detalles detras ("nav_fail ERR_ABORTED",
        # "no_entries url=..."): se compara solo la primera palabra. Antes
        # `nav_fail` nunca reintentaba porque el texto no coincidia exacto.
        base_reason = reason.split(" ", 1)[0]
        if rows <= 0 and base_reason in ("tab_dead", "nav_fail", "no_frames"):
            await asyncio.sleep(1.0)
            rows2, reason2 = await self._audit_attempt(mint)
            if rows2 > 0:
                self._notes[mint] = "ok (reintento)"
                return rows2
            reason = f"{reason}->{reason2}"
        self._notes[mint] = reason
        return rows

    async def _audit_attempt(self, mint: str) -> tuple[int, str]:
        def _fetch_browser_ws() -> str:
            raw = urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/version", timeout=3).read()
            return str(json.loads(raw.decode("utf-8"))["webSocketDebuggerUrl"])

        def _fetch_tab_ws(tid: str) -> str:
            raw = urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json", timeout=3).read()
            tabs = json.loads(raw.decode("utf-8"))
            tab = next((t for t in tabs if t.get("id") == tid), None)
            return str(tab["webSocketDebuggerUrl"]) if tab else ""

        browser_ws_url = await asyncio.to_thread(_fetch_browser_ws)
        target_id = ""
        all_entries: list[Any] = []
        bundler_addrs: set[str] = set()
        extra_state: dict[str, Any] = {}

        async with websockets.connect(browser_ws_url, max_size=8 * 1024 * 1024) as bws:
            await bws.send(
                json.dumps(
                    {
                        "id": 1,
                        "method": "Target.createTarget",
                        "params": {
                            # Se abre en blanco y se navega DESPUES de activar la
                            # escucha de red. Si no, el mensaje con los holders
                            # llega antes de estar escuchando y se pierde.
                            "url": "about:blank",
                            "background": True,
                        },
                    }
                )
            )
            while True:
                m = json.loads(await asyncio.wait_for(bws.recv(), timeout=5.0))
                if m.get("id") == 1:
                    target_id = str(m.get("result", {}).get("targetId") or "")
                    break
            if not target_id:
                return 0, "no_target"

            try:
                tab_ws_url = await asyncio.to_thread(_fetch_tab_ws, target_id)
                if not tab_ws_url:
                    return 0, "no_tab_ws"

                async with websockets.connect(tab_ws_url, max_size=16 * 1024 * 1024) as tws:
                    await tws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
                    # Chrome frena las pestanas de fondo: congela sus temporizadores
                    # y la ficha no termina de cargar. Estas dos ordenes la hacen
                    # creer que esta en primer plano, sin robar el foco al usuario.
                    await tws.send(
                        json.dumps(
                            {
                                "id": 3,
                                "method": "Emulation.setFocusEmulationEnabled",
                                "params": {"enabled": True},
                            }
                        )
                    )
                    await tws.send(json.dumps({"id": 4, "method": "Page.enable", "params": {}}))
                    await tws.send(
                        json.dumps(
                            {
                                "id": 5,
                                "method": "Page.setWebLifecycleState",
                                "params": {"state": "active"},
                            }
                        )
                    )
                    await tws.send(
                        json.dumps(
                            {
                                "id": 2,
                                "method": "Page.navigate",
                                "params": {"url": f"https://trade.padre.gg/trade/solana/{mint}"},
                            }
                        )
                    )
                    t0 = time.time()
                    click_attempts = 0
                    # La pestana puede decir "Holders", "Holders (50)" o "Top Traders".
                    # Antes solo se buscaba "Holders (numero)", por eso muchas auditorias salian vacias.
                    click_js = r"""(() => {
                      const els = Array.from(document.querySelectorAll("button, [role='tab'], div, span"));
                      const cands = els.filter(el => {
                        const t = (el.innerText || "").replace(/\s+/g, " ").trim();
                        return el.children.length <= 3 && (/^Holders\b/i.test(t) || /^Top Traders\b/i.test(t));
                      });
                      const next = cands.find(el => !el.dataset.auditClicked);
                      if (next) {
                        next.dataset.auditClicked = "1";
                        next.click();
                        return (next.innerText || "").trim().slice(0, 20);
                      }
                      return "NOT_FOUND";
                    })()"""
                    # Medido: la lista de 50 holders llega sola a los 4-9 s despues
                    # de abrir la ficha. A veces la pagina tarda y no llega hasta
                    # los 15-18 s, asi que la ventana es de 20 s.
                    # Los clics solo se usan si no llega nada: si se pulsa mientras
                    # carga, la propia pagina reenvia la lista vacia y la rompe.
                    reloaded = False
                    nav_error = ""
                    frames_seen = 0
                    reason = "no_entries"
                    # Que contesto la pagina al clic de "Holders": sirve para
                    # saber si la pestana carga bien y el clic falla (NOT_FOUND)
                    # o si el problema es que Padre no manda la lista.
                    click_note = ""

                    while time.time() - t0 < 26.0:
                        elapsed = time.time() - t0
                        # Si a los 12 s no hay lista, se recarga la ficha una vez.
                        # Medido: la recarga arregla las paginas que se quedan a medias.
                        if elapsed >= 12.0 and not reloaded and not all_entries:
                            reloaded = True
                            await tws.send(
                                json.dumps({"id": 90, "method": "Page.reload", "params": {}})
                            )
                        if (
                            (click_attempts == 0 and elapsed >= 7.0)
                            or (click_attempts == 1 and elapsed >= 17.0)
                        ) and not all_entries:
                            click_attempts += 1
                            await tws.send(
                                json.dumps(
                                    {
                                        "id": 10 + click_attempts,
                                        "method": "Runtime.evaluate",
                                        "params": {"expression": click_js, "returnByValue": True},
                                    }
                                )
                            )
                        try:
                            raw = await asyncio.wait_for(tws.recv(), timeout=0.4)
                        except asyncio.TimeoutError:
                            if all_entries and elapsed >= 3.2:
                                break
                            continue
                        msg = json.loads(raw)
                        if msg.get("id") == 2 and msg.get("error"):
                            nav_error = str(msg["error"].get("message") or "navegacion fallida")
                            continue
                        if msg.get("id") in (11, 12):
                            if msg.get("error"):
                                click_note = "click_error"
                            else:
                                _v = ((msg.get("result") or {}).get("result") or {}).get("value")
                                if isinstance(_v, str):
                                    click_note = _v.strip()[:20]
                            continue
                        if msg.get("method") != "Network.webSocketFrameReceived":
                            continue
                        frames_seen += 1
                        b64 = msg.get("params", {}).get("response", {}).get("payloadData", "")
                        dec = decode_msgpack_frame(b64)
                        if not isinstance(dec, list) or len(dec) < 3 or not isinstance(dec[2], dict):
                            continue
                        p = dec[2]
                        if "zeroBlockAddresses" in p and isinstance(p["zeroBlockAddresses"], list):
                            bundler_addrs.update(str(a) for a in p["zeroBlockAddresses"] if a)
                        snap_node = p.get("snapshot") if isinstance(p.get("snapshot"), dict) else None
                        upd_node = p.get("update") if isinstance(p.get("update"), dict) else None
                        for node in (snap_node, upd_node):
                            if not node:
                                continue
                            if "allEntries" in node and _is_holders_all_entries(node["allEntries"]):
                                all_entries = node["allEntries"]
                            for gk in (
                                "totalHolders",
                                "totalProHolders",
                                "liquidityInUsdUi",
                                "burnedLiquidityPcnt",
                                "basePriceInUsdUi",
                                "isLikelyScam",
                            ):
                                if gk in node and node[gk] is not None:
                                    extra_state[gk] = node[gk]
                            gaze = node.get("pumpFunGaze")
                            if isinstance(gaze, dict):
                                for pk in (
                                    "bundlesHoldingPcnt",
                                    "snipersHoldingPcnt",
                                    "freshWalletsHoldingPcnt",
                                    "insidersHoldingPcnt",
                                    "top10HoldingPcnt",
                                    "devHoldingPcnt",
                                ):
                                    if pk in gaze and gaze[pk] is not None:
                                        extra_state[pk] = gaze[pk]
                        if all_entries and elapsed >= 5.0:
                            break
                    if not all_entries:
                        if nav_error:
                            reason = f"nav_fail {nav_error[:40]}"
                        elif frames_seen == 0:
                            reason = "no_frames"
                        try:
                            await tws.send(
                                json.dumps(
                                    {
                                        "id": 77,
                                        "method": "Runtime.evaluate",
                                        "params": {"expression": "location.href", "returnByValue": True},
                                    }
                                )
                            )
                            while True:
                                m = json.loads(await asyncio.wait_for(tws.recv(), timeout=2.0))
                                if m.get("id") == 77:
                                    url_now = str(
                                        m.get("result", {}).get("result", {}).get("value", "")
                                    )
                                    if reason == "no_entries":
                                        reason = (
                                            f"no_entries url={url_now[-24:] or 'vacia'}"
                                            f" cl={click_note or '-'}"
                                        )
                                    break
                        except Exception:
                            reason = "tab_dead"
            finally:
                if target_id:
                    # Cierre por HTTP y sin await: se ejecuta tambien si la
                    # auditoria se cancela por timeout. Antes las pestanas
                    # se quedaban abiertas.
                    try:
                        urllib.request.urlopen(
                            f"http://127.0.0.1:{self.cdp_port}/json/close/{target_id}", timeout=3
                        ).read()
                    except Exception:
                        pass

        if all_entries:
            rows = self.tracker.ingest_holders_snapshot(
                mint,
                all_entries,
                bundler_addrs=bundler_addrs or None,
                extra_state=extra_state or None,
                now_ts=time.time(),
            )
            return len(rows), "ok"
        return 0, reason

    def stats(self) -> dict[str, Any]:
        return {
            "workers": self.workers,
            "queued": self.queue.qsize(),
            "queue_max": self.queue.maxsize,
            "in_progress": self.running_count,
            "busy_total": len(self.queued_or_busy),
            "orphan_tabs_closed": self.tabs_closed,
            "attempted": self.audits_attempted,
            "completed": self.audits_completed,
            "empty": self.audits_empty,
            "timeout": self.audits_timeout,
            "error": self.audits_error,
            "last_error": self.last_error,
            "last_symbol": self.last_audited_symbol,
            "empty_reasons": dict(
                sorted(self.empty_reasons.items(), key=lambda kv: -kv[1])[:5]
            ),
        }

    async def _worker(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                _prio, _seq, mint = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            self.audits_attempted += 1
            self.running_count += 1
            self._active_mints.add(mint)
            try:
                cnt = await asyncio.wait_for(self._audit_single_mint(mint), timeout=self.audit_timeout)
                if cnt > 0:
                    self.audits_completed += 1
                    st = self.tracker.tokens.get(mint, {})
                    self.last_audited_symbol = str(st.get("symbol") or mint[:6])
                    if self.on_audited:
                        await self.on_audited(mint)
                else:
                    self.audits_empty += 1
                    self._empty_ts[mint] = time.time()
                    note = self._notes.get(mint, "")
                    key = note.split()[0] if note else "sin_nota"
                    self.empty_reasons[key] = self.empty_reasons.get(key, 0) + 1
                    self.last_error = f"sin holders en {mint[:8]} {note[-45:]}".strip()
            except asyncio.TimeoutError:
                self.audits_timeout += 1
                self.last_error = f"timeout de auditoria en {mint[:8]}"
                # Un timeout tambien es un fallo de la ficha: se le da el mismo
                # descanso de 10 min que a una vacia. Si no, las mismas monedas
                # dificiles se reintentan cada 3 min y ocupan a los 4 auditores.
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.audits_error += 1
                self.last_error = f"{type(e).__name__}: {e}"
            finally:
                self._active_mints.discard(mint)
                self.running_count = max(0, self.running_count - 1)
                self.last_audited[mint] = time.time()
                self.queued_or_busy.discard(mint)
                self.queue.task_done()

    async def close_orphan_tabs(self) -> int:
        """Cierra pestanas de moneda que ya no pertenecen a ninguna auditoria.

        A veces Chrome crea la pestana y la auditoria se cancela antes de saber
        su identificador. Esa pestana se queda abierta. Aqui se limpian.
        """

        def _list_tabs() -> list[dict[str, Any]]:
            raw = urllib.request.urlopen(
                f"http://127.0.0.1:{self.cdp_port}/json", timeout=4
            ).read()
            return json.loads(raw.decode("utf-8"))

        def _close(tid: str) -> bool:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.cdp_port}/json/close/{tid}", timeout=3
                ).read()
                return True
            except Exception:  # noqa: BLE001
                return False

        try:
            tabs = await asyncio.to_thread(_list_tabs)
        except Exception:  # noqa: BLE001
            return 0

        closed = 0
        for tab in tabs:
            if tab.get("type") != "page":
                continue
            url = str(tab.get("url") or "")
            if "/trade/solana/" not in url:
                continue
            # La direccion puede llevar ?ref=... o #... detras del mint. Si se
            # corta tal cual, no coincide con la moneda en curso y se cierra la
            # pestana de una auditoria viva.
            path = urlparse(url).path
            mint = path.rsplit("/trade/solana/", 1)[-1].strip("/")
            if not mint:
                continue
            if mint in self._active_mints:
                continue
            if any(a.startswith(mint) or mint.startswith(a) for a in self._active_mints):
                continue
            if await asyncio.to_thread(_close, str(tab.get("id") or "")):
                closed += 1
        if closed:
            self.tabs_closed += closed
        return closed

    async def _janitor(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                pass
            if stop_event.is_set():
                break
            try:
                await self.close_orphan_tabs()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        tasks = [asyncio.create_task(self._worker(stop_event)) for _ in range(self.workers)]
        tasks.append(asyncio.create_task(self._janitor(stop_event)))
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            raise
