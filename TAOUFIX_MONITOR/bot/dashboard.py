from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import json
import math
import os
import random
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

import uvicorn
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.decisor_v2 import evaluate_v2_entry
from bot.executor_solana import SolanaExecutor
from bot.models import Candle, EvaluationResult, HolderRow, OutsideCard, SecurityPanel, TokenSnapshot
from bot.padre_ws import PadreLiveRunner, PadreWalletAuditor
from bot.outcome_tracker import IndependentOutcomeTracker, poll_loop_forever
from bot.onchain_holders import OnchainAuditor
from bot.research import ResearchRecorder
from bot.scoring import ConditionalProbabilityEngine, DEFAULT_CONFIG_PATH, load_config
from bot.simulator import PaperTradingSimulator, SimulatorConfig

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class ConfigUpdateRequest(BaseModel):
    block_1_flow: Optional[float] = None
    block_2_structure: Optional[float] = None
    block_3_wallets: Optional[float] = None
    block_4_timing: Optional[float] = None
    enter_probability: Optional[float] = None
    exit_strategy: Optional[str] = None
    position_size_usd: Optional[float] = None
    daily_stop_loss_usd: Optional[float] = None
    auto_trade: Optional[bool] = None
    execution_preset: Optional[str] = None
    execution_latency_sec: Optional[float] = None
    platform_fee_pct: Optional[float] = None
    tx_fee_usd: Optional[float] = None
    entry_slippage_fee_pct: Optional[float] = None
    exit_slippage_fee_pct: Optional[float] = None
    max_open_positions: Optional[int] = None
    entry_audit_mode: Optional[str] = None
    prime_hours_only: Optional[bool] = None


class ManualBuyRequest(BaseModel):
    address: str


class ManualSellRequest(BaseModel):
    trade_id: str
    fraction: float = 0.25


class LiveConfigUpdateRequest(BaseModel):
    execution_mode: Optional[str] = None
    confirm_live: bool = False
    trade_sol: Optional[float] = None
    priority_fee_sol: Optional[float] = None
    buy_slippage_pct: Optional[float] = None
    sell_slippage_pct: Optional[float] = None
    daily_max_loss_sol: Optional[float] = None
    max_open_positions: Optional[int] = None
    kill_switch: Optional[bool] = None
    exit_strategy: Optional[str] = None


class LiveManualSellRequest(BaseModel):
    position_id: str
    fraction: float = 1.0


