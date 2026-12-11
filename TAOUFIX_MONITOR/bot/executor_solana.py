from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import struct
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

from bot.models import TokenSnapshot

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = WORKSPACE_DIR / ".env"
DEFAULT_POSITIONS_PATH = WORKSPACE_DIR / "data" / "live_positions.json"
DEFAULT_EVENTS_PATH = WORKSPACE_DIR / "data" / "live_trades.jsonl"

SOL_MINT = "So11111111111111111111111111111111111111112"
SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
PUMPFUN_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPPORTAL_LOCAL_URL = "https://pumpportal.fun/api/trade-local"
JUPITER_QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"
JUPITER_SWAP_URL = "https://lite-api.jup.ag/swap/v1/swap"
DEXSCREENER_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/{mint}"
_SOL_ZERO_BYTES = b"\x00" * 32
_WSOL_BYTES = bytes(Pubkey.from_string(SOL_MINT))


@dataclass
class SolanaExecutorConfig:
    execution_mode: str = "SIMULADOR"  # SIMULADOR | DRY_RUN_SOLANA | LIVE_SOLANA
    rpc_url: str = ""
    jito_rpc_url: str = ""
    trade_sol: float = 0.06
    hard_max_sol_cap: float = 0.25
    min_sol_reserve_sol: float = 0.05
    max_open_positions: int = 3
    daily_max_loss_sol: float = 0.25
    priority_fee_sol: float = 0.0005
    buy_slippage_pct: float = 15.0
    sell_slippage_pct: float = 25.0
    confirm_timeout_sec: float = 9.0
    kill_switch: bool = False
    close_empty_ata: bool = True
    exit_strategy: str = "v2_mitad_45"  # v2_mitad_45 | v2_aguantar_25


@dataclass
class LivePartialExit:
    timestamp: float
    reason: str
    fraction_of_original: float
    tokens_sold: float
    exit_mc: float
    gross_roi_pct: float
    sol_received: float
    tx_signature: str
    dry_run: bool = False


@dataclass
class LivePosition:
    position_id: str
    symbol: str
    mint: str
    profile: str
    opened_at: float
    entry_mc: float
    current_mc: float
    peak_mc: float
    peak_roi_pct: float
    sol_spent: float
    sol_recovered: float
    initial_token_amount: float
    remaining_token_amount: float
    token_decimals: int = 6
    token_program_id: str = SPL_TOKEN_PROGRAM_ID
    remaining_fraction: float = 1.0
    buy_signature: str = ""
    dry_run: bool = False
    status: str = "OPEN"  # OPEN | CLOSED
    closed_at: Optional[float] = None
    close_reason: str = ""
    last_tick_at: float = 0.0
    ata_closed: bool = False
    exits: list[LivePartialExit] = field(default_factory=list)
    mc_history: list[list[float]] = field(default_factory=list)


@dataclass
class ExecutionEvent:
    timestamp: float
    action: str
    symbol: str
    mint: str
    mode: str
    ok: bool
    signature: str
    sol_delta: float
    latency_ms: float
    detail: str


def _sanitize_error(msg: str) -> str:
    """Redact RPC API keys from exception/error strings before storing or displaying."""
    return re.sub(r"api-key=[A-Za-z0-9\-_]+", "api-key=***", str(msg or ""))


def _pick_best_dexscreener_mc(pairs: list[dict[str, Any]]) -> float:
    """Pick the most trustworthy Solana MC, ignoring <$500 ghost pools (e.g. $1.19 Meteora) over Pump.fun."""
    valid: list[tuple[float, float, str, float, float]] = []
    for pr in pairs or []:
        if pr.get("chainId") != "solana":
            continue
        mc = float(pr.get("marketCap") or pr.get("fdv") or 0.0)
        if mc <= 0.0:
            continue
        liq = float(((pr.get("liquidity") or {}).get("usd") or 0.0))
        dex = str(pr.get("dexId") or "").lower()
        vol_h24 = float(((pr.get("volume") or {}).get("h24") or 0.0))
        vol_m5 = float(((pr.get("volume") or {}).get("m5") or 0.0))
        valid.append((mc, liq, dex, vol_h24, vol_m5))
    if not valid:
        return 0.0
    non_ghost = [x for x in valid if x[1] == 0.0 or x[1] >= 500.0]
    pool = non_ghost if non_ghost else valid
    real_liq = [x for x in pool if x[1] >= 500.0]
    if real_liq:
        real_liq.sort(key=lambda x: x[1], reverse=True)
        return real_liq[0][0]
    dex_prio = {"pumpfun": 3, "pumpswap": 3, "raydium": 2}
    pool.sort(key=lambda x: (dex_prio.get(x[2], 1), x[4], x[3]), reverse=True)
    return pool[0][0]


