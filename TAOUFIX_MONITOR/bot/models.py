from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class OutsideCard:
    """Metrics visible on the outside Trenches/New/Trending card in Padre."""

    symbol: str
    name: str = ""
    address: str = ""
    age_minutes: float = 0.0
    volume_usd: float = 0.0
    market_cap_usd: float = 0.0
    holders: int = 0
    active_viewers: int = 0
    dev_sold: bool = False
    top10_pct: float = 0.0
    snipers_count: int = 0
    snipers_pct: float = 0.0
    insiders_pct: float = 0.0
    bundlers_or_fresh_pct: float = 0.0
    dev_migrated: int = 0
    dev_total_tokens: int = 0
    pro_holders: int = 0
    is_likely_scam: bool = False
    curve_progress: float = 0.0
    app_vol_count: int = 0
    age_verified: bool = True


@dataclass
class SecurityPanel:
    """Metrics visible inside the Padre 5M Vol + Token Data & Security panel."""

    vol_5m_usd: float = 0.0
    buys_count: int = 0
    buys_usd: float = 0.0
    sells_count: int = 0
    sells_usd: float = 0.0
    net_vol_usd: float = 0.0
    liquidity_usd: float = 0.0
    top10_pct: float = 0.0
    dev_holding_pct: float = 0.0
    snipers_pct: float = 0.0
    snipers_count: int = 0
    insiders_pct: float = 0.0
    bundles_pct: float = 0.0
    burned_liq_pct: float = 0.0
    fresh_buys: int = 0
    fresh_holding_pct: float = 0.0
    mint_auth: bool = False
    freeze_auth: bool = False
    pro_vol_1h_pct: float = 0.0


@dataclass
class HolderRow:
    """Single row from the Padre Top 50 Holders / Top Traders table."""

    rank: int
    address: str
    label: str = ""
    is_pool: bool = False
    is_fresh: bool = False
    is_bundler: bool = False
    is_sniper: bool = False
    is_insider: bool = False
    sol_balance: float = 0.0
    bought_usd: float = 0.0
    bought_avg_mc_usd: float = 0.0
    sold_usd: float = 0.0
    sold_avg_mc_usd: float = 0.0
    unrealized_pnl_usd: float = 0.0
    fees_paid_usd: float = 0.0
    remaining_usd: float = 0.0
    remaining_pct: float = 0.0
    funded_by: str = ""
    funded_age_hours: Optional[float] = None
    funded_cluster_size: int = 1
    held_seconds: Optional[float] = None


@dataclass
class Candle:
    """OHLCV candle expressed in Market Cap USD."""

    timestamp: float
    open_mc: float
    high_mc: float
    low_mc: float
    close_mc: float
    volume_usd: float = 0.0


@dataclass
class TokenSnapshot:
    """Complete point-in-time snapshot of a token on Padre."""

    timestamp: float
    card: OutsideCard
    security: SecurityPanel
    holders: list[HolderRow] = field(default_factory=list)
    candles: list[Candle] = field(default_factory=list)
    prev_holders: Optional[int] = None
    prev_liquidity_usd: Optional[float] = None
    prev_vol_5m_usd: Optional[float] = None
    holders_vel_5s: int = 0
    liq_vel_5s_pct: float = 0.0
    peak_mc_seen: float = 0.0
    drawdown_from_peak_pct: float = 0.0


@dataclass
class LiquidityZone:
    """Detected horizontal demand / liquidity zone (the purple rectangle)."""

    mc_low: float
    mc_high: float
    strength: float
    wick_touches: int
    holder_cluster_pct: float
    source_note: str = ""


@dataclass
class BlockScore:
    """Output score and explanations for one of the 4 conditional blocks."""

    name: str
    raw_delta_log_odds: float
    score_0_100: float
    signals: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class EvaluationResult:
    """Full conditional probability verdict for a TokenSnapshot."""

    symbol: str
    address: str
    probability: float
    decision: str  # ENTRAR_TEMPRANO | ENTRAR_ZONA_LIQUIDEZ | ESPERAR_ZONA_LIQUIDEZ | DESCARTAR
    mode: str
    blocks: list[BlockScore]
    liquidity_zone: Optional[LiquidityZone]
    wallet_audit: dict[str, Any]
    regime: str = "ACTIVA_MEDIA"  # NEW_RUNNER | ACTIVA_MEDIA | ESTABLECIDA
    hard_vetoes: list[str] = field(default_factory=list)
    summary: str = ""
