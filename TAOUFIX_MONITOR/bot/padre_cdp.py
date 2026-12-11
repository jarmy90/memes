from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

import requests
import websockets

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.logger import log_evaluation
from bot.models import (
    Candle,
    EvaluationResult,
    HolderRow,
    OutsideCard,
    SecurityPanel,
    TokenSnapshot,
)
from bot.scoring import ConditionalProbabilityEngine

INSPECT_OUT_PATH = WORKSPACE_DIR / "data" / "padre_inspect.json"

DOM_INSPECT_JS = r"""
(() => {
  const url = location.href;
  const title = document.title;
  const bodyLines = (document.body.innerText || "")
    .split(/\r?\n/)
    .map(s => s.trim())
    .filter(Boolean)
    .slice(0, 260);

  const tables = Array.from(document.querySelectorAll("table, [role='table']")).slice(0, 5).map((tbl, idx) => {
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
    return { index: idx, headers, row_count: rows.length, rows };
  });

  const interestingSelectors = Array.from(
    document.querySelectorAll("[class*='holder'], [class*='security'], [class*='token'], [class*='trade'], [data-testid]")
  )
    .slice(0, 80)
    .map(el => ({
      tag: el.tagName.toLowerCase(),
      testid: el.getAttribute("data-testid"),
      cls: (el.className || "").toString().slice(0, 120),
      text: (el.innerText || "").replace(/\s+/g, " ").trim().slice(0, 140),
    }));

  return { url, title, bodyLines, tables, interestingSelectors };
})()
"""