def load_keypair_from_secret(secret: str) -> Optional[Keypair]:
    """Load an Ed25519 Solana Keypair from base58 string or JSON byte array."""
    raw = (secret or "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("["):
            arr = json.loads(raw)
            if isinstance(arr, list) and len(arr) >= 32:
                return Keypair.from_bytes(bytes(int(x) & 0xFF for x in arr))
            return None
        return Keypair.from_base58_string(raw)
    except Exception:
        return None


def _env_float(env_map: dict[str, str], key: str, default: float) -> float:
    val = env_map.get(key)
    if val is None or not str(val).strip():
        return default
    try:
        return float(str(val).strip())
    except ValueError:
        return default


def load_solana_config_from_env(
    env_path: Optional[Path] = None,
) -> tuple[SolanaExecutorConfig, Optional[Keypair]]:
    """Load Solana configuration safely from `.env` (always starts in SIMULADOR)."""
    path = env_path if env_path is not None else DEFAULT_ENV_PATH
    merged: dict[str, str] = {}
    if path.exists():
        for k, v in dotenv_values(path).items():
            if v is not None:
                merged[k] = str(v)
    for k in (
        "SOLANA_RPC_URL",
        "SOLANA_JITO_RPC_URL",
        "SOLANA_PRIVATE_KEY",
        "SOLANA_TRADE_SOL",
        "SOLANA_HARD_MAX_SOL_CAP",
        "SOLANA_MIN_SOL_RESERVE",
        "SOLANA_DAILY_MAX_LOSS_SOL",
        "SOLANA_PRIORITY_FEE_SOL",
        "SOLANA_BUY_SLIPPAGE_PCT",
        "SOLANA_SELL_SLIPPAGE_PCT",
        "SOLANA_EXIT_STRATEGY",
        "SOLANA_MAX_OPEN_POSITIONS",
    ):
        if k in os.environ and os.environ[k].strip():
            merged[k] = os.environ[k].strip()

    hard_cap = max(0.01, _env_float(merged, "SOLANA_HARD_MAX_SOL_CAP", 0.25))
    trade_sol = min(hard_cap, max(0.005, _env_float(merged, "SOLANA_TRADE_SOL", 0.06)))
    raw_strat = merged.get("SOLANA_EXIT_STRATEGY", "v2_mitad_45").strip()
    exit_strat = raw_strat if raw_strat in ("v2_mitad_45", "v2_aguantar_25") else "v2_mitad_45"
    cfg = SolanaExecutorConfig(
        execution_mode="SIMULADOR",  # Never boot directly into real spending
        rpc_url=merged.get("SOLANA_RPC_URL", "").strip(),
        jito_rpc_url=merged.get("SOLANA_JITO_RPC_URL", "").strip(),
        trade_sol=trade_sol,
        hard_max_sol_cap=hard_cap,
        min_sol_reserve_sol=max(0.01, _env_float(merged, "SOLANA_MIN_SOL_RESERVE", 0.05)),
        max_open_positions=max(1, min(5, int(_env_float(merged, "SOLANA_MAX_OPEN_POSITIONS", 3)))),
        daily_max_loss_sol=max(0.01, _env_float(merged, "SOLANA_DAILY_MAX_LOSS_SOL", 0.25)),
        priority_fee_sol=max(0.0001, _env_float(merged, "SOLANA_PRIORITY_FEE_SOL", 0.0005)),
        buy_slippage_pct=max(1.0, min(60.0, _env_float(merged, "SOLANA_BUY_SLIPPAGE_PCT", 15.0))),
        sell_slippage_pct=max(1.0, min(80.0, _env_float(merged, "SOLANA_SELL_SLIPPAGE_PCT", 25.0))),
        exit_strategy=exit_strat,
    )
    keypair = load_keypair_from_secret(merged.get("SOLANA_PRIVATE_KEY", ""))
    return cfg, keypair


class SolanaExecutor:
    """Non-custodial on-chain Solana swap executor with local signing & strict safety rails."""

    def __init__(
        self,
        config: Optional[SolanaExecutorConfig] = None,
        keypair: Optional[Keypair] = None,
        positions_path: Optional[Path] = None,
        events_path: Optional[Path] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config or SolanaExecutorConfig()
        self._keypair = keypair
        self.positions_path = positions_path or DEFAULT_POSITIONS_PATH
        self.events_path = events_path or DEFAULT_EVENTS_PATH
        self._client = http_client
        self._owns_client = http_client is None
        self._rpc_seq = 0
        self._pos_seq = 0

        self.open_positions: dict[str, LivePosition] = {}
        self.closed_positions: list[LivePosition] = []
        self.events: list[ExecutionEvent] = []
        self._inflight_mints: set[str] = set()
        self._entered_mints: set[str] = set()
        self._onchain_priced_mints: set[str] = set()
        self._non_sol_curve_mints: set[str] = set()
        self._buy_lock = asyncio.Lock()
        self._mint_locks: dict[str, asyncio.Lock] = {}
        self._failed_cooldown_until: dict[str, float] = {}
        self._balance_ts: float = 0.0
        self.cached_sol_balance: Optional[float] = None
        self.sol_price_usd: Optional[float] = None
        self._sol_price_ts: float = 0.0
        self.session_reset_ts: float = 0.0
        self.equity_curve: list[list[float]] = []
        self.last_error: str = ""
        self._load_positions()

    @classmethod
    def from_env(cls, env_path: Optional[Path] = None) -> "SolanaExecutor":
        cfg, kp = load_solana_config_from_env(env_path)
        return cls(config=cfg, keypair=kp)

    @property
    def wallet_pubkey(self) -> str:
        return str(self._keypair.pubkey()) if self._keypair is not None else ""

    @property
    def is_configured(self) -> bool:
        return bool(self.config.rpc_url and "TU_API_KEY" not in self.config.rpc_url and self._keypair is not None)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0))
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _mint_lock(self, mint: str) -> asyncio.Lock:
        lock = self._mint_locks.get(mint)
        if lock is None:
            lock = asyncio.Lock()
            self._mint_locks[mint] = lock
        return lock

    def open_positions_by_mint(self) -> set[str]:
        return {p.mint for p in self.open_positions.values() if p.status == "OPEN"}

    def _is_in_current_daily_window(self, ts: Optional[float]) -> bool:
        if ts is None:
            return True
        now = time.time()
        try:
            tz = ZoneInfo("Europe/Madrid")
            dt_now = datetime.fromtimestamp(now, tz=tz)
            midnight_ts = datetime(dt_now.year, dt_now.month, dt_now.day, tzinfo=tz).timestamp()
        except Exception:
            dt_now = datetime.fromtimestamp(now, tz=timezone.utc)
            midnight_ts = datetime(dt_now.year, dt_now.month, dt_now.day, tzinfo=timezone.utc).timestamp()
        cutoff = max(midnight_ts, float(self.session_reset_ts or 0.0))
        return float(ts) >= cutoff

    def daily_realized_pnl_sol(self) -> float:
        pnl = 0.0
        for p in self.open_positions.values():
            if not p.dry_run:
                pnl += p.sol_recovered - p.sol_spent
        for p in self.closed_positions:
            if not p.dry_run and self._is_in_current_daily_window(p.closed_at or p.opened_at):
                pnl += p.sol_recovered - p.sol_spent
        return round(pnl, 6)

    def daily_loss_used_sol(self) -> float:
        realized = sum(
            (p.sol_recovered - p.sol_spent)
            for p in self.closed_positions
            if not p.dry_run and self._is_in_current_daily_window(p.closed_at or p.opened_at)
        )
        # Also count partial losses only once closed or if sol_spent exceeds closed proceeds
        for p in self.open_positions.values():
            if not p.dry_run:
                realized += max(0.0, p.sol_recovered - p.sol_spent)
        return round(max(0.0, -realized), 6)

    def reset_session_stats(self) -> dict[str, Any]:
        """Archive closed trade history and reset daily loss/equity curve without touching open positions."""
        closed_count = len(self.closed_positions)
        if self.closed_positions:
            try:
                self.positions_path.parent.mkdir(parents=True, exist_ok=True)
                archive_path = self.positions_path.parent / f"live_positions_archive_{int(time.time())}.json"
                archive_payload = {
                    "archived_at": time.time(),
                    "closed": [asdict(p) for p in self.closed_positions],
                }
                archive_path.write_text(json.dumps(archive_payload, indent=2, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        self.closed_positions.clear()
        self.equity_curve.clear()
        self.session_reset_ts = time.time()
        self.config.kill_switch = False
        self._persist_positions()
        self._record_equity_point(self.session_reset_ts)
        return {
            "ok": True,
            "archived_closed": closed_count,
            "open_preserved": len(self.open_positions),
        }

    def _record_event(self, ev: ExecutionEvent) -> None:
        self.events.append(ev)
        if len(self.events) > 80:
            del self.events[: len(self.events) - 80]
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(ev), ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _persist_positions(self) -> None:
        try:
            self.positions_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "open": [asdict(p) for p in self.open_positions.values()],
                "closed": [asdict(p) for p in self.closed_positions[-40:]],
            }
            self.positions_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _load_positions(self) -> None:
        if not self.positions_path.exists():
            return
        try:
            data = json.loads(self.positions_path.read_text(encoding="utf-8"))
        except Exception:
            return
        max_seq = self._pos_seq
        for item in data.get("open") or []:
            if not isinstance(item, dict) or not item.get("position_id") or not item.get("mint"):
                continue
            exits = [LivePartialExit(**ex) for ex in (item.get("exits") or []) if isinstance(ex, dict)]
            pos_dict = {k: v for k, v in item.items() if k != "exits"}
            try:
                pos = LivePosition(**pos_dict, exits=exits)
            except TypeError:
                continue
            if not pos.mc_history and pos.entry_mc > 0:
                t_open = float(pos.opened_at or time.time())
                t_last = float(pos.last_tick_at or t_open)
                pos.mc_history = [[t_open, round(float(pos.entry_mc), 2)]]
                if pos.current_mc > 0 and (t_last > t_open or abs(pos.current_mc - pos.entry_mc) > 1e-6):
                    pos.mc_history.append([t_last, round(float(pos.current_mc), 2)])
            self.open_positions[pos.position_id] = pos
            self._entered_mints.add(pos.mint)
            try:
                max_seq = max(max_seq, int(str(pos.position_id).split("-")[-1]))
            except ValueError:
                pass
        for item in data.get("closed") or []:
            if not isinstance(item, dict) or not item.get("position_id") or not item.get("mint"):
                continue
            exits = [LivePartialExit(**ex) for ex in (item.get("exits") or []) if isinstance(ex, dict)]
            pos_dict = {k: v for k, v in item.items() if k != "exits"}
            try:
                pos = LivePosition(**pos_dict, exits=exits)
            except TypeError:
                continue
            self.closed_positions.append(pos)
            self._entered_mints.add(pos.mint)
            try:
                max_seq = max(max_seq, int(str(pos.position_id).split("-")[-1]))
            except ValueError:
                pass
        self._pos_seq = max_seq

    def can_attempt_buy(self, mint: str, now_ts: Optional[float] = None) -> bool:
        """Fast synchronous pre-check before spawning an async RPC buy task."""
        if self.config.execution_mode not in ("DRY_RUN_SOLANA", "LIVE_SOLANA"):
            return False
        if self.config.kill_switch or not self.is_configured or not mint:
            return False
        if mint in self._inflight_mints or mint in self._entered_mints or mint in self.open_positions_by_mint():
            return False
        if (len(self.open_positions) + len(self._inflight_mints)) >= self.config.max_open_positions:
            return False
        if self.daily_loss_used_sol() >= self.config.daily_max_loss_sol:
            return False
        ts = now_ts if now_ts is not None else time.time()
        if ts < self._failed_cooldown_until.get(mint, 0.0):
            return False
        return True

    async def _rpc_call(self, method: str, params: list[Any], url: Optional[str] = None) -> Any:
        target = url or self.config.rpc_url
        if not target:
            raise RuntimeError("SOLANA_RPC_URL no configurado")
        client = self._get_client()
        for attempt, delay in enumerate((0.4, 0.9, 0.0)):
            self._rpc_seq += 1
            body = {"jsonrpc": "2.0", "id": self._rpc_seq, "method": method, "params": params}
            try:
                resp = await client.post(target, json=body)
            except Exception as exc:
                raise RuntimeError(_sanitize_error(str(exc))) from exc
            if resp.status_code in (429, 502, 503) and attempt < 2:
                await asyncio.sleep(delay)
                continue
            try:
                resp.raise_for_status()
            except Exception as exc:
                raise RuntimeError(_sanitize_error(str(exc))) from exc
            data = resp.json()
            if "error" in data and data["error"] is not None:
                raise RuntimeError(_sanitize_error(f"RPC {method}: {data['error']}"))
            return data.get("result")
        raise RuntimeError(_sanitize_error(f"RPC {method}: 429 Too Many Requests"))

    async def refresh_sol_price_usd(self, force: bool = False) -> Optional[float]:
        """Fetch live SOL/USD price via DexScreener (cached 60s)."""
        if not force and self.sol_price_usd is not None and (time.monotonic() - self._sol_price_ts) < 60.0:
            return self.sol_price_usd
        try:
            client = self._get_client()
            resp = await client.get(DEXSCREENER_TOKEN_URL.format(mint=SOL_MINT))
            if resp.status_code != 200:
                return self.sol_price_usd
            pairs = [
                pr for pr in ((resp.json() or {}).get("pairs") or [])
                if pr.get("chainId") == "solana" and pr.get("priceUsd") is not None
            ]
            best_price: Optional[float] = None
            best_score: tuple[int, float] = (-1, -1.0)
            for pr in pairs:
                try:
                    price = float(pr["priceUsd"])
                except (TypeError, ValueError):
                    continue
                if not (1.0 <= price <= 10000.0):
                    continue
                qsym = str(((pr.get("quoteToken") or {}).get("symbol") or "")).upper()
                is_stable = 1 if qsym in ("USDC", "USDT", "USD") else 0
                liq_usd = float(((pr.get("liquidity") or {}).get("usd") or 0.0))
                score = (is_stable, liq_usd)
                if score > best_score:
                    best_score = score
                    best_price = price
            if best_price is not None:
                self.sol_price_usd = round(best_price, 2)
                self._sol_price_ts = time.monotonic()
        except Exception:
            pass
        return self.sol_price_usd

    def _compute_live_kpis(self) -> dict[str, Any]:
        """Compute live portfolio KPIs in both SOL and USD across real (non-dry-run) trades."""
        sol_usd = self.sol_price_usd
        free_sol = round(float(self.cached_sol_balance), 6) if self.cached_sol_balance is not None else None

        deployed_sol = 0.0
        unrealized_pnl_sol = 0.0
        realized_open_sol = 0.0
        real_open = [p for p in self.open_positions.values() if not p.dry_run]
        for p in real_open:
            rem_frac = max(0.0, min(1.0, float(p.remaining_fraction)))
            mult = (p.current_mc / p.entry_mc) if (p.entry_mc > 0 and p.current_mc > 0) else 1.0
            rem_cost = p.sol_spent * rem_frac
            pos_val = rem_cost * mult
            deployed_sol += pos_val
            unrealized_pnl_sol += (pos_val - rem_cost)
            realized_open_sol += (p.sol_recovered - p.sol_spent * (1.0 - rem_frac))

        real_closed = [p for p in self.closed_positions if not p.dry_run]
        closed_pnls = [p.sol_recovered - p.sol_spent for p in real_closed]
        winners = sum(1 for x in closed_pnls if x > 0.0)
        gross_win = sum(x for x in closed_pnls if x > 0.0)
        gross_loss = abs(sum(x for x in closed_pnls if x < 0.0))
        win_rate_pct = round((winners / len(closed_pnls)) * 100.0, 1) if closed_pnls else 0.0
        profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (round(gross_win, 2) if gross_win > 0 else 0.0)

        deployed_sol = round(deployed_sol, 6)
        unrealized_pnl_sol = round(unrealized_pnl_sol, 6)
        realized_pnl_sol = round(sum(closed_pnls) + realized_open_sol, 6)
        net_pnl_sol = round(realized_pnl_sol + unrealized_pnl_sol, 6)
        total_recovered_sol = round(
            sum(p.sol_recovered for p in real_open + real_closed),
            6,
        )
        equity_sol = round(free_sol + deployed_sol, 6) if free_sol is not None else None

        def to_usd(val: Optional[float]) -> Optional[float]:
            if val is None or sol_usd is None:
                return None
            return round(val * sol_usd, 2)

        return {
            "sol_price_usd": sol_usd,
            "free_sol": free_sol,
            "deployed_sol": deployed_sol,
            "equity_sol": equity_sol,
            "free_usd": to_usd(free_sol),
            "deployed_usd": to_usd(deployed_sol),
            "equity_usd": to_usd(equity_sol),
            "realized_pnl_sol": realized_pnl_sol,
            "unrealized_pnl_sol": unrealized_pnl_sol,
            "net_pnl_sol": net_pnl_sol,
            "net_pnl_usd": to_usd(net_pnl_sol),
            "total_recovered_sol": total_recovered_sol,
            "total_recovered_usd": to_usd(total_recovered_sol),
            "open_count": len(real_open),
            "closed_count": len(real_closed),
            "winners_count": winners,
            "win_rate_pct": win_rate_pct,
            "profit_factor": profit_factor,
        }

    def _record_equity_point(self, ts: Optional[float] = None) -> None:
        if self.cached_sol_balance is None:
            return
        t = float(ts if ts is not None else time.time())
        k = self._compute_live_kpis()
        eq_sol = k["equity_sol"]
        eq_usd = k["equity_usd"]
        if eq_sol is None:
            return
        if self.equity_curve:
            last = self.equity_curve[-1]
            if (t - last[0]) < 3.0 and abs(eq_sol - last[1]) < 0.0002 and eq_usd == last[2]:
                return
        self.equity_curve.append([round(t, 1), eq_sol, eq_usd])
        if len(self.equity_curve) > 300:
            del self.equity_curve[: len(self.equity_curve) - 300]

    async def get_sol_balance(self, force: bool = True) -> float:
        if self._keypair is None:
            return 0.0
        if not force and self.cached_sol_balance is not None and (time.monotonic() - self._balance_ts) < 8.0:
            return self.cached_sol_balance
        res = await self._rpc_call("getBalance", [self.wallet_pubkey, {"commitment": "confirmed"}])
        lamports = int((res or {}).get("value", 0))
        bal = lamports / 1e9
        self.cached_sol_balance = round(bal, 6)
        self._balance_ts = time.monotonic()
        self._record_equity_point()
        return bal

    async def get_token_account_info(self, mint: str) -> Optional[dict[str, Any]]:
        if self._keypair is None or not mint:
            return None
        res = await self._rpc_call(
            "getTokenAccountsByOwner",
            [self.wallet_pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
        items = (res or {}).get("value") or []
        if not items:
            return None
        best = items[0]
        acct = best.get("account") or {}
        parsed_info = (((acct.get("data") or {}).get("parsed") or {}).get("info") or {})
        tok_amt = parsed_info.get("tokenAmount") or {}
        return {
            "pubkey": str(best.get("pubkey") or ""),
            "program_id": str(acct.get("owner") or SPL_TOKEN_PROGRAM_ID),
            "raw_amount": int(tok_amt.get("amount") or 0),
            "decimals": int(tok_amt.get("decimals") or 6),
            "ui_amount": float(tok_amt.get("uiAmount") or 0.0),
        }

    async def test_connection(self) -> dict[str, Any]:
        t0 = time.monotonic()
        if not self.config.rpc_url or "TU_API_KEY" in self.config.rpc_url:
            return {"ok": False, "wallet_pubkey": self.wallet_pubkey, "sol_balance": 0.0, "latency_ms": 0.0, "error": "Falta SOLANA_RPC_URL en .env"}
        if self._keypair is None:
            return {"ok": False, "wallet_pubkey": "", "sol_balance": 0.0, "latency_ms": 0.0, "error": "Falta SOLANA_PRIVATE_KEY válida en .env"}
        try:
            bal = await self.get_sol_balance(force=True)
            await self._rpc_call("getLatestBlockhash", [{"commitment": "confirmed"}])
            await self.refresh_sol_price_usd(force=True)
            self._record_equity_point()
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            self.last_error = ""
            return {"ok": True, "wallet_pubkey": self.wallet_pubkey, "sol_balance": round(bal, 6), "sol_price_usd": self.sol_price_usd, "latency_ms": ms, "error": ""}
        except Exception as exc:
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            err_clean = _sanitize_error(str(exc))
            self.last_error = err_clean
            return {"ok": False, "wallet_pubkey": self.wallet_pubkey, "sol_balance": 0.0, "latency_ms": ms, "error": err_clean}

    async def _build_swap_tx_pumpportal(
        self,
        action: str,
        mint: str,
        amount: float | str,
        denominated_in_sol: bool,
        slippage_pct: float,
    ) -> Optional[bytes]:
        if self._keypair is None:
            return None
        payload = {
            "publicKey": self.wallet_pubkey,
            "action": action,
            "mint": mint,
            "amount": amount,
            "denominatedInSol": "true" if denominated_in_sol else "false",
            "slippage": round(float(slippage_pct), 2),
            "priorityFee": round(float(self.config.priority_fee_sol), 6),
            "pool": "auto",
        }
        client = self._get_client()
        resp = await client.post(PUMPPORTAL_LOCAL_URL, json=payload)
        if resp.status_code == 200 and resp.content:
            return bytes(resp.content)
        return None

    async def _build_swap_tx_jupiter(
        self,
        action: str,
        mint: str,
        amount_raw_int: int,
        slippage_bps: int,
    ) -> Optional[bytes]:
        if self._keypair is None or amount_raw_int <= 0:
            return None
        input_mint = SOL_MINT if action == "buy" else mint
        output_mint = mint if action == "buy" else SOL_MINT
        client = self._get_client()
        q_resp = await client.get(
            JUPITER_QUOTE_URL,
            params={
                "inputMint": input_mint,
                "outputMint": output_mint,
                "amount": str(int(amount_raw_int)),
                "slippageBps": str(int(slippage_bps)),
            },
        )
        if q_resp.status_code != 200:
            return None
        quote = q_resp.json()
        s_resp = await client.post(
            JUPITER_SWAP_URL,
            json={
                "quoteResponse": quote,
                "userPublicKey": self.wallet_pubkey,
                "wrapAndUnwrapSol": True,
                "dynamicComputeUnitLimit": True,
                "prioritizationFeeLamports": int(round(self.config.priority_fee_sol * 1e9)),
            },
        )
        if s_resp.status_code != 200:
            return None
        b64 = (s_resp.json() or {}).get("swapTransaction")
        if not b64:
            return None
        return base64.b64decode(b64)

    async def _build_unsigned_swap_tx(
        self,
        action: str,
        mint: str,
        amount_pump: float | str,
        denominated_in_sol: bool,
        amount_raw_int: int,
        slippage_pct: float,
    ) -> Optional[bytes]:
        if mint in self._non_sol_curve_mints:
            try:
                raw = await self._build_swap_tx_jupiter(
                    action=action,
                    mint=mint,
                    amount_raw_int=amount_raw_int,
                    slippage_bps=int(round(slippage_pct * 100.0)),
                )
                if raw:
                    return raw
            except Exception:
                pass
            try:
                return await self._build_swap_tx_pumpportal(
                    action=action,
                    mint=mint,
                    amount=amount_pump,
                    denominated_in_sol=denominated_in_sol,
                    slippage_pct=slippage_pct,
                )
            except Exception:
                return None

        try:
            raw = await self._build_swap_tx_pumpportal(
                action=action,
                mint=mint,
                amount=amount_pump,
                denominated_in_sol=denominated_in_sol,
                slippage_pct=slippage_pct,
            )
            if raw:
                return raw
        except Exception:
            pass
        try:
            return await self._build_swap_tx_jupiter(
                action=action,
                mint=mint,
                amount_raw_int=amount_raw_int,
                slippage_bps=int(round(slippage_pct * 100.0)),
            )
        except Exception:
            return None

    def _sign_versioned_tx(self, raw_tx_bytes: bytes) -> tuple[bytes, str]:
        if self._keypair is None:
            raise RuntimeError("Keypair no cargado")
        tx = VersionedTransaction.from_bytes(raw_tx_bytes)
        signed = VersionedTransaction(tx.message, [self._keypair])
        return bytes(signed), str(signed.signatures[0])

    async def _simulate_signed_tx(self, signed_bytes: bytes) -> dict[str, Any]:
        b64 = base64.b64encode(signed_bytes).decode("ascii")
        res = await self._rpc_call(
            "simulateTransaction",
            [b64, {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True}],
        )
        val = (res or {}).get("value") or {}
        err = val.get("err")
        return {
            "ok": err is None,
            "err": err,
            "units_consumed": val.get("unitsConsumed", 0),
            "logs": (val.get("logs") or [])[-8:],
        }

    async def _broadcast_and_confirm(self, signed_bytes: bytes, signature: str) -> tuple[bool, str]:
        b64 = base64.b64encode(signed_bytes).decode("ascii")
        sent_sig = await self._rpc_call(
            "sendTransaction",
            [b64, {"encoding": "base64", "skipPreflight": True, "maxRetries": 3}],
        )
        sig = str(sent_sig or signature)

        if self.config.jito_rpc_url:
            try:
                await self._rpc_call(
                    "sendTransaction",
                    [b64, {"encoding": "base64", "skipPreflight": True}],
                    url=self.config.jito_rpc_url,
                )
            except Exception:
                pass

        deadline = time.monotonic() + max(3.0, float(self.config.confirm_timeout_sec))
        while time.monotonic() <= deadline:
            res = await self._rpc_call("getSignatureStatuses", [[sig], {"searchTransactionHistory": False}])
            vals = (res or {}).get("value") or [None]
            st = vals[0]
            if st is not None:
                if st.get("err") is not None:
                    return False, f"Tx fallida en cadena: {st['err']}"
                conf = str(st.get("confirmationStatus") or "")
                if conf in ("confirmed", "finalized"):
                    return True, conf
            await asyncio.sleep(0.5)
        return False, "Timeout esperando confirmación en Solana"

    async def _read_tx_sol_delta(self, sig: str) -> Optional[float]:
        """Read exact fee-payer SOL spent for a confirmed tx signature via getTransaction."""
        if not sig:
            return None
        try:
            tx = await self._rpc_call("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
            meta = (tx or {}).get("meta") or {}
            pre = (meta.get("preBalances") or [0])[0]
            post = (meta.get("postBalances") or [0])[0]
            delta = (int(pre) - int(post)) / 1e9
            return round(delta, 6) if delta > 0 else None
        except Exception:
            return None

    async def _close_empty_token_account(self, mint: str) -> Optional[str]:
        if self._keypair is None:
            return None
        try:
            info = await self.get_token_account_info(mint)
            if info is None or int(info.get("raw_amount", 0)) != 0:
                return None
            ata_pubkey = Pubkey.from_string(info["pubkey"])
            owner_pubkey = self._keypair.pubkey()
            prog_pubkey = Pubkey.from_string(info.get("program_id") or SPL_TOKEN_PROGRAM_ID)
            ix = Instruction(
                prog_pubkey,
                bytes([9]),
                [
                    AccountMeta(ata_pubkey, is_signer=False, is_writable=True),
                    AccountMeta(owner_pubkey, is_signer=False, is_writable=True),
                    AccountMeta(owner_pubkey, is_signer=True, is_writable=False),
                ],
            )
            bh_res = await self._rpc_call("getLatestBlockhash", [{"commitment": "confirmed"}])
            bh_str = ((bh_res or {}).get("value") or {}).get("blockhash")
            if not bh_str:
                return None
            msg = MessageV0.try_compile(
                payer=owner_pubkey,
                instructions=[ix],
                address_lookup_table_accounts=[],
                recent_blockhash=Hash.from_string(bh_str),
            )
            signed = VersionedTransaction(msg, [self._keypair])
            b64 = base64.b64encode(bytes(signed)).decode("ascii")
            sig = await self._rpc_call(
                "sendTransaction",
                [b64, {"encoding": "base64", "skipPreflight": True, "maxRetries": 2}],
            )
            return str(sig or signed.signatures[0])
        except Exception:
            return None

    async def _check_buy_safety(self, mint: str) -> tuple[bool, str, float]:
        mode = self.config.execution_mode
        if mode not in ("DRY_RUN_SOLANA", "LIVE_SOLANA"):
            return False, "Modo SIMULADOR activo", 0.0
        if self.config.kill_switch:
            return False, "Kill-Switch activado", 0.0
        if not self.is_configured:
            return False, "Falta SOLANA_RPC_URL o SOLANA_PRIVATE_KEY en .env", 0.0
        if not mint or mint in self._entered_mints:
            return False, "Mint duplicado o ya operado", 0.0
        if time.time() < self._failed_cooldown_until.get(mint, 0.0):
            return False, "En cooldown tras fallo previo", 0.0
        if mint in self.open_positions_by_mint():
            return False, "Posición ya abierta en ese mint", 0.0
        if len(self.open_positions) >= self.config.max_open_positions:
            return False, "Máximo de posiciones abiertas alcanzado", 0.0
        if self.daily_loss_used_sol() >= self.config.daily_max_loss_sol:
            self.config.kill_switch = True
            return False, "Kill-Switch: límite diario SOL alcanzado", 0.0

        eff_sol = min(float(self.config.trade_sol), float(self.config.hard_max_sol_cap))
        if eff_sol <= 0.0:
            return False, "SOL/trade inválido", 0.0

        required = eff_sol + self.config.min_sol_reserve_sol + self.config.priority_fee_sol + 0.003
        try:
            use_cache = (
                self.cached_sol_balance is not None
                and (time.monotonic() - self._balance_ts) < 8.0
                and self.cached_sol_balance >= required
            )
            bal = self.cached_sol_balance if use_cache else await self.get_sol_balance(force=True)
        except Exception as exc:
            return False, _sanitize_error(f"Error leyendo saldo SOL: {exc}"), 0.0

        if bal < required:
            return False, f"Saldo insuficiente ({bal:.4f} SOL < {required:.4f} SOL req.)", 0.0

        return True, "OK", eff_sol

    async def on_v2_signal(
        self,
        snap: TokenSnapshot,
        v2_profile: str,
        now_ts: Optional[float] = None,
    ) -> Optional[LivePosition]:
        """Handle an eligible Bot Decisor V2 entry signal on-chain (dry-run or live)."""
        mint = snap.card.address
        symbol = snap.card.symbol or mint[:6]
        if not mint or self.config.execution_mode not in ("DRY_RUN_SOLANA", "LIVE_SOLANA"):
            return None
        if mint in self._inflight_mints:
            return None

        self._inflight_mints.add(mint)
        try:
            async with self._buy_lock:
                async with self._mint_lock(mint):
                    ok_safe, msg_safe, eff_sol = await self._check_buy_safety(mint)
                    if not ok_safe:
                        return None

                    t0 = time.monotonic()
                    ts = now_ts if now_ts is not None else time.time()
                    if self.config.execution_mode == "LIVE_SOLANA" and snap.card.market_cap_usd > 0.0:
                        curve = await self._fetch_pumpfun_curve_mc_usd(mint)
                        if curve is not None and not curve[1] and 0.0 < curve[0] < (snap.card.market_cap_usd * 0.80):
                            self._failed_cooldown_until[mint] = time.time() + 120.0
                            self._record_event(
                                ExecutionEvent(
                                    ts,
                                    "BUY",
                                    symbol,
                                    mint,
                                    "LIVE_SOLANA",
                                    False,
                                    "",
                                    0.0,
                                    round((time.monotonic() - t0) * 1000.0, 1),
                                    f"Abortado: MC real on-chain (${curve[0]:.0f}) ya cayó >20% bajo Padre (${snap.card.market_cap_usd:.0f})",
                                )
                            )
                            return None
                    raw_tx = await self._build_unsigned_swap_tx(
                        action="buy",
                        mint=mint,
                        amount_pump=eff_sol,
                        denominated_in_sol=True,
                        amount_raw_int=int(round(eff_sol * 1e9)),
                        slippage_pct=self.config.buy_slippage_pct,
                    )
                    if not raw_tx:
                        self._failed_cooldown_until[mint] = time.time() + 120.0
                        self._record_event(
                            ExecutionEvent(ts, "BUY", symbol, mint, self.config.execution_mode, False, "", 0.0, round((time.monotonic() - t0) * 1000.0, 1), "No se pudo construir tx swap")
                        )
                        return None

                    signed_bytes, sig = self._sign_versioned_tx(raw_tx)

                    if self.config.execution_mode == "DRY_RUN_SOLANA":
                        sim_res = await self._simulate_signed_tx(signed_bytes)
                        ms = round((time.monotonic() - t0) * 1000.0, 1)
                        if not sim_res.get("ok"):
                            self._failed_cooldown_until[mint] = time.time() + 120.0
                            self._record_event(
                                ExecutionEvent(ts, "BUY_SIM", symbol, mint, "DRY_RUN_SOLANA", False, sig, 0.0, ms, _sanitize_error(f"Simulación fallida: {sim_res.get('err')}"))
                            )
                            return None
                        self._entered_mints.add(mint)
                        self._pos_seq += 1
                        pos_id = f"DRY-{self._pos_seq:04d}"
                        est_tokens = 1_000_000.0
                        pos = LivePosition(
                            position_id=pos_id,
                            symbol=symbol,
                            mint=mint,
                            profile=v2_profile,
                            opened_at=ts,
                            entry_mc=float(snap.card.market_cap_usd),
                            current_mc=float(snap.card.market_cap_usd),
                            peak_mc=float(snap.card.market_cap_usd),
                            peak_roi_pct=0.0,
                            sol_spent=round(eff_sol, 6),
                            sol_recovered=0.0,
                            initial_token_amount=est_tokens,
                            remaining_token_amount=est_tokens,
                            token_decimals=6,
                            token_program_id=SPL_TOKEN_PROGRAM_ID,
                            remaining_fraction=1.0,
                            buy_signature=sig,
                            dry_run=True,
                            last_tick_at=ts,
                            mc_history=[[ts, round(float(snap.card.market_cap_usd), 2)]],
                        )
                        self.open_positions[pos_id] = pos
                        self._record_event(
                            ExecutionEvent(ts, "BUY_SIM", symbol, mint, "DRY_RUN_SOLANA", True, sig, -eff_sol, ms, f"simulateTransaction OK ({sim_res.get('units_consumed', 0)} CU)")
                        )
                        self._persist_positions()
                        return pos

                    # LIVE_SOLANA
                    sol_before = self.cached_sol_balance if self.cached_sol_balance is not None else await self.get_sol_balance(force=True)
                    confirmed, conf_msg = await self._broadcast_and_confirm(signed_bytes, sig)
                    ms = round((time.monotonic() - t0) * 1000.0, 1)
                    if not confirmed:
                        self._failed_cooldown_until[mint] = time.time() + 120.0
                        err_clean = _sanitize_error(conf_msg)
                        self.last_error = err_clean
                        self._record_event(
                            ExecutionEvent(ts, "BUY", symbol, mint, "LIVE_SOLANA", False, sig, 0.0, ms, err_clean)
                        )
                        return None

                    tok_info = None
                    for _ in range(3):
                        tok_info = await self.get_token_account_info(mint)
                        if tok_info and tok_info.get("raw_amount", 0) > 0:
                            break
                        await asyncio.sleep(0.6)

                    sol_after = await self.get_sol_balance(force=True)
                    raw_delta = (sol_before - sol_after) if sol_before > sol_after else 0.0
                    max_sane = eff_sol + self.config.priority_fee_sol + 0.025
                    if (eff_sol * 0.85) <= raw_delta <= max_sane:
                        actual_spent = raw_delta
                    else:
                        actual_spent = await self._read_tx_sol_delta(sig) or (eff_sol + self.config.priority_fee_sol + 0.0025)
                    ui_amt = float((tok_info or {}).get("ui_amount") or 0.0)
                    decimals = int((tok_info or {}).get("decimals") or 6)
                    prog_id = str((tok_info or {}).get("program_id") or SPL_TOKEN_PROGRAM_ID)

                    fill_mc = float(snap.card.market_cap_usd)
                    if ui_amt > 0.0 and actual_spent > 0.0 and self.sol_price_usd:
                        est_fill_mc = (actual_spent * self.sol_price_usd / ui_amt) * 1_000_000_000.0
                        if fill_mc <= 0.0 or (fill_mc * 0.35) <= est_fill_mc <= (fill_mc * 3.0):
                            fill_mc = round(est_fill_mc, 2)

                    self._entered_mints.add(mint)
                    self._pos_seq += 1
                    pos_id = f"SOL-{self._pos_seq:04d}"
                    pos = LivePosition(
                        position_id=pos_id,
                        symbol=symbol,
                        mint=mint,
                        profile=v2_profile,
                        opened_at=ts,
                        entry_mc=fill_mc,
                        current_mc=fill_mc,
                        peak_mc=fill_mc,
                        peak_roi_pct=0.0,
                        sol_spent=round(actual_spent, 6),
                        sol_recovered=0.0,
                        initial_token_amount=ui_amt,
                        remaining_token_amount=ui_amt,
                        token_decimals=decimals,
                        token_program_id=prog_id,
                        remaining_fraction=1.0,
                        buy_signature=sig,
                        dry_run=False,
                        last_tick_at=ts,
                        mc_history=[[ts, round(fill_mc, 2)]],
                    )
                    self.open_positions[pos_id] = pos
                    self._record_equity_point(ts)
                    self._record_event(
                        ExecutionEvent(ts, "BUY", symbol, mint, "LIVE_SOLANA", True, sig, -round(actual_spent, 6), ms, f"Confirmado ({conf_msg}) · Tokens={ui_amt:.2f}")
                    )
                    self._persist_positions()
                    return pos
        except Exception as exc:
            self._failed_cooldown_until[mint] = time.time() + 120.0
            err_clean = _sanitize_error(str(exc))
            self.last_error = err_clean
            ts_ev = now_ts if now_ts is not None else time.time()
            self._record_event(
                ExecutionEvent(ts_ev, "BUY", symbol, mint, self.config.execution_mode, False, "", 0.0, 0.0, err_clean)
            )
            return None
        finally:
            self._inflight_mints.discard(mint)

    async def execute_sell(
        self,
        position_id: str,
        fraction_of_original: float,
        reason: str,
        now_ts: Optional[float] = None,
    ) -> bool:
        """Sell a partial or full slice of an open LivePosition on-chain (or simulated in dry-run)."""
        pos = self.open_positions.get(position_id)
        if pos is None or pos.status != "OPEN":
            return False

        async with self._mint_lock(pos.mint):
            pos = self.open_positions.get(position_id)
            if pos is None or pos.status != "OPEN":
                return False

            sell_frac = min(pos.remaining_fraction, max(0.0, float(fraction_of_original)))
            if sell_frac <= 1e-6:
                return False

            is_full_close = (pos.remaining_fraction - sell_frac) <= 0.02
            if is_full_close:
                sell_frac = pos.remaining_fraction

            ts = now_ts if now_ts is not None else time.time()
            t0 = time.monotonic()
            gross_roi = ((pos.current_mc / pos.entry_mc) - 1.0) * 100.0 if pos.entry_mc > 0 else 0.0

            try:
                if pos.dry_run:
                    tokens_sold = pos.remaining_token_amount if is_full_close else (pos.initial_token_amount * sell_frac)
                    raw_int = max(1, int(round(tokens_sold * (10 ** pos.token_decimals))))
                    amount_pump: float | str = "100%" if is_full_close else round(tokens_sold, 6)
                    if pos.mint not in self._non_sol_curve_mints and pos.mint.endswith("pump"):
                        await self._fetch_pumpfun_curve_mc_usd(pos.mint)

                    raw_tx = await self._build_unsigned_swap_tx(
                        action="sell",
                        mint=pos.mint,
                        amount_pump=amount_pump,
                        denominated_in_sol=False,
                        amount_raw_int=raw_int,
                        slippage_pct=self.config.sell_slippage_pct,
                    )
                    if not raw_tx:
                        return False
                    signed_bytes, sig = self._sign_versioned_tx(raw_tx)
                    sim_res = await self._simulate_signed_tx(signed_bytes)
                    ms = round((time.monotonic() - t0) * 1000.0, 1)
                    if not sim_res.get("ok"):
                        self._record_event(
                            ExecutionEvent(ts, f"SELL_SIM:{reason}", pos.symbol, pos.mint, "DRY_RUN_SOLANA", False, sig, 0.0, ms, f"Simulación fallida: {sim_res.get('err')}")
                        )
                        return False
                    est_sol_out = round(pos.sol_spent * sell_frac * max(0.05, pos.current_mc / max(pos.entry_mc, 1e-9)), 6)
                    pos.sol_recovered = round(pos.sol_recovered + est_sol_out, 6)
                    pos.remaining_token_amount = round(max(0.0, pos.remaining_token_amount - tokens_sold), 6)
                    pos.remaining_fraction = round(max(0.0, pos.remaining_fraction - sell_frac), 4)
                    pos.exits.append(
                        LivePartialExit(ts, reason, round(sell_frac, 4), round(tokens_sold, 4), round(pos.current_mc, 2), round(gross_roi, 2), est_sol_out, sig, True)
                    )
                    self._record_event(
                        ExecutionEvent(ts, f"SELL_SIM:{reason}", pos.symbol, pos.mint, "DRY_RUN_SOLANA", True, sig, est_sol_out, ms, f"Simulada OK (+{est_sol_out:.4f} SOL)")
                    )
                else:
                    # LIVE_SOLANA: verify real on-chain balance first
                    tok_info = await self.get_token_account_info(pos.mint)
                    if tok_info is None or tok_info["raw_amount"] <= 0:
                        pos.remaining_token_amount = 0.0
                        pos.remaining_fraction = 0.0
                        pos.status = "CLOSED"
                        pos.closed_at = ts
                        pos.close_reason = f"{reason}_EMPTY"
                        self.open_positions.pop(position_id, None)
                        self.closed_positions.append(pos)
                        self._persist_positions()
                        return True

                    onchain_raw = int(tok_info["raw_amount"])
                    decimals = int(tok_info["decimals"])
                    onchain_ui = float(tok_info["ui_amount"])
                    if is_full_close or sell_frac >= pos.remaining_fraction - 1e-4:
                        raw_to_sell = onchain_raw
                        ui_to_sell = onchain_ui
                        amount_pump = "100%"
                    else:
                        rel_frac = min(1.0, sell_frac / max(pos.remaining_fraction, 1e-6))
                        raw_to_sell = max(1, int(onchain_raw * rel_frac))
                        ui_to_sell = onchain_ui * rel_frac
                        amount_pump = round(ui_to_sell, 6)

                    if pos.mint not in self._non_sol_curve_mints and pos.mint.endswith("pump"):
                        await self._fetch_pumpfun_curve_mc_usd(pos.mint)

                    raw_tx = await self._build_unsigned_swap_tx(
                        action="sell",
                        mint=pos.mint,
                        amount_pump=amount_pump,
                        denominated_in_sol=False,
                        amount_raw_int=raw_to_sell,
                        slippage_pct=self.config.sell_slippage_pct,
                    )
                    if not raw_tx:
                        return False

                    signed_bytes, sig = self._sign_versioned_tx(raw_tx)
                    sol_before = self.cached_sol_balance if self.cached_sol_balance is not None else await self.get_sol_balance(force=True)
                    confirmed, conf_msg = await self._broadcast_and_confirm(signed_bytes, sig)
                    ms = round((time.monotonic() - t0) * 1000.0, 1)
                    if not confirmed:
                        err_clean = _sanitize_error(conf_msg)
                        self.last_error = err_clean
                        self._record_event(
                            ExecutionEvent(ts, f"SELL:{reason}", pos.symbol, pos.mint, "LIVE_SOLANA", False, sig, 0.0, ms, err_clean)
                        )
                        return False

                    sol_after = await self.get_sol_balance(force=True)
                    sol_recv = round(max(0.0, sol_after - sol_before), 6)
                    pos.sol_recovered = round(pos.sol_recovered + sol_recv, 6)
                    pos.remaining_token_amount = round(max(0.0, onchain_ui - ui_to_sell), 6)
                    pos.remaining_fraction = round(max(0.0, pos.remaining_fraction - sell_frac), 4)
                    pos.exits.append(
                        LivePartialExit(ts, reason, round(sell_frac, 4), round(ui_to_sell, 4), round(pos.current_mc, 2), round(gross_roi, 2), sol_recv, sig, False)
                    )
                    self._record_event(
                        ExecutionEvent(ts, f"SELL:{reason}", pos.symbol, pos.mint, "LIVE_SOLANA", True, sig, sol_recv, ms, f"Confirmado ({conf_msg}) +{sol_recv:.4f} SOL")
                    )

                if pos.remaining_fraction <= 0.01 or is_full_close:
                    pos.remaining_fraction = 0.0
                    pos.remaining_token_amount = 0.0
                    pos.status = "CLOSED"
                    pos.closed_at = ts
                    pos.close_reason = reason
                    self.open_positions.pop(position_id, None)
                    self.closed_positions.append(pos)
                    if not pos.dry_run and self.config.close_empty_ata:
                        close_sig = await self._close_empty_token_account(pos.mint)
                        if close_sig:
                            pos.ata_closed = True
                            self._record_event(
                                ExecutionEvent(ts, "CLOSE_ATA", pos.symbol, pos.mint, "LIVE_SOLANA", True, close_sig, 0.00204, 0.0, "Rent ATA recuperado")
                            )
                    if self.daily_loss_used_sol() >= self.config.daily_max_loss_sol:
                        self.config.kill_switch = True

                self._persist_positions()
                self._record_equity_point(ts)
                return True
            except Exception as exc:
                err_clean = _sanitize_error(str(exc))
                self.last_error = err_clean
                self._record_event(
                    ExecutionEvent(ts, f"SELL:{reason}", pos.symbol, pos.mint, self.config.execution_mode, False, "", 0.0, round((time.monotonic() - t0) * 1000.0, 1), err_clean)
                )
                return False

    async def on_price_tick(
        self,
        mint: str,
        mc: float,
        now_ts: Optional[float] = None,
        source: str = "onchain",
    ) -> None:
        """Update open LivePositions on MC changes and execute configured exit strategy."""
        if mc <= 0.0 or not mint:
            return
        if source == "onchain":
            self._onchain_priced_mints.add(mint)
        ts = now_ts if now_ts is not None else time.time()
        matches = [p for p in list(self.open_positions.values()) if p.mint == mint and p.status == "OPEN"]
        for pos in matches:
            if source == "ws" and not pos.dry_run and mint in self._onchain_priced_mints:
                continue
            pos.current_mc = float(mc)
            pos.last_tick_at = ts
            if not pos.mc_history or (ts - pos.mc_history[-1][0]) >= 1.0 or abs(mc - pos.mc_history[-1][1]) >= 1e-3:
                pos.mc_history.append([round(ts, 1), round(float(mc), 2)])
                if len(pos.mc_history) > 120:
                    del pos.mc_history[: len(pos.mc_history) - 120]
            if mc > pos.peak_mc:
                pos.peak_mc = float(mc)
            roi_pct = ((mc / pos.entry_mc) - 1.0) * 100.0 if pos.entry_mc > 0 else 0.0
            pos.peak_roi_pct = round(((pos.peak_mc / pos.entry_mc) - 1.0) * 100.0, 2) if pos.entry_mc > 0 else 0.0
            self._record_equity_point(ts)
            taken = {e.reason for e in pos.exits}

            if roi_pct <= -48.0:
                await self.execute_sell(pos.position_id, pos.remaining_fraction, "STOP_LOSS_HARD", ts)
                continue

            if self.config.exit_strategy == "v2_mitad_45":
                if pos.status == "OPEN" and roi_pct >= 45.0 and "TP1_50" not in taken:
                    if await self.execute_sell(pos.position_id, 0.50, "TP1_50", ts):
                        taken.add("TP1_50")
                if pos.status == "OPEN" and pos.peak_roi_pct >= 45.0 and mc <= pos.peak_mc * 0.82 and "TRAILING_STOP" not in taken:
                    await self.execute_sell(pos.position_id, pos.remaining_fraction, "TRAILING_STOP", ts)
                elif (
                    pos.status == "OPEN"
                    and ("TP1_50" in taken or "TP1_25" in taken)
                    and "TRAILING_STOP" not in taken
                    and "BREAKEVEN_LOCK" not in taken
                    and roi_pct <= 5.0
                ):
                    await self.execute_sell(pos.position_id, pos.remaining_fraction, "BREAKEVEN_LOCK", ts)
            else:
                for tp_roi, tp_frac, tp_lbl in ((35.0, 0.25, "TP1_25"), (70.0, 0.25, "TP2_25"), (120.0, 0.25, "TP3_25")):
                    if pos.status == "OPEN" and roi_pct >= tp_roi and tp_lbl not in taken:
                        await self.execute_sell(pos.position_id, tp_frac, tp_lbl, ts)

                if pos.status == "OPEN" and pos.peak_roi_pct >= 45.0 and mc <= pos.peak_mc * 0.80 and "TRAILING_STOP" not in taken:
                    await self.execute_sell(pos.position_id, pos.remaining_fraction, "TRAILING_STOP", ts)
                elif (
                    pos.status == "OPEN"
                    and "TP1_25" in taken
                    and "TRAILING_STOP" not in taken
                    and "BREAKEVEN_LOCK" not in taken
                    and roi_pct <= 5.0
                ):
                    await self.execute_sell(pos.position_id, pos.remaining_fraction, "BREAKEVEN_LOCK", ts)

    async def _fetch_pumpfun_curve_mc_usd(self, mint: str) -> Optional[tuple[float, bool, float]]:
        """Read exact real-time Pump.fun bonding-curve MC directly on-chain (~120ms, zero DexScreener lag)."""
        try:
            mint_pk = Pubkey.from_string(mint)
            prog_pk = Pubkey.from_string(PUMPFUN_PROGRAM_ID)
            pda, _ = Pubkey.find_program_address([b"bonding-curve", bytes(mint_pk)], prog_pk)
            res = await self._rpc_call("getAccountInfo", [str(pda), {"encoding": "base64", "commitment": "confirmed"}])
            val = (res or {}).get("value")
            if not val or not val.get("data"):
                return None
            raw = base64.b64decode(val["data"][0])
            if len(raw) < 49:
                return None
            if len(raw) >= 115 and raw[83:115] not in (_SOL_ZERO_BYTES, _WSOL_BYTES):
                self._non_sol_curve_mints.add(mint)
                return None
            v_tok, v_sol, _r_tok, _r_sol, supply, complete = struct.unpack_from("<QQQQQ?", raw, 8)
            supply_ui = supply / 1e6
            if complete:
                return (0.0, True, supply_ui)
            if v_tok <= 0 or v_sol <= 0 or supply_ui <= 0:
                return None
            sol_usd = self.sol_price_usd or await self.refresh_sol_price_usd()
            if not sol_usd or sol_usd <= 0:
                return None
            price_sol = (v_sol / 1e9) / (v_tok / 1e6)
            mc_usd = price_sol * supply_ui * sol_usd
            return (round(mc_usd, 2), False, supply_ui)
        except Exception:
            return None

    async def refresh_stale_positions_prices(self) -> None:
        """Refresh SOL/USD price, initial balance if missing, and live MC (on-chain curve first, DexScreener fallback)."""
        await self.refresh_sol_price_usd()
        if self.cached_sol_balance is None and self.is_configured:
            try:
                await self.get_sol_balance(force=True)
            except Exception:
                pass
        else:
            self._record_equity_point()
        now = time.time()
        stale = [
            p for p in list(self.open_positions.values())
            if p.status == "OPEN" and (now - (p.last_tick_at or p.opened_at)) >= 2.0
        ]
        if not stale:
            return
        client = self._get_client()
        for pos in stale:
            try:
                curve = await self._fetch_pumpfun_curve_mc_usd(pos.mint)
                if curve is not None and not curve[1] and curve[0] > 0.0:
                    await self.on_price_tick(pos.mint, curve[0], now_ts=time.time(), source="onchain")
                    continue
                resp = await client.get(DEXSCREENER_TOKEN_URL.format(mint=pos.mint))
                if resp.status_code != 200:
                    continue
                pairs = (resp.json() or {}).get("pairs") or []
                mc = _pick_best_dexscreener_mc(pairs)
                if mc > 0.0:
                    await self.on_price_tick(pos.mint, mc, now_ts=time.time(), source="onchain")
            except Exception:
                continue

    async def panic_sell_all(self) -> dict[str, Any]:
        """Immediately enable kill-switch and liquidate 100% of every open position."""
        self.config.kill_switch = True
        closed_ids: list[str] = []
        failed_ids: list[str] = []
        for pos_id in list(self.open_positions.keys()):
            ok = await self.execute_sell(pos_id, 1.0, "PANIC_SELL", now_ts=time.time())
            if ok:
                closed_ids.append(pos_id)
            else:
                failed_ids.append(pos_id)
        return {
            "ok": len(failed_ids) == 0,
            "kill_switch": True,
            "closed_positions": closed_ids,
            "failed_positions": failed_ids,
        }

    def get_status_payload(self) -> dict[str, Any]:
        """Return UI-safe execution state (never exposes private key)."""
        return {
            "execution_mode": self.config.execution_mode,
            "configured": self.is_configured,
            "wallet_pubkey": self.wallet_pubkey,
            "sol_balance": self.cached_sol_balance,
            "sol_price_usd": self.sol_price_usd,
            "kpis": self._compute_live_kpis(),
            "equity_curve": self.equity_curve,
            "kill_switch": self.config.kill_switch,
            "daily_realized_pnl_sol": self.daily_realized_pnl_sol(),
            "daily_loss_used_sol": self.daily_loss_used_sol(),
            "last_error": self.last_error,
            "config": {
                "trade_sol": self.config.trade_sol,
                "hard_max_sol_cap": self.config.hard_max_sol_cap,
                "min_sol_reserve_sol": self.config.min_sol_reserve_sol,
                "max_open_positions": self.config.max_open_positions,
                "daily_max_loss_sol": self.config.daily_max_loss_sol,
                "priority_fee_sol": self.config.priority_fee_sol,
                "buy_slippage_pct": self.config.buy_slippage_pct,
                "sell_slippage_pct": self.config.sell_slippage_pct,
                "exit_strategy": self.config.exit_strategy,
            },
            "open_positions": [asdict(p) for p in self.open_positions.values()],
            "closed_positions": [asdict(p) for p in reversed(self.closed_positions[-25:])],
            "recent_events": [asdict(e) for e in reversed(self.events[-25:])],
        }