class DashboardState:
    """Holds live/demo engine, simulator, and radar token snapshots."""

    def __init__(self, mode: str = "demo", cdp_port: int = 9222, config_path: Optional[Path] = None) -> None:
        self.mode = mode
        self.cdp_port = cdp_port
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        self.engine = ConditionalProbabilityEngine(load_config(self.config_path))
        cfg = self.engine.config
        preset_name = str(cfg.get("default_execution_preset", "P1"))
        preset = cfg.get("execution_presets", {}).get(preset_name, {})
        self.simulator = PaperTradingSimulator(
            SimulatorConfig(
                execution_preset=preset_name,
                execution_latency_sec=float(preset.get("execution_latency_sec", 1.5)),
                platform_fee_pct=float(preset.get("platform_fee_pct", 1.0)),
                tx_fee_usd=float(preset.get("tx_fee_usd", 1.05)),
                entry_slippage_fee_pct=float(preset.get("buy_slippage_pct", 1.0)),
                exit_slippage_fee_pct=float(preset.get("sell_slippage_pct", 1.5)),
                max_open_positions=2,
                entry_audit_mode="decisor_v2",
                exit_strategy="v2_mitad_45",
                prime_hours_only=True,
            )
        )
        self.radar: dict[str, tuple[TokenSnapshot, EvaluationResult]] = {}
        self._recent_ticks: dict[str, list[tuple[float, float, int, float]]] = {}
        self._peak_mc: dict[str, float] = {}
        self.solana = SolanaExecutor.from_env(WORKSPACE_DIR / ".env")
        self._solana_tasks: set[asyncio.Task[Any]] = set()
        self.solana_monitor_task: Optional[asyncio.Task[Any]] = None
        self.research = ResearchRecorder(
            enabled=(mode == "live"),
            latency_sec=self.simulator.config.execution_latency_sec,
            position_size_usd=self.simulator.config.position_size_usd,
            platform_fee_pct=self.simulator.config.platform_fee_pct,
            tx_fee_usd=self.simulator.config.tx_fee_usd,
            entry_slip_pct=self.simulator.config.entry_slippage_fee_pct,
            exit_slip_pct=self.simulator.config.exit_slippage_fee_pct,
        )
        self.live_runner: Optional[PadreLiveRunner] = None
        self.wallet_auditor: Optional[PadreWalletAuditor] = None
        self.outcome_tracker = IndependentOutcomeTracker()
        self.outcome_task: Optional[asyncio.Task[Any]] = None
        # Audit de holders fuera de Padre (explorador publico). Da el Bloque 3
        # en las monedas donde Padre no publica la lista de 50 wallets.
        self.onchain = OnchainAuditor()
        self.onchain_task: Optional[asyncio.Task[Any]] = None
        self.stop_event = asyncio.Event()
        self.bg_task: Optional[asyncio.Task[Any]] = None
        self.auditor_task: Optional[asyncio.Task[Any]] = None

    def _enrich_snapshot_dynamics(self, snap: TokenSnapshot) -> None:
        ts = float(snap.timestamp or time.time())
        addr = snap.card.address or snap.card.symbol
        mc = float(snap.card.market_cap_usd)
        liq = float(snap.security.liquidity_usd)
        holders = int(snap.card.holders)

        peak = max(self._peak_mc.get(addr, 0.0), mc)
        if peak > 0.0:
            self._peak_mc[addr] = peak
            snap.peak_mc_seen = peak
            snap.drawdown_from_peak_pct = round(((mc - peak) / peak) * 100.0, 2) if mc > 0.0 else 0.0

        hist = self._recent_ticks.setdefault(addr, [])
        while hist and hist[0][0] < ts - 60.0:
            hist.pop(0)

        base_5s = None
        best_err = 999.0
        for pt in hist:
            if (ts - 10.0) <= pt[0] <= (ts - 2.5):
                err = abs((ts - pt[0]) - 5.0)
                if err < best_err:
                    best_err = err
                    base_5s = pt
        if base_5s is None:
            for pt in hist:
                if pt[0] <= (ts - 1.5):
                    base_5s = pt
                    break
        if base_5s is not None:
            snap.holders_vel_5s = holders - base_5s[2]
            snap.liq_vel_5s_pct = round(((liq - base_5s[3]) / base_5s[3]) * 100.0, 2) if base_5s[3] > 0 else 0.0

        if not hist or (ts - hist[-1][0]) >= 0.8:
            hist.append((ts, mc, holders, liq))

        if len(self._recent_ticks) > 400:
            oldest_keys = sorted(self._recent_ticks.keys(), key=lambda k: self._recent_ticks[k][-1][0] if self._recent_ticks[k] else 0.0)[: len(self._recent_ticks) - 400]
            for k in oldest_keys:
                self._recent_ticks.pop(k, None)
                self._peak_mc.pop(k, None)

    async def process_snapshot(self, snap: TokenSnapshot) -> EvaluationResult:
        if (
            self.mode == "live"
            and snap.card.holders <= 0
            and snap.security.vol_5m_usd <= 0
            and snap.card.volume_usd <= 0
            and snap.security.liquidity_usd <= 0
        ):
            return self.engine.evaluate(snap)
        self._enrich_snapshot_dynamics(snap)
        res = self.engine.evaluate(snap)
        key = snap.card.address or snap.card.symbol
        self.radar[key] = (snap, res)
        if len(self.radar) > 80:
            oldest = sorted(self.radar.items(), key=lambda kv: kv[1][0].timestamp)[: len(self.radar) - 80]
            for k, _ in oldest:
                self.radar.pop(k, None)
        if self.simulator.config.entry_audit_mode == "decisor_v2":
            v2 = evaluate_v2_entry(
                snap,
                res,
                now_ts=snap.timestamp,
                prime_hours_only=self.simulator.config.prime_hours_only,
            )
            eligible, audit_source = v2.should_enter, v2.profile
            display_decision = v2.profile
        else:
            eligible, audit_source = self.simulator.check_audit_eligibility(snap, res, now_ts=snap.timestamp)
            display_decision = res.decision
            if res.decision.startswith("ENTRAR") and not eligible:
                display_decision = "PREFILTRO_ABRIR_FICHA"
        self.research.record_tick(snap, res, display_decision, eligible, audit_source)
        try:
            if snap.card.address:
                self.outcome_tracker.register_mint(snap.card.address, snap.card.symbol, snap.card.market_cap_usd)
        except Exception:
            pass
        self.simulator.on_evaluation(snap, res, now_ts=snap.timestamp)
        addr_sol = snap.card.address or ""
        if addr_sol and addr_sol in self.solana.open_positions_by_mint():
            await self.solana.on_price_tick(addr_sol, snap.card.market_cap_usd, now_ts=snap.timestamp, source="ws")
        if (
            self.simulator.config.entry_audit_mode == "decisor_v2"
            and eligible
            and addr_sol
            and self.solana.can_attempt_buy(addr_sol, now_ts=snap.timestamp)
        ):
            t_sol = asyncio.create_task(self.solana.on_v2_signal(snap, audit_source, now_ts=snap.timestamp))
            self._solana_tasks.add(t_sol)
            t_sol.add_done_callback(self._solana_tasks.discard)
        if (
            self.wallet_auditor is not None
            and snap.card.address
            and int(res.wallet_audit.get("total_audited", 0)) < 5
        ):
            # Investigacion: se auditan las 50 wallets de TODA moneda que pase
            # los filtros base del usuario (MC 5K, Vol 5m 5K, Liq 2K),
            # sin mirar la hora ni la decision de entrada.
            passes_research_filters = (
                snap.card.market_cap_usd >= 5000.0
                and (snap.security.vol_5m_usd or snap.card.volume_usd) >= 5000.0
                and snap.security.liquidity_usd >= 2000.0
            )
            # Una moneda de 20 segundos todavia no tiene pestana de Holders.
            # Auditarla tan pronto solo gasta tiempo y sale vacia.
            ripe_for_audit = snap.card.age_minutes >= 1.0 or snap.card.holders >= 25
            # La fuente principal es Padre. El audit externo queda apagado por
            # defecto: solo se usa si se pone ONCHAIN_FALLBACK=1 en el entorno.
            if ripe_for_audit and os.environ.get("ONCHAIN_FALLBACK", "") == "1":
                self.onchain.request(snap.card.address)
            if (res.probability >= 0.60 or snap.holders_vel_5s >= 2) and not res.hard_vetoes and ripe_for_audit:
                self.wallet_auditor.request_audit(snap.card.address, priority=1, now_ts=snap.timestamp)
            elif passes_research_filters and ripe_for_audit:
                self.wallet_auditor.request_audit(snap.card.address, priority=2, now_ts=snap.timestamp)
            elif snap.card.market_cap_usd >= 4000.0 and (
                snap.security.vol_5m_usd >= 1500.0 or snap.card.holders >= 20
            ):
                self.wallet_auditor.request_audit(snap.card.address, priority=3, now_ts=snap.timestamp)
        return res

    def _serialize_radar(self) -> list[dict[str, Any]]:
        rows = []
        v2_mode = self.simulator.config.entry_audit_mode == "decisor_v2"
        prime_only = self.simulator.config.prime_hours_only
        enriched: list[tuple[TokenSnapshot, EvaluationResult, Any]] = []
        for snap, res in self.radar.values():
            v2 = evaluate_v2_entry(snap, res, now_ts=snap.timestamp, prime_hours_only=prime_only)
            enriched.append((snap, res, v2))

        ordered = sorted(
            enriched,
            key=lambda item: (1 if (v2_mode and item[2].should_enter) else 0, item[1].probability, item[0].timestamp),
            reverse=True,
        )[:30]
        for snap, res, v2 in ordered:
            total_audited = int(res.wallet_audit.get("total_audited", 0))
            audit_status = "WALLETS_OK" if total_audited >= 5 else "SOLO_PREFILTRO"
            if v2_mode:
                display_decision = v2.profile
            else:
                display_decision = res.decision
                if res.decision.startswith("ENTRAR"):
                    eligible, _ = self.simulator.check_audit_eligibility(snap, res, now_ts=snap.timestamp)
                    if not eligible:
                        display_decision = "PREFILTRO_ABRIR_FICHA"
            vol_5m_disp = (
                snap.security.vol_5m_usd
                if snap.card.age_minutes > 2.0
                else (snap.security.vol_5m_usd or snap.card.volume_usd)
            )
            rows.append(
                {
                    "symbol": res.symbol,
                    "address": res.address or res.symbol,
                    "mc": round(snap.card.market_cap_usd, 1),
                    "vol_5m": round(vol_5m_disp, 1),
                    "net_vol_usd": round(snap.security.net_vol_usd, 1),
                    "liq": round(snap.security.liquidity_usd, 1),
                    "holders": snap.card.holders,
                    "pro_holders": snap.card.pro_holders,
                    "holders_vel_5s": snap.holders_vel_5s,
                    "drawdown_from_peak_pct": snap.drawdown_from_peak_pct,
                    "age_min": snap.card.age_minutes,
                    "age_verified": snap.card.age_verified,
                    "regime": res.regime,
                    "top10_pct": round(snap.card.top10_pct, 1),
                    "dev_pct": round(snap.security.dev_holding_pct, 1),
                    "snipers_count": snap.card.snipers_count,
                    "snipers_pct": round(snap.card.snipers_pct, 1),
                    "insiders_pct": round(snap.card.insiders_pct, 1),
                    "bundles_pct": round(snap.security.bundles_pct, 1),
                    "fresh_pct": round(snap.security.fresh_holding_pct, 2),
                    "fresh_buys": snap.security.fresh_buys,
                    "dev_migrated": snap.card.dev_migrated,
                    "dev_total_tokens": snap.card.dev_total_tokens,
                    "probability": round(res.probability * 100.0, 1),
                    "decision": res.decision,
                    "display_decision": display_decision,
                    "v2_profile": v2.profile,
                    "v2_should_enter": v2.should_enter,
                    "v2_reason": v2.reason,
                    "oc_total_holders": (self.onchain.get(snap.card.address) or {}).get("total_holders", 0),
                    "oc_top10": (self.onchain.get(snap.card.address) or {}).get("top10_pct", 0.0),
                    "oc_insiders": (self.onchain.get(snap.card.address) or {}).get("insider_holders", 0),
                    "oc_creator": (self.onchain.get(snap.card.address) or {}).get("creator_pct", 0.0),
                    "oc_score": (self.onchain.get(snap.card.address) or {}).get("score", 0.0),
                    "v2_session": v2.session_bucket,
                    "audit_status": audit_status,
                    "mode": res.mode,
                    "blocks": {f"B{i+1}": b.score_0_100 for i, b in enumerate(res.blocks)},
                    "liquidity_zone": asdict(res.liquidity_zone) if res.liquidity_zone else None,
                    "wallet_audit": res.wallet_audit,
                    "updated_at": snap.timestamp,
                }
            )
        return rows

    def get_state_payload(self) -> dict[str, Any]:
        self.simulator.sweep_stale()
        cfg = self.engine.config
        weights = cfg.get("block_weights", {})
        thresh = cfg.get("decision_thresholds", {})
        sim_cfg = self.simulator.config
        conn = {
            "mode": self.mode,
            "connected": self.live_runner.connected if self.live_runner else (self.mode == "demo"),
            "target_url": self.live_runner.target_url if self.live_runner else "Simulación Demo Local",
            "frames_received": self.live_runner.frames_received if self.live_runner else 0,
            "last_error": self.live_runner.last_error if self.live_runner else "",
            "audits_completed": self.wallet_auditor.audits_completed if self.wallet_auditor else 0,
            "last_audited_symbol": self.wallet_auditor.last_audited_symbol if self.wallet_auditor else "",
            "auditor": self.wallet_auditor.stats() if self.wallet_auditor else {},
        }
        return {
            "kpis": self.simulator.get_summary(),
            "config": {
                "block_1_flow": weights.get("block_1_flow", 1.0),
                "block_2_structure": weights.get("block_2_structure", 1.0),
                "block_3_wallets": weights.get("block_3_wallets", 1.45),
                "block_4_timing": weights.get("block_4_timing", 1.1),
                "enter_probability": thresh.get("enter_probability", 0.65),
                "exit_strategy": sim_cfg.exit_strategy,
                "position_size_usd": sim_cfg.position_size_usd,
                "daily_stop_loss_usd": sim_cfg.daily_stop_loss_usd,
                "auto_trade": sim_cfg.auto_trade,
                "execution_preset": sim_cfg.execution_preset,
                "execution_latency_sec": sim_cfg.execution_latency_sec,
                "platform_fee_pct": sim_cfg.platform_fee_pct,
                "tx_fee_usd": sim_cfg.tx_fee_usd,
                "entry_slippage_fee_pct": sim_cfg.entry_slippage_fee_pct,
                "exit_slippage_fee_pct": sim_cfg.exit_slippage_fee_pct,
                "max_open_positions": sim_cfg.max_open_positions,
                "entry_audit_mode": sim_cfg.entry_audit_mode,
                "prime_hours_only": sim_cfg.prime_hours_only,
            },
            "onchain_auditor": self.onchain.stats(),
            "radar": self._serialize_radar(),
            "open_trades": [asdict(t) for t in self.simulator.open_trades.values()],
            "closed_trades": [asdict(t) for t in reversed(self.simulator.closed_trades[-40:])],
            "pending_orders": self.simulator.get_pending_orders_summary(),
            "equity_curve": self.simulator.equity_curve,
            "connection_status": conn,
            "research_stats": self.research.get_stats(),
            "solana": self.solana.get_status_payload(),
        }


