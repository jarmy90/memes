from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from bot.decisor_v2 import evaluate_v2_entry
from bot.models import EvaluationResult, TokenSnapshot

DEFAULT_TRADES_PATH = Path(__file__).resolve().parent.parent / "data" / "paper_trades.jsonl"


@dataclass
class SimulatorConfig:
    initial_balance_usd: float = 1000.0
    position_size_usd: float = 250.0
    max_open_positions: int = 2
    daily_stop_loss_usd: float = 300.0
    execution_preset: str = "P1"
    execution_latency_sec: float = 1.5
    platform_fee_pct: float = 1.0
    tx_fee_usd: float = 1.05
    entry_slippage_fee_pct: float = 1.0
    exit_slippage_fee_pct: float = 1.5
    entry_audit_mode: str = "solo_con_wallets"  # decisor_v2 | solo_con_wallets | hibrido_runner | libre_trenches
    exit_strategy: str = "partials_25"  # v2_mitad_45 | v2_aguantar_25 | auto_por_edad | partials_25 | partials_50 | full_100
    auto_trade: bool = True
    hard_stop_loss_pct: float = -25.0
    trailing_stop_from_peak_pct: float = 18.0
    prime_hours_only: bool = False
    stale_trade_timeout_sec: float = 300.0
    stale_pending_order_sec: float = 20.0


@dataclass
class PartialExit:
    timestamp: float
    reason: str
    fraction_of_original: float
    exit_mc: float
    gross_roi_pct: float
    proceeds_usd: float
    pnl_usd: float
    tx_fee_usd: float = 0.0


@dataclass
class PendingOrder:
    order_id: str
    side: str  # BUY | SELL
    symbol: str
    address: str
    created_at: float
    execute_at: float
    signal_mc: float
    reason: str
    trade_id: str = ""
    fraction_of_original: float = 1.0
    audit_source: str = "CON_WALLETS"
    snapshot: Optional[TokenSnapshot] = None
    result: Optional[EvaluationResult] = None


@dataclass
class VirtualTrade:
    trade_id: str
    symbol: str
    address: str
    opened_at: float
    signal_mc: float
    entry_mc: float
    latency_slippage_pct: float
    entry_size_usd: float
    effective_entry_usd: float
    remaining_fraction: float
    current_mc: float
    peak_mc: float
    trough_mc: float
    peak_roi_pct: float
    trough_roi_pct: float
    time_to_peak_sec: float
    entry_probability: float
    entry_mode: str
    entry_block_scores: dict[str, float]
    liquidity_zone: Optional[dict[str, float]]
    entry_holders: int
    entry_liquidity_usd: float
    peak_holders: int
    peak_liquidity_usd: float
    token_regime: str = "ACTIVA_MEDIA"
    exit_profile: str = "MEDIA_COACH"
    audit_source: str = "CON_WALLETS"
    fees_paid_usd: float = 0.0
    mc_history: list[list[float]] = field(default_factory=list)
    exits: list[PartialExit] = field(default_factory=list)
    realized_pnl_usd: float = 0.0
    unrealized_pnl_usd: float = 0.0
    total_pnl_usd: float = 0.0
    status: str = "OPEN"  # OPEN | CLOSED
    closed_at: Optional[float] = None
    close_reason: str = ""
    verdict: str = "LATERAL"  # SUBIO_BIEN | HUNDIDA_RAPIDA | LATERAL
    last_tick_at: float = 0.0