def parse_compact_usd(text: str) -> float:
    """Parse values like '$7.5K', '+$1.49K', '$199.5', '-$2.42', '$1.2M'."""
    if not text:
        return 0.0
    clean = text.replace(",", "").replace(" ", "")
    m = re.search(r"([+-]?)\$?([0-9]+(?:\.[0-9]+)?)([KMBkmb]?)", clean)
    if not m:
        return 0.0
    sign = -1.0 if m.group(1) == "-" else 1.0
    val = float(m.group(2))
    suffix = m.group(3).upper()
    mult = {"": 1.0, "K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}.get(suffix, 1.0)
    return sign * val * mult


def parse_pct(text: str) -> float:
    m = re.search(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*%", text or "")
    return float(m.group(1)) if m else 0.0


def parse_age_hours(text: str) -> Optional[float]:
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(s|m|h|d|mo)\b", (text or "").lower())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    factors = {"s": 1 / 3600, "m": 1 / 60, "h": 1.0, "d": 24.0, "mo": 720.0}
    return round(val * factors[unit], 3)


def discover_padre_target(port: int = 9222) -> dict[str, Any]:
    """Find the active trade.padre.gg / padre.gg Trenches page target via Chrome CDP HTTP API."""
    resp = requests.get(f"http://127.0.0.1:{port}/json", timeout=4)
    resp.raise_for_status()
    targets = resp.json()
    pages = [t for t in targets if t.get("type") == "page"]
    for t in pages:
        url = (t.get("url") or "").lower()
        if "padre.gg" in url and "/trenches" in url:
            return t
    for t in pages:
        url = (t.get("url") or "").lower()
        if "padre.gg" in url and "/trade/" not in url:
            return t
    for t in pages:
        url = (t.get("url") or "").lower()
        if "padre.gg" in url:
            return t
    if pages:
        return pages[0]
    raise RuntimeError(f"No Chrome page targets found on port {port}.")


class CDPClient:
    """Minimal read-only Chrome DevTools Protocol client using websockets."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._msg_id = 0

    async def _send_cmd(
        self, ws: websockets.WebSocketClientProtocol, method: str, params: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        self._msg_id += 1
        cmd_id = self._msg_id
        await ws.send(json.dumps({"id": cmd_id, "method": method, "params": params or {}}))
        while True:
            raw = await ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == cmd_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error on {method}: {msg['error']}")
                return msg.get("result", {})

    async def eval_js(self, expression: str) -> Any:
        async with websockets.connect(self.ws_url, max_size=16 * 1024 * 1024) as ws:
            res = await self._send_cmd(
                ws,
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True, "awaitPromise": True},
            )
            return res.get("result", {}).get("value")

    async def inspect_session(self, network_seconds: int = 10) -> dict[str, Any]:
        """Dump DOM structure + capture WebSocket/XHR URLs for selector calibration."""
        ws_frames: list[dict[str, Any]] = []
        http_urls: list[str] = []

        async with websockets.connect(self.ws_url, max_size=16 * 1024 * 1024) as ws:
            await self._send_cmd(ws, "Network.enable")
            dom_res = await self._send_cmd(
                ws,
                "Runtime.evaluate",
                {"expression": DOM_INSPECT_JS, "returnByValue": True, "awaitPromise": True},
            )
            dom_data = dom_res.get("result", {}).get("value", {})

            deadline = time.monotonic() + network_seconds
            while time.monotonic() < deadline:
                remaining = max(0.2, deadline - time.monotonic())
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                msg = json.loads(raw)
                method = msg.get("method")
                params = msg.get("params", {})
                if method == "Network.webSocketFrameReceived":
                    payload = params.get("response", {}).get("payloadData", "")
                    if len(ws_frames) < 40:
                        ws_frames.append({"len": len(payload), "sample": payload[:280]})
                elif method == "Network.requestWillBeSent":
                    req_url = params.get("request", {}).get("url", "")
                    if req_url and len(http_urls) < 60 and req_url not in http_urls:
                        http_urls.append(req_url)

        return {
            "captured_at": time.time(),
            "dom": dom_data,
            "http_urls": http_urls,
            "ws_frame_samples": ws_frames,
        }


def parse_dom_dump_to_snapshot(dom: dict[str, Any]) -> TokenSnapshot:
    """Resilient generic parser converting Padre DOM dump into a TokenSnapshot."""
    lines: list[str] = dom.get("bodyLines", [])
    joined = "\n".join(lines)
    url = dom.get("url", "")

    addr_match = re.search(r"([1-9A-HJ-NP-Za-km-z]{32,44})", url)
    address = addr_match.group(1) if addr_match else ""
    title = dom.get("title", "")
    symbol_match = re.match(r"([A-Za-z0-9_$-]{2,15})", title.strip())
    symbol = symbol_match.group(1) if symbol_match else "TOKEN"

    def _find_after(label_regex: str) -> str:
        for i, line in enumerate(lines):
            if re.search(label_regex, line, re.IGNORECASE):
                if i + 1 < len(lines):
                    return lines[i + 1]
        return ""

    def _find_before(label_regex: str) -> str:
        for i, line in enumerate(lines):
            if re.search(label_regex, line, re.IGNORECASE):
                if i > 0:
                    return lines[i - 1]
        return ""

    mc_match = re.search(r"\bMC\b[:\s]*(\$?[0-9.,]+[KMB]?)", joined, re.IGNORECASE)
    mc_usd = parse_compact_usd(mc_match.group(1)) if mc_match else 0.0

    vol_5m = parse_compact_usd(_find_after(r"^5M\s*Vol$"))
    net_vol = parse_compact_usd(_find_after(r"^Net\s*Vol\.?$"))
    top10_pct = parse_pct(_find_before(r"^Top\s*10\s*H\.?$") or _find_after(r"^Top\s*10\s*H\.?$"))
    dev_pct = parse_pct(_find_before(r"^Dev\s*holding$") or _find_after(r"^Dev\s*holding$"))
    snipers_raw = _find_before(r"^Snipers$") or _find_after(r"^Snipers$")
    snipers_pct = parse_pct(snipers_raw)
    snipers_cnt_m = re.search(r"\|\s*([0-9]+)", snipers_raw)
    snipers_cnt = int(snipers_cnt_m.group(1)) if snipers_cnt_m else 0
    insiders_pct = parse_pct(_find_before(r"^Insiders\s*H\.?$"))
    bundles_pct = parse_pct(_find_before(r"^Bundles\s*H\.?$"))
    burned_liq = parse_pct(_find_before(r"^Burned\s*Liq\.?$"))
    fresh_buys_raw = _find_before(r"^Fresh\s*buys$")
    fresh_buys = int(re.search(r"([0-9]+)", fresh_buys_raw).group(1)) if re.search(r"([0-9]+)", fresh_buys_raw) else 0
    fresh_holding_pct = parse_pct(_find_before(r"^Fresh\s*holding$"))
    mint_auth = (_find_before(r"^Mint\s*Auth\.?$") or "").lower() == "yes"
    freeze_auth = (_find_before(r"^Freeze\s*Auth\.?$") or "").lower() == "yes"
    pro_vol_1h = parse_pct(_find_before(r"^Pro\s*Vol\.?\s*1h$"))

    holders: list[HolderRow] = []
    for tbl in dom.get("tables", []):
        headers_joined = " ".join(tbl.get("headers", [])).lower()
        if "bought" in headers_joined or "remaining" in headers_joined or "funded" in headers_joined:
            for r_idx, cells in enumerate(tbl.get("rows", []), start=1):
                if len(cells) < 5:
                    continue
                addr_cell = cells[0]
                is_pool = "pool" in addr_cell.lower()
                bought_cell = cells[2] if len(cells) > 2 else ""
                sold_cell = cells[3] if len(cells) > 3 else ""
                pnl_cell = cells[4] if len(cells) > 4 else ""
                rem_cell = cells[6] if len(cells) > 6 else ""
                funded_cell = cells[7] if len(cells) > 7 else ""

                avg_mc_m = re.search(r"\((\$[0-9.,]+[KMB]?)\)", bought_cell)
                bought_avg_mc = parse_compact_usd(avg_mc_m.group(1)) if avg_mc_m else 0.0
                rem_pct = parse_pct(rem_cell)
                cluster_m = re.match(r"^\s*([0-9]+)\s+", funded_cell)

                holders.append(
                    HolderRow(
                        rank=r_idx,
                        address=addr_cell[:48],
                        is_pool=is_pool,
                        bought_usd=parse_compact_usd(bought_cell),
                        bought_avg_mc_usd=bought_avg_mc,
                        sold_usd=parse_compact_usd(sold_cell),
                        unrealized_pnl_usd=parse_compact_usd(pnl_cell),
                        remaining_usd=parse_compact_usd(rem_cell),
                        remaining_pct=rem_pct,
                        funded_by=funded_cell[:48],
                        funded_age_hours=parse_age_hours(funded_cell),
                        funded_cluster_size=int(cluster_m.group(1)) if cluster_m else 1,
                    )
                )
            break

    return TokenSnapshot(
        timestamp=time.time(),
        card=OutsideCard(
            symbol=symbol,
            address=address,
            volume_usd=vol_5m,
            market_cap_usd=mc_usd,
            holders=len(holders),
            dev_sold=(dev_pct == 0.0),
            top10_pct=top10_pct,
            snipers_count=snipers_cnt,
            snipers_pct=snipers_pct,
            insiders_pct=insiders_pct,
        ),
        security=SecurityPanel(
            vol_5m_usd=vol_5m,
            net_vol_usd=net_vol,
            top10_pct=top10_pct,
            dev_holding_pct=dev_pct,
            snipers_pct=snipers_pct,
            snipers_count=snipers_cnt,
            insiders_pct=insiders_pct,
            bundles_pct=bundles_pct,
            burned_liq_pct=burned_liq,
            fresh_buys=fresh_buys,
            fresh_holding_pct=fresh_holding_pct,
            mint_auth=mint_auth,
            freeze_auth=freeze_auth,
            pro_vol_1h_pct=pro_vol_1h,
        ),
        holders=holders,
    )


def print_evaluation(res: EvaluationResult) -> None:
    print("\n" + "=" * 72)
    print(f"TOKEN: {res.symbol} ({res.address or 'sin-address'})")
    print(f"DECISIÓN: {res.decision}  |  PROBABILIDAD: {res.probability * 100:.1f}%  |  MODO: {res.mode}")
    if res.hard_vetoes:
        print("VETO DURO:", "; ".join(res.hard_vetoes))
    if res.liquidity_zone:
        lz = res.liquidity_zone
        print(
            f"ZONA LIQUIDEZ (Morada): ${lz.mc_low:,.0f} – ${lz.mc_high:,.0f} "
            f"(fuerza={lz.strength:.2f}, mechas={lz.wick_touches}, {lz.source_note})"
        )
    print("-" * 72)
    for b in res.blocks:
        print(f"  {b.name:<36} -> {b.score_0_100:5.1f}/100 (Δ={b.raw_delta_log_odds:+.2f})")
        for s in b.signals:
            print(f"      [+] {s}")
        for w in b.warnings:
            print(f"      [!] {w}")
    wa = res.wallet_audit
    print(
        f"  AUDITORÍA WALLETS ({wa['total_audited']} filas): "
        f"Reales={wa['organic_real_count']} (CEX={wa['real_cex_wallets']}) | "
        f"Bought=0={wa['zero_buy_wallets']} | Clusters={wa['cluster_wallets']} | "
        f"Clones={wa['cloned_buy_pairs']} pares | Fresh={wa['fresh_wallets']}"
    )
    print("=" * 72)


def build_demo_snapshots() -> list[tuple[str, TokenSnapshot]]:
    """Build offline demo scenarios including exact TTTX screenshot + Mode 4A + Mode 4B."""
    # 1. Exact TTTX data from the user's 3 screenshots
    tttx = TokenSnapshot(
        timestamp=time.time(),
        card=OutsideCard(
            symbol="TTTX",
            name="Tung Tung Tung Ecstacy",
            address="5Ay...pump",
            age_minutes=5.0,
            volume_usd=7500.0,
            market_cap_usd=7000.0,
            holders=50,
            active_viewers=16,
            dev_sold=True,
            top10_pct=22.0,
            snipers_count=4,
            snipers_pct=0.0,
            insiders_pct=0.0,
            bundlers_or_fresh_pct=2.75,
            dev_migrated=12,
            dev_total_tokens=332,
        ),
        security=SecurityPanel(
            vol_5m_usd=6180.0,
            buys_count=131,
            buys_usd=3840.0,
            sells_count=65,
            sells_usd=2340.0,
            net_vol_usd=1490.0,
            liquidity_usd=6930.0,
            top10_pct=22.4,
            dev_holding_pct=0.0,
            snipers_pct=0.0,
            snipers_count=4,
            insiders_pct=0.0,
            bundles_pct=0.0,
            burned_liq_pct=100.0,
            fresh_buys=18,
            fresh_holding_pct=4.0,
            mint_auth=False,
            freeze_auth=False,
            pro_vol_1h_pct=23.0,
        ),
        holders=[
            HolderRow(1, "PUMPFUN POOL", is_pool=True, sol_balance=0.002, remaining_usd=6930.0, remaining_pct=40.0),
            HolderRow(2, "71MT..epj", sol_balance=16.21, bought_usd=30.42, bought_avg_mc_usd=6970, unrealized_pnl_usd=44.78, remaining_usd=75.20, remaining_pct=0.4, funded_by="9Retn..lw5r", funded_age_hours=0.53),
            HolderRow(3, "EjQb..8SE", is_sniper=True, sol_balance=0.499, bought_usd=45.63, bought_avg_mc_usd=18200, unrealized_pnl_usd=-2.42, remaining_usd=43.21, remaining_pct=0.3, funded_by="BuW7w..apaG", funded_age_hours=4.0),
            HolderRow(4, "582o..9S7", sol_balance=4.686, bought_usd=26.96, bought_avg_mc_usd=3870, sold_usd=19.76, sold_avg_mc_usd=18900, unrealized_pnl_usd=94.81, remaining_usd=102.01, remaining_pct=0.6, funded_by="Axiom..Ubnc", funded_age_hours=48.0),
            HolderRow(5, "3Yqe..1pt", sol_balance=16.64, bought_usd=27.41, bought_avg_mc_usd=8040, unrealized_pnl_usd=31.33, remaining_usd=58.74, remaining_pct=0.3, funded_by="Kraken", funded_age_hours=120.0),
            HolderRow(6, "Fkob..qiC", sol_balance=21.3, bought_usd=27.41, bought_avg_mc_usd=7950, unrealized_pnl_usd=32.04, remaining_usd=59.45, remaining_pct=0.3, funded_by="Kraken", funded_age_hours=120.0),
            HolderRow(7, "CpEX..D9N", sol_balance=14.13, bought_usd=56.09, bought_avg_mc_usd=5470, unrealized_pnl_usd=120.58, remaining_usd=176.68, remaining_pct=1.0, funded_by="BwX3h..TVaj", funded_age_hours=144.0),
            HolderRow(8, "midtermdevv", label="midtermdevv", sol_balance=5.772, bought_usd=199.5, bought_avg_mc_usd=5640, unrealized_pnl_usd=409.81, remaining_usd=609.32, remaining_pct=3.5, funded_by="FHpcN..7wCT", funded_age_hours=264.0),
            HolderRow(9, "7Cdp..iPa", sol_balance=8.43, bought_usd=0.0, unrealized_pnl_usd=65.43, remaining_usd=65.43, remaining_pct=0.4, funded_by="CZISS..RJCw", funded_age_hours=288.0, funded_cluster_size=2),
            HolderRow(10, "9QZb..RaG", sol_balance=8.163, bought_usd=0.0, unrealized_pnl_usd=64.30, remaining_usd=64.30, remaining_pct=0.4, funded_by="CZISS..RJCw", funded_age_hours=288.0, funded_cluster_size=2),
            HolderRow(11, "G9Pv..k4F", sol_balance=0.0, bought_usd=0.0, unrealized_pnl_usd=64.77, remaining_usd=64.77, remaining_pct=0.4, funded_by="Binance", funded_age_hours=336.0),
            HolderRow(12, "AEdn..ygk", sol_balance=81.45, bought_usd=65.07, bought_avg_mc_usd=6860, sold_usd=35.53, sold_avg_mc_usd=7150, unrealized_pnl_usd=48.41, remaining_usd=77.94, remaining_pct=0.5, funded_by="Binance", funded_age_hours=528.0),
            HolderRow(13, "5F3x..Zxc", sol_balance=0.139, bought_usd=30.46, bought_avg_mc_usd=8520, unrealized_pnl_usd=31.16, remaining_usd=61.61, remaining_pct=0.4, funded_by="Coinbase", funded_age_hours=720.0),
            HolderRow(14, "ChCx..QwW", sol_balance=0.0, bought_usd=29.07, bought_avg_mc_usd=7470, unrealized_pnl_usd=38.03, remaining_usd=67.09, remaining_pct=0.4, funded_by="Cc5M6..Rnfc", funded_age_hours=720.0),
        ],
    )

    # 2. Mode 4B Scenario: Extended above Purple Liquidity Zone -> Wait, then Pullback -> Enter
    organic_holders = [
        HolderRow(1, "PUMPFUN POOL", is_pool=True, remaining_usd=13500.0, remaining_pct=35.0),
        HolderRow(2, "w1", sol_balance=18.0, bought_usd=120, bought_avg_mc_usd=10500, unrealized_pnl_usd=80, remaining_usd=200, funded_by="Binance", funded_age_hours=240),
        HolderRow(3, "w2", sol_balance=12.0, bought_usd=245, bought_avg_mc_usd=11200, unrealized_pnl_usd=150, remaining_usd=395, funded_by="Coinbase", funded_age_hours=400),
        HolderRow(4, "w3", sol_balance=9.5, bought_usd=88, bought_avg_mc_usd=10800, unrealized_pnl_usd=40, remaining_usd=128, funded_by="Kraken", funded_age_hours=180),
        HolderRow(5, "w4", sol_balance=32.0, bought_usd=310, bought_avg_mc_usd=11600, unrealized_pnl_usd=210, remaining_usd=520, funded_by="Bitget", funded_age_hours=310),
        HolderRow(6, "w5", label="solwhale", sol_balance=45.0, bought_usd=430, bought_avg_mc_usd=11000, unrealized_pnl_usd=300, remaining_usd=730, funded_by="OKX", funded_age_hours=500),
        HolderRow(7, "w6", sol_balance=8.2, bought_usd=155, bought_avg_mc_usd=12100, unrealized_pnl_usd=95, remaining_usd=250, funded_by="Binance", funded_age_hours=140),
        HolderRow(8, "w7", sol_balance=7.1, bought_usd=64, bought_avg_mc_usd=10200, unrealized_pnl_usd=35, remaining_usd=99, funded_by="Axiom", funded_age_hours=96),
    ]
    candles_purple = [
        Candle(1, 9500, 12800, 10200, 11800, 3000),
        Candle(2, 11800, 13100, 10400, 11400, 3500),
        Candle(3, 11400, 12900, 10600, 12100, 4200),
        Candle(4, 12100, 14500, 10500, 14200, 6000),
        Candle(5, 14200, 21000, 14000, 20500, 12000),
        Candle(6, 20500, 28000, 19800, 27200, 16000),
    ]

    extended_purple = TokenSnapshot(
        timestamp=time.time(),
        card=OutsideCard(
            symbol="MORADO_EXT",
            name="Purple Zone Demo Extended",
            address="DemoExt111",
            age_minutes=9.0,
            volume_usd=42000.0,
            market_cap_usd=27200.0,
            holders=210,
            dev_sold=True,
            top10_pct=21.0,
        ),
        security=SecurityPanel(
            vol_5m_usd=28000.0,
            buys_usd=17500.0,
            sells_usd=10500.0,
            net_vol_usd=7000.0,
            liquidity_usd=13500.0,
            top10_pct=21.0,
            dev_holding_pct=0.0,
            snipers_pct=1.2,
            bundles_pct=4.0,
            burned_liq_pct=100.0,
            fresh_buys=12,
            fresh_holding_pct=4.5,
            pro_vol_1h_pct=34.0,
        ),
        holders=organic_holders,
        candles=candles_purple,
        prev_holders=185,
        prev_liquidity_usd=12800.0,
    )

    pullback_purple = TokenSnapshot(
        timestamp=time.time(),
        card=OutsideCard(
            symbol="MORADO_PULLBACK",
            name="Purple Zone Demo Pullback",
            address="DemoPull222",
            age_minutes=11.0,
            volume_usd=48000.0,
            market_cap_usd=11200.0,
            holders=205,
            dev_sold=True,
            top10_pct=21.0,
        ),
        security=extended_purple.security,
        holders=organic_holders,
        candles=candles_purple + [Candle(7, 27200, 27400, 10900, 11200, 9000)],
        prev_holders=210,
        prev_liquidity_usd=13500.0,
    )

    return [
        ("Captura TTTX real", tttx),
        ("Modo 4B extendido (esperar rectángulo morado)", extended_purple),
        ("Modo 4B tocando rectángulo morado (entrar)", pullback_purple),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Chrome CDP Padre connector & 4-block evaluator.")
    parser.add_argument("--port", type=int, default=9222, help="Chrome remote debugging port (default: 9222).")
    parser.add_argument("--inspect", action="store_true", help="Inspect active Padre tab DOM + network to data/padre_inspect.json.")
    parser.add_argument("--watch", action="store_true", help="Continuously read Padre DOM and score active token.")
    parser.add_argument("--interval", type=float, default=5.0, help="Polling interval in seconds for --watch (default: 5.0).")
    parser.add_argument("--demo", action="store_true", help="Run offline demo scenarios (including TTTX screenshot & Purple Zone).")
    args = parser.parse_args()

    engine = ConditionalProbabilityEngine()

    if args.demo:
        for label, snap in build_demo_snapshots():
            print(f"\n>>> Escenario: {label}")
            res = engine.evaluate(snap)
            print_evaluation(res)
            log_evaluation(snap, res, tag="demo")
        print(f"\nDemo registrada en {WORKSPACE_DIR / 'data' / 'evaluations.jsonl'}")
        return 0

    target = discover_padre_target(args.port)
    ws_url = target.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError("Target has no webSocketDebuggerUrl.")
    client = CDPClient(ws_url)

    if args.inspect:
        print(f"Inspeccionando pestaña: {target.get('title')} ({target.get('url')})...")
        data = asyncio.run(client.inspect_session(network_seconds=10))
        INSPECT_OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        INSPECT_OUT_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Inspección guardada en: {INSPECT_OUT_PATH}")
        return 0

    if args.watch:
        print(f"Conectado (solo lectura) a: {target.get('url')} | Intervalo: {args.interval}s (Ctrl+C para salir)")
        prev_holders: Optional[int] = None
        prev_liq: Optional[float] = None
        prev_vol: Optional[float] = None
        try:
            while True:
                dom = asyncio.run(client.eval_js(DOM_INSPECT_JS))
                snap = parse_dom_dump_to_snapshot(dom)
                snap.prev_holders = prev_holders
                snap.prev_liquidity_usd = prev_liq
                snap.prev_vol_5m_usd = prev_vol
                res = engine.evaluate(snap)
                print_evaluation(res)
                log_evaluation(snap, res, tag="watch")
                prev_holders = snap.card.holders
                prev_liq = snap.security.liquidity_usd
                prev_vol = snap.security.vol_5m_usd
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nWatch detenido por el usuario.")
            return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