async def _demo_market_loop(state: DashboardState) -> None:
    """Realistic synthetic live feed cycling runners, purple-zone pullbacks, and fast dumps."""
    rng = random.Random(42)
    funders = ["Binance", "Coinbase", "Kraken", "Bitget", "OKX"]
    scenarios = [
        # (symbol, kind, start_mc, base_liq, base_vol, holders)
        ("KITSUNE", "runner", 9500.0, 12500.0, 18000.0, 115),
        ("MORADOG", "purple_pullback", 24000.0, 13800.0, 29000.0, 195),
        ("TTTX_CLONE", "hidden_cluster", 7000.0, 6930.0, 6200.0, 50),
        ("RUGCAT", "fast_dump", 11000.0, 10200.0, 16500.0, 95),
    ]
    cycle = 0
    while not state.stop_event.is_set():
        idx = (cycle // 18) % len(scenarios)
        step = cycle % 18
        sym_base, kind, start_mc, base_liq, base_vol, base_h = scenarios[idx]
        epoch = cycle // (18 * len(scenarios)) + 1
        sym = f"{sym_base}_{epoch}" if epoch > 1 else sym_base
        addr = f"Demo{sym_base}{epoch:02d}"
        now = time.time()

        # Price & metrics trajectory per archetype
        if kind == "runner":
            mult = 1.0 + step * 0.19 + math.sin(step * 0.7) * 0.08
            mc = start_mc * max(0.85, mult)
            liq = base_liq * (1.0 + step * 0.04)
            vol = base_vol * (1.0 + step * 0.14)
            holders_cnt = base_h + step * 9
        elif kind == "purple_pullback":
            # Starts extended at 24K -> dips into 10.5K-11.5K purple zone -> bounces to 26K
            curve = [24000, 25500, 22000, 17500, 13200, 11100, 10800, 11400, 13500, 16200, 19500, 22400, 25800, 27500, 24000, 22500, 26000, 29000]
            mc = float(curve[step])
            liq = base_liq * (0.98 if step < 7 else 1.0 + (step - 7) * 0.04)
            vol = base_vol * (1.0 + step * 0.08)
            holders_cnt = base_h + (step * 4 if step > 5 else 1)
        elif kind == "hidden_cluster":
            mc = start_mc * (1.0 + 0.05 * math.sin(step))
            liq = base_liq
            vol = base_vol
            holders_cnt = base_h
        else:  # fast_dump
            curve = [11000, 12200, 11800, 9600, 7200, 5100, 4200, 3800, 3500, 3300, 3200, 3100, 3000, 2900, 2850, 2800, 2750, 2700]
            mc = float(curve[step])
            liq = base_liq * max(0.35, 1.0 - step * 0.06)
            vol = base_vol * max(0.4, 1.0 - step * 0.03)
            holders_cnt = max(25, base_h - step * 4)

        # Build holders matching archetype
        rows = [HolderRow(1, "PUMPFUN POOL", is_pool=True, remaining_usd=liq, remaining_pct=35.0)]
        if kind == "hidden_cluster":
            for i in range(2, 12):
                is_zb = i in (7, 8, 9)
                rows.append(
                    HolderRow(
                        i, f"W{i}", sol_balance=8.0, bought_usd=0.0 if is_zb else 27.41,
                        bought_avg_mc_usd=6500.0, unrealized_pnl_usd=65.0, remaining_usd=65.0,
                        funded_by="CZISS..Cluster" if i in (7, 8) else "Kraken",
                        funded_cluster_size=2 if i in (7, 8) else 1,
                    )
                )
        else:
            for i in range(2, 14):
                amt = 70.0 + i * 28.0 + rng.uniform(-5, 5)
                exited = kind == "fast_dump" and step >= 4 and i <= 10
                rows.append(
                    HolderRow(
                        i, f"{sym}H{i}", sol_balance=10.0 + i * 1.4,
                        bought_usd=amt, bought_avg_mc_usd=10500.0 if kind == "purple_pullback" else 8800.0,
                        unrealized_pnl_usd=0.0 if exited else amt * 0.35,
                        remaining_usd=0.0 if exited else amt * 1.35,
                        funded_by=funders[i % len(funders)], funded_age_hours=120.0 + i * 18.0,
                    )
                )

        candles: list[Candle] = []
        if kind == "purple_pullback":
            candles = [
                Candle(now - 90, 9600, 12600, 10200, 11700, 3200),
                Candle(now - 75, 11700, 13000, 10400, 11400, 3800),
                Candle(now - 60, 11400, 12800, 10500, 12000, 4100),
                Candle(now - 45, 12000, 15200, 10550, 14900, 6200),
                Candle(now - 30, 14900, 25500, 14700, 24000, 14000),
                Candle(now - 15, 24000, 25500, min(mc, 23500), mc, 9500),
            ]

        snap = TokenSnapshot(
            timestamp=now,
            card=OutsideCard(
                symbol=sym, name=sym, address=addr, age_minutes=round(3.0 + step * 0.25, 1),
                volume_usd=vol * 1.25, market_cap_usd=round(mc, 1), holders=holders_cnt,
                dev_sold=True, top10_pct=21.0 if kind != "fast_dump" else 29.0,
            ),
            security=SecurityPanel(
                vol_5m_usd=round(vol, 1), buys_usd=round(vol * 0.64, 1), sells_usd=round(vol * 0.36, 1),
                net_vol_usd=round(vol * 0.28 if kind != "fast_dump" else -vol * 0.25, 1),
                liquidity_usd=round(liq, 1), top10_pct=21.0, dev_holding_pct=0.0,
                snipers_pct=1.0, bundles_pct=0.0 if kind == "hidden_cluster" else 3.5,
                burned_liq_pct=100.0, fresh_buys=10, fresh_holding_pct=4.0, pro_vol_1h_pct=28.0,
            ),
            holders=rows,
            candles=candles,
            prev_holders=base_h if step > 0 else None,
            prev_liquidity_usd=base_liq if step > 0 else None,
        )
        await state.process_snapshot(snap)
        cycle += 1
        await asyncio.sleep(1.0)


def create_app(
    mode: str = "demo",
    cdp_port: int = 9222,
    start_background: bool = True,
    config_path: Optional[Path] = None,
    remote_user: Optional[str] = None,
    remote_pass: Optional[str] = None,
) -> FastAPI:
    state = DashboardState(mode=mode, cdp_port=cdp_port, config_path=config_path)

    env_path = WORKSPACE_DIR / ".env"
    env_vals = dotenv_values(env_path) if env_path.exists() else {}
    effective_remote_user = (
        remote_user
        if remote_user is not None
        else (os.environ.get("DASHBOARD_REMOTE_USER") or str(env_vals.get("DASHBOARD_REMOTE_USER") or "taoufik")).strip()
    ) or "taoufik"
    effective_remote_pass = (
        remote_pass
        if remote_pass is not None
        else (os.environ.get("DASHBOARD_REMOTE_PASS") or str(env_vals.get("DASHBOARD_REMOTE_PASS") or "")).strip()
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_background:
            if state.mode == "live":
                state.live_runner = PadreLiveRunner(
                    cdp_port=state.cdp_port,
                    on_snapshot=lambda snap: state.process_snapshot(snap),
                )
                state.bg_task = asyncio.create_task(state.live_runner.run_forever(state.stop_event))

                async def _on_audited_mint(mint: str) -> None:
                    if state.live_runner is not None:
                        snap = state.live_runner.tracker.build_snapshot(mint)
                        if snap and snap.card.market_cap_usd > 0:
                            await state.process_snapshot(snap)

                state.wallet_auditor = PadreWalletAuditor(
                    cdp_port=state.cdp_port,
                    tracker=state.live_runner.tracker,
                    on_audited=_on_audited_mint,
                    queue_size=200,
                    workers=4,
                )
                state.auditor_task = asyncio.create_task(state.wallet_auditor.run_forever(state.stop_event))
                state.outcome_task = asyncio.create_task(poll_loop_forever(state.outcome_tracker, state.stop_event))
                state.onchain_task = asyncio.create_task(
                    state.onchain.run_forever(state.stop_event)
                )

                async def _solana_price_monitor() -> None:
                    while not state.stop_event.is_set():
                        try:
                            await state.solana.refresh_stale_positions_prices()
                        except Exception:
                            pass
                        await asyncio.sleep(2.0)

                state.solana_monitor_task = asyncio.create_task(_solana_price_monitor())

                async def _auditor_guard() -> None:
                    """Vigila que el auditor de wallets siga vivo y lo relanza si muere."""
                    while not state.stop_event.is_set():
                        if state.wallet_auditor is not None and (
                            state.auditor_task is None or state.auditor_task.done()
                        ):
                            state.auditor_task = asyncio.create_task(
                                state.wallet_auditor.run_forever(state.stop_event)
                            )
                        await asyncio.sleep(10.0)

                state.auditor_guard_task = asyncio.create_task(_auditor_guard())
            else:
                state.bg_task = asyncio.create_task(_demo_market_loop(state))
        try:
            yield
        finally:
            state.stop_event.set()
            if state.bg_task:
                state.bg_task.cancel()
            if state.auditor_task:
                state.auditor_task.cancel()
            if state.outcome_task:
                state.outcome_task.cancel()
            guard_task = getattr(state, "auditor_guard_task", None)
            if guard_task:
                guard_task.cancel()
            if state.solana_monitor_task:
                state.solana_monitor_task.cancel()
            for t_sol in list(state._solana_tasks):
                t_sol.cancel()
            await state.solana.aclose()
            state.research.close()

    app = FastAPI(title="Taoufik Method — Virtual Simulator & Radar", lifespan=lifespan)
    app.state.dashboard = state

    @app.middleware("http")
    async def remote_basic_auth_middleware(request: Request, call_next):
        is_forwarded = bool(
            request.headers.get("cf-connecting-ip")
            or request.headers.get("cf-ray")
            or request.headers.get("x-forwarded-for")
            or request.headers.get("x-forwarded-host")
        )
        host_hdr = (request.headers.get("host") or "").split(":")[0].lower()
        is_local_host = host_hdr in ("127.0.0.1", "localhost", "::1", "testserver")

        if effective_remote_pass and (is_forwarded or not is_local_host):
            authorized = False
            auth_hdr = request.headers.get("authorization") or ""
            if auth_hdr.lower().startswith("basic "):
                try:
                    raw = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                    if ":" in raw:
                        u, p = raw.split(":", 1)
                        authorized = hmac.compare_digest(u, effective_remote_user) and hmac.compare_digest(
                            p, effective_remote_pass
                        )
                except Exception:
                    authorized = False
            if not authorized:
                return Response(
                    content="Acceso restringido — inicia sesión",
                    status_code=401,
                    headers={
                        "WWW-Authenticate": 'Basic realm="Taoufik Bot Movil"',
                        "X-Robots-Tag": "noindex, nofollow",
                    },
                )
            response = await call_next(request)
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            return response

        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return STATIC_INDEX.read_text(encoding="utf-8")

    @app.get("/api/state")
    async def api_state() -> dict[str, Any]:
        return state.get_state_payload()

    @app.get("/api/research")
    async def api_research() -> dict[str, Any]:
        return state.research.get_stats()

    @app.post("/api/config")
    async def api_config(req: ConfigUpdateRequest) -> dict[str, Any]:
        cfg = state.engine.config
        weights = cfg.setdefault("block_weights", {})
        thresh = cfg.setdefault("decision_thresholds", {})

        if req.block_1_flow is not None:
            weights["block_1_flow"] = round(float(req.block_1_flow), 3)
        if req.block_2_structure is not None:
            weights["block_2_structure"] = round(float(req.block_2_structure), 3)
        if req.block_3_wallets is not None:
            weights["block_3_wallets"] = round(float(req.block_3_wallets), 3)
        if req.block_4_timing is not None:
            weights["block_4_timing"] = round(float(req.block_4_timing), 3)
        if req.enter_probability is not None:
            thresh["enter_probability"] = round(max(0.3, min(0.95, float(req.enter_probability))), 3)

        if req.exit_strategy in ("v2_mitad_45", "v2_aguantar_25", "auto_por_edad", "partials_25", "partials_50", "full_100"):
            state.simulator.config.exit_strategy = req.exit_strategy
        if req.position_size_usd is not None and req.position_size_usd >= 10:
            state.simulator.config.position_size_usd = float(req.position_size_usd)
        if req.daily_stop_loss_usd is not None and req.daily_stop_loss_usd >= 20:
            state.simulator.config.daily_stop_loss_usd = float(req.daily_stop_loss_usd)
        if req.auto_trade is not None:
            state.simulator.config.auto_trade = bool(req.auto_trade)

        if req.execution_preset is not None:
            presets = cfg.get("execution_presets", {})
            if req.execution_preset in presets:
                p = presets[req.execution_preset]
                state.simulator.config.execution_preset = req.execution_preset
                state.simulator.config.platform_fee_pct = float(p.get("platform_fee_pct", state.simulator.config.platform_fee_pct))
                state.simulator.config.tx_fee_usd = float(p.get("tx_fee_usd", state.simulator.config.tx_fee_usd))
                state.simulator.config.entry_slippage_fee_pct = float(p.get("buy_slippage_pct", state.simulator.config.entry_slippage_fee_pct))
                state.simulator.config.exit_slippage_fee_pct = float(p.get("sell_slippage_pct", state.simulator.config.exit_slippage_fee_pct))
                state.simulator.config.execution_latency_sec = float(p.get("execution_latency_sec", state.simulator.config.execution_latency_sec))
                cfg["default_execution_preset"] = req.execution_preset

        if req.execution_latency_sec is not None and req.execution_latency_sec >= 0.0:
            state.simulator.config.execution_latency_sec = float(req.execution_latency_sec)
        if req.platform_fee_pct is not None and req.platform_fee_pct >= 0.0:
            state.simulator.config.platform_fee_pct = float(req.platform_fee_pct)
        if req.tx_fee_usd is not None and req.tx_fee_usd >= 0.0:
            state.simulator.config.tx_fee_usd = float(req.tx_fee_usd)
        if req.entry_slippage_fee_pct is not None and req.entry_slippage_fee_pct >= 0.0:
            state.simulator.config.entry_slippage_fee_pct = float(req.entry_slippage_fee_pct)
        if req.exit_slippage_fee_pct is not None and req.exit_slippage_fee_pct >= 0.0:
            state.simulator.config.exit_slippage_fee_pct = float(req.exit_slippage_fee_pct)
        if req.max_open_positions is not None and req.max_open_positions >= 1:
            state.simulator.config.max_open_positions = int(req.max_open_positions)
        if req.entry_audit_mode in ("decisor_v2", "solo_con_wallets", "hibrido_runner", "libre_trenches"):
            state.simulator.config.entry_audit_mode = req.entry_audit_mode
        if req.prime_hours_only is not None:
            state.simulator.config.prime_hours_only = bool(req.prime_hours_only)

        state.config_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")

        # Re-evaluate all radar tokens under updated weights
        for k, (snap, _) in list(state.radar.items()):
            state.radar[k] = (snap, state.engine.evaluate(snap))

        return state.get_state_payload()

    @app.post("/api/trade/buy")
    async def api_buy(req: ManualBuyRequest) -> dict[str, Any]:
        item = state.radar.get(req.address)
        if item is None:
            raise HTTPException(status_code=404, detail="Token no encontrado en radar")
        snap, res = item
        trade = state.simulator.manual_buy(snap, res)
        if trade is None:
            raise HTTPException(status_code=400, detail="No se pudo abrir (ya abierta, sin saldo o tope alcanzado)")
        return {"ok": True, "trade_id": trade.trade_id}

    @app.post("/api/trade/sell")
    async def api_sell(req: ManualSellRequest) -> dict[str, Any]:
        ok = state.simulator.manual_sell(req.trade_id, req.fraction)
        if not ok:
            raise HTTPException(status_code=404, detail="Trade abierto no encontrado")
        return {"ok": True}

    @app.post("/api/reset")
    async def api_reset() -> dict[str, Any]:
        state.simulator.reset()
        return state.get_state_payload()

    @app.get("/api/live/status")
    async def api_live_status() -> dict[str, Any]:
        return state.solana.get_status_payload()

    @app.post("/api/live/config")
    async def api_live_config(req: LiveConfigUpdateRequest) -> dict[str, Any]:
        sc = state.solana.config
        if req.execution_mode is not None:
            mode_up = str(req.execution_mode).strip().upper()
            if mode_up not in ("SIMULADOR", "DRY_RUN_SOLANA", "LIVE_SOLANA"):
                raise HTTPException(status_code=400, detail="Modo de ejecución inválido")
            if mode_up == "LIVE_SOLANA" and not req.confirm_live:
                raise HTTPException(status_code=400, detail="Debes confirmar explícitamente para activar LIVE_SOLANA")
            if mode_up in ("DRY_RUN_SOLANA", "LIVE_SOLANA") and not state.solana.is_configured:
                raise HTTPException(status_code=400, detail="Configura SOLANA_RPC_URL y SOLANA_PRIVATE_KEY en .env primero")
            sc.execution_mode = mode_up
        if req.trade_sol is not None:
            sc.trade_sol = round(min(sc.hard_max_sol_cap, max(0.005, float(req.trade_sol))), 4)
        if req.priority_fee_sol is not None:
            sc.priority_fee_sol = round(min(0.02, max(0.0001, float(req.priority_fee_sol))), 6)
        if req.buy_slippage_pct is not None:
            sc.buy_slippage_pct = round(min(60.0, max(1.0, float(req.buy_slippage_pct))), 1)
        if req.sell_slippage_pct is not None:
            sc.sell_slippage_pct = round(min(80.0, max(1.0, float(req.sell_slippage_pct))), 1)
        if req.daily_max_loss_sol is not None:
            sc.daily_max_loss_sol = round(max(0.01, float(req.daily_max_loss_sol)), 4)
        if req.max_open_positions is not None:
            sc.max_open_positions = max(1, min(5, int(req.max_open_positions)))
        if req.kill_switch is not None:
            sc.kill_switch = bool(req.kill_switch)
        if req.exit_strategy in ("v2_mitad_45", "v2_aguantar_25"):
            sc.exit_strategy = req.exit_strategy
        return state.solana.get_status_payload()

    @app.post("/api/live/test-connection")
    async def api_live_test_connection() -> dict[str, Any]:
        return await state.solana.test_connection()

    @app.post("/api/live/sell")
    async def api_live_sell(req: LiveManualSellRequest) -> dict[str, Any]:
        ok = await state.solana.execute_sell(req.position_id, req.fraction, "MANUAL_LIVE")
        if not ok:
            raise HTTPException(status_code=400, detail="No se pudo ejecutar venta en Solana")
        return {"ok": True, "status": state.solana.get_status_payload()}

    @app.post("/api/live/panic")
    async def api_live_panic() -> dict[str, Any]:
        res = await state.solana.panic_sell_all()
        res["status"] = state.solana.get_status_payload()
        return res

    @app.post("/api/live/reset-session")
    async def api_live_reset_session() -> dict[str, Any]:
        res = state.solana.reset_session_stats()
        res["status"] = state.solana.get_status_payload()
        return res

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="Visual Web Dashboard & Virtual Simulator for Padre.")
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument("--live", action="store_true", help="Connect to Chrome CDP on trade.padre.gg.")
    mode_grp.add_argument("--demo", action="store_true", help="Run realistic offline live market demo (default).")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="Web dashboard port (default: 8765).")
    parser.add_argument("--cdp-port", type=int, default=9222, help="Chrome remote debugging port (default: 9222).")
    args = parser.parse_args()

    run_mode = "live" if args.live else "demo"
    print(f"Iniciando Dashboard ({run_mode.upper()}) en http://{args.host}:{args.port}")
    app = create_app(mode=run_mode, cdp_port=args.cdp_port, start_background=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