class PaperTradingSimulator:
    """Virtual paper-trading engine with latency, per-click fees, and audit modes."""

    def __init__(
        self,
        config: Optional[SimulatorConfig] = None,
        trades_log_path: Optional[Path] = None,
    ) -> None:
        self.config = config or SimulatorConfig()
        self.trades_log_path = trades_log_path or DEFAULT_TRADES_PATH
        self.balance_usd: float = self.config.initial_balance_usd
        self.open_trades: dict[str, VirtualTrade] = {}
        self.closed_trades: list[VirtualTrade] = []
        self.pending_orders: list[PendingOrder] = []
        self.equity_curve: list[list[float]] = [[time.time(), round(self.balance_usd, 2)]]
        self._seq = 0
        self._order_seq = 0
        self._attempted_auto_keys: set[str] = set()

    def reset(self) -> None:
        self.balance_usd = self.config.initial_balance_usd
        self.open_trades.clear()
        self.closed_trades.clear()
        self.pending_orders.clear()
        self.equity_curve = [[time.time(), round(self.balance_usd, 2)]]
        self._seq = 0
        self._order_seq = 0
        self._attempted_auto_keys.clear()

    def _realized_daily_loss_usd(self) -> float:
        net_realized = sum(t.realized_pnl_usd for t in self.closed_trades) + sum(
            t.realized_pnl_usd for t in self.open_trades.values()
        )
        return max(0.0, -net_realized)

    @property
    def daily_stop_hit(self) -> bool:
        return self._realized_daily_loss_usd() >= self.config.daily_stop_loss_usd

    def _calc_tx_fee(self, amount_usd: float) -> float:
        return round(
            max(0.0, amount_usd * (self.config.platform_fee_pct / 100.0) + self.config.tx_fee_usd),
            2,
        )

    def _current_equity(self) -> float:
        open_mark = 0.0
        for t in self.open_trades.values():
            if t.entry_mc > 0 and t.remaining_fraction > 0:
                mult = t.current_mc / t.entry_mc
                gross_mark = (
                    t.effective_entry_usd
                    * t.remaining_fraction
                    * mult
                    * (1.0 - self.config.exit_slippage_fee_pct / 100.0)
                )
                sell_fee = self._calc_tx_fee(gross_mark)
                open_mark += max(0.0, gross_mark - sell_fee)
        return self.balance_usd + open_mark

    def _record_equity_point(self, now_ts: float) -> None:
        eq = round(self._current_equity(), 2)
        self.equity_curve.append([now_ts, eq])
        if len(self.equity_curve) > 300:
            del self.equity_curve[: len(self.equity_curve) - 300]

    def _refresh_trade_pnl_and_verdict(self, trade: VirtualTrade, now_ts: float) -> None:
        if trade.entry_mc > 0 and trade.remaining_fraction > 0:
            mult = trade.current_mc / trade.entry_mc
            gross_mark = (
                trade.effective_entry_usd
                * trade.remaining_fraction
                * mult
                * (1.0 - self.config.exit_slippage_fee_pct / 100.0)
            )
            sell_fee = self._calc_tx_fee(gross_mark)
            mark_val = max(0.0, gross_mark - sell_fee)
            rem_cost = trade.entry_size_usd * trade.remaining_fraction
            trade.unrealized_pnl_usd = round(mark_val - rem_cost, 2)
        else:
            trade.unrealized_pnl_usd = 0.0

        trade.total_pnl_usd = round(trade.realized_pnl_usd + trade.unrealized_pnl_usd, 2)

        age_sec = (trade.closed_at or now_ts) - trade.opened_at
        if trade.peak_roi_pct >= 40.0:
            trade.verdict = "SUBIO_BIEN"
        elif (trade.trough_roi_pct <= -30.0 and age_sec <= 90.0) or (
            trade.status == "CLOSED" and trade.total_pnl_usd < 0 and age_sec <= 90.0
        ):
            trade.verdict = "HUNDIDA_RAPIDA"
        else:
            trade.verdict = "LATERAL"

    def check_audit_eligibility(
        self,
        snapshot: TokenSnapshot,
        result: EvaluationResult,
        now_ts: Optional[float] = None,
    ) -> tuple[bool, str]:
        """Determine if token meets entry_audit_mode criteria."""
        total_audited = int(result.wallet_audit.get("total_audited", 0))
        mode = self.config.entry_audit_mode

        if mode == "decisor_v2":
            v2 = evaluate_v2_entry(
                snapshot,
                result,
                now_ts=now_ts,
                prime_hours_only=self.config.prime_hours_only,
            )
            return v2.should_enter, v2.profile

        if mode == "solo_con_wallets":
            if total_audited >= 5:
                return True, "CON_WALLETS"
            return False, "BLOQUEADO_SIN_WALLETS"

        if mode == "hibrido_runner":
            if total_audited >= 5:
                return True, "CON_WALLETS"
            card = snapshot.card
            mc = card.market_cap_usd
            vol_5m = snapshot.security.vol_5m_usd or card.volume_usd
            vol_total = max(card.volume_usd, vol_5m)
            vol_mc_5m = (vol_5m / mc) if mc > 0 else 0.0
            vol_mc_tot = (vol_total / mc) if mc > 0 else 0.0
            liq = snapshot.security.liquidity_usd
            if liq <= 0:
                liq = sum(h.remaining_usd for h in snapshot.holders if h.is_pool)
            b1 = result.blocks[0].score_0_100 if len(result.blocks) > 0 else 0.0
            b2 = result.blocks[1].score_0_100 if len(result.blocks) > 1 else 0.0
            holders_ok = card.holders >= 35 and (
                snapshot.prev_holders is None or card.holders >= snapshot.prev_holders - 2
            )
            runner_ok = (
                card.age_verified
                and card.age_minutes <= 5.0
                and card.dev_sold
                and card.top10_pct <= 35.0
                and (vol_mc_5m >= 1.2 or vol_mc_tot >= 1.5)
                and vol_5m >= 5000.0
                and liq >= 3500.0
                and b1 >= 62.0
                and b2 >= 55.0
                and holders_ok
            )
            if runner_ok:
                return True, "RUNNER_FUERA"
            return False, "BLOQUEADO_NO_RUNNER"

        # libre_trenches
        return True, ("CON_WALLETS" if total_audited >= 5 else "TRENCHES_LIBRE")

    def _open_trade_immediate(
        self,
        snapshot: TokenSnapshot,
        result: EvaluationResult,
        fill_mc: float,
        signal_mc: float,
        audit_source: str,
        now_ts: float,
    ) -> Optional[VirtualTrade]:
        addr = snapshot.card.address or snapshot.card.symbol
        if fill_mc <= 0:
            return None
        if any(t.address == addr for t in self.open_trades.values()):
            return None
        if len(self.open_trades) >= self.config.max_open_positions:
            return None
        size = min(self.config.position_size_usd, self.balance_usd)
        if size < 5.0:
            return None

        self._seq += 1
        trade_id = f"SIM-{self._seq:04d}"
        self.balance_usd -= size

        buy_fee = min(self._calc_tx_fee(size), size * 0.5)
        eff_entry = max(
            0.0, (size - buy_fee) * (1.0 - self.config.entry_slippage_fee_pct / 100.0)
        )
        lat_slip = ((fill_mc / signal_mc) - 1.0) * 100.0 if signal_mc > 0 else 0.0

        liq = snapshot.security.liquidity_usd
        if liq <= 0:
            liq = sum(h.remaining_usd for h in snapshot.holders if h.is_pool)

        lz_dict = None
        if result.liquidity_zone is not None:
            lz_dict = {
                "mc_low": result.liquidity_zone.mc_low,
                "mc_high": result.liquidity_zone.mc_high,
            }

        block_scores = {f"B{i+1}": b.score_0_100 for i, b in enumerate(result.blocks)}
        regime = result.regime or "ACTIVA_MEDIA"
        if self.config.exit_strategy == "auto_por_edad":
            exit_profile = {
                "NEW_RUNNER": "RUNNER_RAPIDO",
                "ACTIVA_MEDIA": "MEDIA_COACH",
                "ESTABLECIDA": "ESTABLECIDA",
            }.get(regime, "MEDIA_COACH")
        else:
            exit_profile = self.config.exit_strategy

        trade = VirtualTrade(
            trade_id=trade_id,
            symbol=snapshot.card.symbol,
            address=addr,
            opened_at=now_ts,
            signal_mc=round(signal_mc, 2),
            entry_mc=round(fill_mc, 2),
            latency_slippage_pct=round(lat_slip, 2),
            entry_size_usd=round(size, 2),
            effective_entry_usd=round(eff_entry, 4),
            remaining_fraction=1.0,
            current_mc=fill_mc,
            peak_mc=fill_mc,
            trough_mc=fill_mc,
            peak_roi_pct=0.0,
            trough_roi_pct=0.0,
            time_to_peak_sec=0.0,
            entry_probability=result.probability,
            entry_mode=result.mode,
            entry_block_scores=block_scores,
            liquidity_zone=lz_dict,
            entry_holders=snapshot.card.holders,
            entry_liquidity_usd=liq,
            peak_holders=snapshot.card.holders,
            peak_liquidity_usd=liq,
            token_regime=regime,
            exit_profile=exit_profile,
            audit_source=audit_source,
            fees_paid_usd=round(buy_fee, 2),
            mc_history=[[now_ts, fill_mc]],
            last_tick_at=now_ts,
        )
        self._refresh_trade_pnl_and_verdict(trade, now_ts)
        self.open_trades[trade_id] = trade
        self._record_equity_point(now_ts)
        return trade

    def _queue_buy(
        self,
        snapshot: TokenSnapshot,
        result: EvaluationResult,
        audit_source: str,
        now_ts: float,
    ) -> Optional[VirtualTrade]:
        addr = snapshot.card.address or snapshot.card.symbol
        mc = snapshot.card.market_cap_usd
        if mc <= 0:
            return None
        if any(t.address == addr for t in self.open_trades.values()):
            return None
        if any(o.side == "BUY" and o.address == addr for o in self.pending_orders):
            return None
        pending_buys = sum(1 for o in self.pending_orders if o.side == "BUY")
        if len(self.open_trades) + pending_buys >= self.config.max_open_positions:
            return None
        if min(self.config.position_size_usd, self.balance_usd) < 5.0:
            return None

        lat = max(0.0, self.config.execution_latency_sec)
        if lat <= 0.0:
            return self._open_trade_immediate(snapshot, result, mc, mc, audit_source, now_ts)

        self._order_seq += 1
        self.pending_orders.append(
            PendingOrder(
                order_id=f"ORD-{self._order_seq:04d}",
                side="BUY",
                symbol=snapshot.card.symbol,
                address=addr,
                created_at=now_ts,
                execute_at=now_ts + lat,
                signal_mc=mc,
                reason=result.decision,
                audit_source=audit_source,
                snapshot=snapshot,
                result=result,
            )
        )
        return None

    def _queue_sell(
        self,
        trade: VirtualTrade,
        fraction_of_original: float,
        reason: str,
        now_ts: float,
    ) -> None:
        lat = max(0.0, self.config.execution_latency_sec)
        if lat <= 0.0:
            self._execute_sell_immediate(trade, fraction_of_original, reason, now_ts)
            return

        full_reasons = {
            "STOP_LOSS_HARD",
            "STOP_LOSS_ESTRUCTURAL",
            "TRAILING_STOP",
            "BREAKEVEN_LOCK",
            "TP_100",
            "MANUAL_100",
        }
        for o in self.pending_orders:
            if o.side == "SELL" and o.trade_id == trade.trade_id:
                if o.reason == reason or (o.reason in full_reasons and reason in full_reasons):
                    return

        self._order_seq += 1
        self.pending_orders.append(
            PendingOrder(
                order_id=f"ORD-{self._order_seq:04d}",
                side="SELL",
                symbol=trade.symbol,
                address=trade.address,
                created_at=now_ts,
                execute_at=now_ts + lat,
                signal_mc=trade.current_mc,
                reason=reason,
                trade_id=trade.trade_id,
                fraction_of_original=fraction_of_original,
                audit_source=trade.audit_source,
            )
        )

    def flush_pending_orders(
        self,
        address: str,
        mc: float,
        holders: int = 0,
        liquidity: float = 0.0,
        now_ts: Optional[float] = None,
    ) -> list[VirtualTrade]:
        """Execute any matured pending BUY/SELL orders for address at current live MC."""
        ts = now_ts if now_ts is not None else time.time()
        opened: list[VirtualTrade] = []
        still_pending: list[PendingOrder] = []

        for order in self.pending_orders:
            if order.address == address and ts >= order.execute_at:
                if order.side == "BUY" and order.snapshot is not None and order.result is not None:
                    # Update snapshot metrics to fill moment
                    order.snapshot.card.market_cap_usd = mc
                    if holders > 0:
                        order.snapshot.card.holders = holders
                    if liquidity > 0:
                        order.snapshot.security.liquidity_usd = liquidity
                    t = self._open_trade_immediate(
                        order.snapshot,
                        order.result,
                        fill_mc=mc,
                        signal_mc=order.signal_mc,
                        audit_source=order.audit_source,
                        now_ts=ts,
                    )
                    if t is not None:
                        opened.append(t)
                elif order.side == "SELL":
                    trade = self.open_trades.get(order.trade_id)
                    if trade is not None and trade.status == "OPEN":
                        trade.current_mc = mc
                        self._execute_sell_immediate(
                            trade, order.fraction_of_original, order.reason, ts
                        )
            else:
                still_pending.append(order)

        self.pending_orders = still_pending
        return opened

    def sweep_stale(self, now_ts: Optional[float] = None) -> int:
        """Expire stuck pending BUY orders and close open trades without ticks for too long."""
        ts = now_ts if now_ts is not None else time.time()
        cleaned = 0

        if self.config.stale_pending_order_sec > 0:
            kept: list[PendingOrder] = []
            for o in self.pending_orders:
                if o.side == "BUY" and (ts - o.created_at) >= self.config.stale_pending_order_sec:
                    cleaned += 1
                else:
                    kept.append(o)
            self.pending_orders = kept

        if self.config.stale_trade_timeout_sec > 0:
            for trade in list(self.open_trades.values()):
                last_t = trade.last_tick_at or trade.opened_at
                if (ts - last_t) >= self.config.stale_trade_timeout_sec:
                    self.pending_orders = [
                        o for o in self.pending_orders if not (o.side == "SELL" and o.trade_id == trade.trade_id)
                    ]
                    self._execute_sell_immediate(trade, trade.remaining_fraction, "STALE_TIMEOUT", ts)
                    cleaned += 1

        return cleaned

    def on_evaluation(
        self,
        snapshot: TokenSnapshot,
        result: EvaluationResult,
        now_ts: Optional[float] = None,
    ) -> Optional[VirtualTrade]:
        """Process a new evaluation: flush/tick trades or queue auto-entry if eligible."""
        ts = now_ts if now_ts is not None else snapshot.timestamp or time.time()
        addr = snapshot.card.address or snapshot.card.symbol
        liq = snapshot.security.liquidity_usd
        self.on_price_tick(addr, snapshot.card.market_cap_usd, snapshot.card.holders, liq, ts)
        self.sweep_stale(ts)

        if not self.config.auto_trade or self.daily_stop_hit:
            return None

        if self.config.entry_audit_mode == "decisor_v2":
            v2 = evaluate_v2_entry(
                snapshot,
                result,
                now_ts=ts,
                prime_hours_only=self.config.prime_hours_only,
            )
            if not v2.should_enter:
                return None
            key = f"{addr}:V2"
            if key in self._attempted_auto_keys:
                return None
            self._attempted_auto_keys.add(key)
            return self._queue_buy(snapshot, result, v2.profile, ts)

        if result.decision in ("ENTRAR_TEMPRANO", "ENTRAR_ZONA_LIQUIDEZ"):
            eligible, audit_source = self.check_audit_eligibility(snapshot, result)
            if not eligible:
                return None
            key = f"{addr}:{result.decision}"
            if key in self._attempted_auto_keys and any(
                t.address == addr for t in self.closed_trades[-20:]
            ):
                return None
            self._attempted_auto_keys.add(key)
            return self._queue_buy(snapshot, result, audit_source, ts)
        return None

    def manual_buy(
        self,
        snapshot: TokenSnapshot,
        result: EvaluationResult,
        now_ts: Optional[float] = None,
    ) -> Optional[VirtualTrade]:
        ts = now_ts if now_ts is not None else time.time()
        if self.config.execution_latency_sec <= 0.0:
            return self._open_trade_immediate(
                snapshot,
                result,
                fill_mc=snapshot.card.market_cap_usd,
                signal_mc=snapshot.card.market_cap_usd,
                audit_source="MANUAL",
                now_ts=ts,
            )
        return self._queue_buy(snapshot, result, "MANUAL", ts)

    def _execute_sell_immediate(
        self,
        trade: VirtualTrade,
        fraction_of_original: float,
        reason: str,
        now_ts: float,
    ) -> None:
        sell_frac = min(trade.remaining_fraction, max(0.0, fraction_of_original))
        if sell_frac <= 1e-6:
            return

        mult = trade.current_mc / trade.entry_mc if trade.entry_mc > 0 else 0.0
        gross_roi = (mult - 1.0) * 100.0
        gross_proceeds = (
            trade.effective_entry_usd
            * sell_frac
            * mult
            * (1.0 - self.config.exit_slippage_fee_pct / 100.0)
        )
        sell_fee = self._calc_tx_fee(gross_proceeds)
        proceeds = max(0.0, gross_proceeds - sell_fee)
        allocated_cost = trade.entry_size_usd * sell_frac
        pnl = proceeds - allocated_cost

        self.balance_usd += proceeds
        trade.realized_pnl_usd = round(trade.realized_pnl_usd + pnl, 2)
        trade.fees_paid_usd = round(trade.fees_paid_usd + sell_fee, 2)
        trade.remaining_fraction = round(max(0.0, trade.remaining_fraction - sell_frac), 4)
        trade.exits.append(
            PartialExit(
                timestamp=now_ts,
                reason=reason,
                fraction_of_original=round(sell_frac, 4),
                exit_mc=round(trade.current_mc, 2),
                gross_roi_pct=round(gross_roi, 2),
                proceeds_usd=round(proceeds, 2),
                pnl_usd=round(pnl, 2),
                tx_fee_usd=round(sell_fee, 2),
            )
        )

        if trade.remaining_fraction <= 0.001:
            trade.remaining_fraction = 0.0
            trade.status = "CLOSED"
            trade.closed_at = now_ts
            trade.close_reason = reason
            self._refresh_trade_pnl_and_verdict(trade, now_ts)
            self.open_trades.pop(trade.trade_id, None)
            self.closed_trades.append(trade)
            self._persist_closed_trade(trade)
        else:
            self._refresh_trade_pnl_and_verdict(trade, now_ts)

        self._record_equity_point(now_ts)

    def manual_sell(
        self,
        trade_id: str,
        fraction_of_remaining: float,
        now_ts: Optional[float] = None,
    ) -> bool:
        trade = self.open_trades.get(trade_id)
        if trade is None:
            return False
        ts = now_ts if now_ts is not None else time.time()
        frac = 1.0 if fraction_of_remaining >= 0.99 else max(0.0, min(1.0, fraction_of_remaining))
        orig_frac = trade.remaining_fraction * frac
        label = f"MANUAL_{int(round(frac * 100))}"
        self._queue_sell(trade, orig_frac, label, ts)
        return True

    def on_price_tick(
        self,
        address: str,
        mc: float,
        holders: int = 0,
        liquidity: float = 0.0,
        now_ts: Optional[float] = None,
    ) -> None:
        if mc <= 0:
            return
        ts = now_ts if now_ts is not None else time.time()
        self.flush_pending_orders(address, mc, holders, liquidity, ts)

        matching = [t for t in list(self.open_trades.values()) if t.address == address]
        for trade in matching:
            trade.current_mc = mc
            trade.last_tick_at = ts
            trade.mc_history.append([ts, mc])
            if len(trade.mc_history) > 120:
                del trade.mc_history[: len(trade.mc_history) - 120]

            if mc > trade.peak_mc:
                trade.peak_mc = mc
                trade.time_to_peak_sec = round(max(0.0, ts - trade.opened_at), 1)
            if mc < trade.trough_mc:
                trade.trough_mc = mc
            if holders > trade.peak_holders:
                trade.peak_holders = holders
            if liquidity > trade.peak_liquidity_usd:
                trade.peak_liquidity_usd = liquidity

            roi_pct = (mc / trade.entry_mc - 1.0) * 100.0
            trade.peak_roi_pct = round((trade.peak_mc / trade.entry_mc - 1.0) * 100.0, 2)
            trade.trough_roi_pct = round((trade.trough_mc / trade.entry_mc - 1.0) * 100.0, 2)

            taken_or_pending = {e.reason for e in trade.exits} | {
                o.reason for o in self.pending_orders if o.side == "SELL" and o.trade_id == trade.trade_id
            }

            strat = self.config.exit_strategy
            if strat == "v2_mitad_45":
                if roi_pct <= -48.0:
                    self._queue_sell(trade, trade.remaining_fraction, "STOP_LOSS_HARD", ts)
                    continue
                if trade.status == "OPEN" and roi_pct >= 45.0 and "TP1_50" not in taken_or_pending:
                    self._queue_sell(trade, 0.50, "TP1_50", ts)
                trail_hit = (
                    trade.status == "OPEN"
                    and trade.peak_roi_pct >= 45.0
                    and mc <= trade.peak_mc * 0.82
                )
                if trail_hit and "TRAILING_STOP" not in taken_or_pending:
                    self._queue_sell(trade, trade.remaining_fraction, "TRAILING_STOP", ts)
                elif (
                    trade.status == "OPEN"
                    and "TP1_50" in taken_or_pending
                    and "TRAILING_STOP" not in taken_or_pending
                    and "BREAKEVEN_LOCK" not in taken_or_pending
                    and roi_pct <= 5.0
                ):
                    self._queue_sell(trade, trade.remaining_fraction, "BREAKEVEN_LOCK", ts)
                if trade.status == "OPEN":
                    self._refresh_trade_pnl_and_verdict(trade, ts)
                    self._record_equity_point(ts)
                continue
            if strat == "v2_aguantar_25":
                if roi_pct <= -48.0:
                    self._queue_sell(trade, trade.remaining_fraction, "STOP_LOSS_HARD", ts)
                    continue
                for tp_roi, tp_frac, tp_label in ((35.0, 0.25, "TP1_25"), (70.0, 0.25, "TP2_25"), (120.0, 0.25, "TP3_25")):
                    if trade.status == "OPEN" and roi_pct >= tp_roi and tp_label not in taken_or_pending:
                        self._queue_sell(trade, tp_frac, tp_label, ts)
                trail_hit = (
                    trade.status == "OPEN"
                    and trade.peak_roi_pct >= 45.0
                    and mc <= trade.peak_mc * 0.80
                )
                if trail_hit and "TRAILING_STOP" not in taken_or_pending:
                    self._queue_sell(trade, trade.remaining_fraction, "TRAILING_STOP", ts)
                elif (
                    trade.status == "OPEN"
                    and "TP1_25" in taken_or_pending
                    and "TRAILING_STOP" not in taken_or_pending
                    and "BREAKEVEN_LOCK" not in taken_or_pending
                    and roi_pct <= 5.0
                ):
                    self._queue_sell(trade, trade.remaining_fraction, "BREAKEVEN_LOCK", ts)
                if trade.status == "OPEN":
                    self._refresh_trade_pnl_and_verdict(trade, ts)
                    self._record_equity_point(ts)
                continue
            hard_sl = self.config.hard_stop_loss_pct
            if strat == "auto_por_edad":
                hard_sl = {
                    "NEW_RUNNER": -22.0,
                    "ACTIVA_MEDIA": -25.0,
                    "ESTABLECIDA": -20.0,
                }.get(trade.token_regime, self.config.hard_stop_loss_pct)

            # 1. Flash crash safety net
            if roi_pct <= -30.0:
                self._queue_sell(trade, trade.remaining_fraction, "STOP_LOSS_HARD", ts)
                continue

            # 2. Tight structural stop (holders/liquidity draining while underwater)
            if (
                holders > 0
                and trade.peak_holders > 0
                and liquidity > 0
                and trade.peak_liquidity_usd > 0
                and roi_pct <= -10.0
            ):
                h_drop = (trade.peak_holders - holders) / trade.peak_holders
                l_drop = (trade.peak_liquidity_usd - liquidity) / trade.peak_liquidity_usd
                if (h_drop >= 0.08 and l_drop >= 0.08) or l_drop >= 0.14:
                    self._queue_sell(trade, trade.remaining_fraction, "STOP_LOSS_ESTRUCTURAL", ts)
                    continue

            # 3. Tight hard stop loss (-20% to -25%)
            if roi_pct <= hard_sl:
                self._queue_sell(trade, trade.remaining_fraction, "STOP_LOSS_HARD", ts)
                continue

            # 4. Fast-fail momentum stop (dead trade after 45s without >=+10% bounce)
            if (ts - trade.opened_at) >= 45.0 and trade.peak_roi_pct < 10.0 and roi_pct <= -15.0:
                self._queue_sell(trade, trade.remaining_fraction, "STOP_LOSS_MOMENTUM", ts)
                continue

            if strat == "auto_por_edad":
                regime_profiles = {
                    "NEW_RUNNER": {
                        "tps": ((30.0, 0.25, "TP1_25"), (60.0, 0.25, "TP2_25"), (100.0, 0.25, "TP3_25")),
                        "trail_arm_pct": 35.0,
                        "trail_drop_frac": 0.18,
                        "be_floor_pct": 5.0,
                    },
                    "ESTABLECIDA": {
                        "tps": ((30.0, 0.25, "TP1_25"), (55.0, 0.25, "TP2_25"), (90.0, 0.25, "TP3_25")),
                        "trail_arm_pct": 35.0,
                        "trail_drop_frac": 0.16,
                        "be_floor_pct": 5.0,
                    },
                    "ACTIVA_MEDIA": {
                        "tps": ((60.0, 0.25, "TP1_25"), (110.0, 0.25, "TP2_25"), (180.0, 0.25, "TP3_25")),
                        "trail_arm_pct": 60.0,
                        "trail_drop_frac": 0.22,
                        "be_floor_pct": 8.0,
                    },
                }
                prof = regime_profiles.get(trade.token_regime, regime_profiles["ACTIVA_MEDIA"])
                for tp_roi, tp_frac, tp_label in prof["tps"]:
                    if trade.status == "OPEN" and roi_pct >= tp_roi and tp_label not in taken_or_pending:
                        self._queue_sell(trade, tp_frac, tp_label, ts)
                trail_hit = (
                    trade.status == "OPEN"
                    and trade.peak_roi_pct >= prof["trail_arm_pct"]
                    and mc <= trade.peak_mc * (1.0 - prof["trail_drop_frac"])
                )
                if trail_hit and "TRAILING_STOP" not in taken_or_pending:
                    self._queue_sell(trade, trade.remaining_fraction, "TRAILING_STOP", ts)
                elif (
                    trade.status == "OPEN"
                    and "TP1_25" in taken_or_pending
                    and "TRAILING_STOP" not in taken_or_pending
                    and "BREAKEVEN_LOCK" not in taken_or_pending
                    and roi_pct <= prof["be_floor_pct"]
                ):
                    self._queue_sell(trade, trade.remaining_fraction, "BREAKEVEN_LOCK", ts)
            elif strat == "partials_25":
                for tp_roi, tp_frac, tp_label in ((35.0, 0.25, "TP1_25"), (70.0, 0.25, "TP2_25"), (120.0, 0.25, "TP3_25")):
                    if trade.status == "OPEN" and roi_pct >= tp_roi and tp_label not in taken_or_pending:
                        self._queue_sell(trade, tp_frac, tp_label, ts)
                trail_hit = (
                    trade.status == "OPEN"
                    and trade.peak_roi_pct >= 40.0
                    and mc <= trade.peak_mc * (1.0 - self.config.trailing_stop_from_peak_pct / 100.0)
                )
                if trail_hit and "TRAILING_STOP" not in taken_or_pending:
                    self._queue_sell(trade, trade.remaining_fraction, "TRAILING_STOP", ts)
                elif (
                    trade.status == "OPEN"
                    and "TP1_25" in taken_or_pending
                    and "TRAILING_STOP" not in taken_or_pending
                    and "BREAKEVEN_LOCK" not in taken_or_pending
                    and roi_pct <= 5.0
                ):
                    self._queue_sell(trade, trade.remaining_fraction, "BREAKEVEN_LOCK", ts)
            elif strat == "partials_50":
                if roi_pct >= 80.0 and "TP1_50" not in taken_or_pending:
                    self._queue_sell(trade, 0.50, "TP1_50", ts)
                if trade.status == "OPEN" and trade.peak_roi_pct >= 100.0:
                    trail_mc = trade.peak_mc * (1.0 - 25.0 / 100.0)
                    if mc <= trail_mc:
                        self._queue_sell(trade, trade.remaining_fraction, "TRAILING_STOP", ts)
            elif strat == "full_100":
                if roi_pct >= 100.0 and "TP_100" not in taken_or_pending:
                    self._queue_sell(trade, trade.remaining_fraction, "TP_100", ts)

            if trade.status == "OPEN":
                self._refresh_trade_pnl_and_verdict(trade, ts)
                self._record_equity_point(ts)

    def _persist_closed_trade(self, trade: VirtualTrade) -> None:
        try:
            self.trades_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.trades_log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(trade), ensure_ascii=False) + "\n")
        except OSError:
            pass

    def get_pending_orders_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "order_id": o.order_id,
                "side": o.side,
                "symbol": o.symbol,
                "address": o.address,
                "reason": o.reason,
                "signal_mc": round(o.signal_mc, 2),
                "created_at": o.created_at,
                "execute_at": o.execute_at,
                "audit_source": o.audit_source,
            }
            for o in self.pending_orders
        ]

    def get_summary(self) -> dict[str, Any]:
        all_trades = list(self.open_trades.values()) + self.closed_trades
        realized = sum(t.realized_pnl_usd for t in all_trades)
        unrealized = sum(t.unrealized_pnl_usd for t in self.open_trades.values())
        equity = self._current_equity()
        total_fees = sum(t.fees_paid_usd for t in all_trades)
        avg_lat_slip = (
            round(sum(t.latency_slippage_pct for t in all_trades) / len(all_trades), 2)
            if all_trades
            else 0.0
        )

        closed = self.closed_trades
        winners = [t for t in closed if t.total_pnl_usd > 0]
        losers = [t for t in closed if t.total_pnl_usd < 0]
        gross_win = sum(t.total_pnl_usd for t in winners)
        gross_loss = abs(sum(t.total_pnl_usd for t in losers))
        profit_factor = (
            round(gross_win / gross_loss, 2)
            if gross_loss > 0
            else (99.0 if gross_win > 0 else 0.0)
        )

        win_rate = round(len(winners) / len(closed) * 100.0, 1) if closed else 0.0
        avg_peak = (
            round(sum(t.peak_roi_pct for t in all_trades) / len(all_trades), 1)
            if all_trades
            else 0.0
        )
        avg_trough = (
            round(sum(t.trough_roi_pct for t in all_trades) / len(all_trades), 1)
            if all_trades
            else 0.0
        )

        fast_dumps = [t for t in all_trades if t.verdict == "HUNDIDA_RAPIDA"]
        good_rises = [t for t in all_trades if t.verdict == "SUBIO_BIEN"]

        def _avg_blocks(trades: list[VirtualTrade]) -> dict[str, float]:
            if not trades:
                return {"B1": 0.0, "B2": 0.0, "B3": 0.0, "B4": 0.0}
            return {
                k: round(sum(t.entry_block_scores.get(k, 0.0) for t in trades) / len(trades), 1)
                for k in ("B1", "B2", "B3", "B4")
            }

        return {
            "balance_usd": round(self.balance_usd, 2),
            "equity_usd": round(equity, 2),
            "realized_pnl_usd": round(realized, 2),
            "unrealized_pnl_usd": round(unrealized, 2),
            "net_pnl_usd": round(realized + unrealized, 2),
            "total_fees_paid_usd": round(total_fees, 2),
            "avg_latency_slippage_pct": avg_lat_slip,
            "pending_orders_count": len(self.pending_orders),
            "total_trades": len(all_trades),
            "open_count": len(self.open_trades),
            "closed_count": len(closed),
            "winners_count": len(winners),
            "win_rate_pct": win_rate,
            "profit_factor": profit_factor,
            "avg_peak_roi_pct": avg_peak,
            "avg_trough_roi_pct": avg_trough,
            "good_rises_count": len(good_rises),
            "fast_dumps_count": len(fast_dumps),
            "daily_loss_used_usd": round(self._realized_daily_loss_usd(), 2),
            "daily_stop_loss_usd": self.config.daily_stop_loss_usd,
            "daily_stop_hit": self.daily_stop_hit,
            "block_diagnostics": {
                "subio_bien": _avg_blocks(good_rises),
                "hundida_rapida": _avg_blocks(fast_dumps),
            },
        }
