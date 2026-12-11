from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from bot.models import EvaluationResult, TokenSnapshot

DEFAULT_LOG_PATH = Path(__file__).resolve().parent.parent / "data" / "evaluations.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_evaluation(
    snapshot: TokenSnapshot,
    result: EvaluationResult,
    log_path: Optional[Path] = None,
    tag: str = "live",
) -> Path:
    """Append an evaluation record to evaluations.jsonl for empirical calibration."""
    target = log_path or DEFAULT_LOG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    record: dict[str, Any] = {
        "record_type": "evaluation",
        "logged_at": _utc_now_iso(),
        "tag": tag,
        "symbol": result.symbol,
        "address": result.address,
        "market_cap_usd": snapshot.card.market_cap_usd,
        "volume_usd": snapshot.card.volume_usd,
        "vol_5m_usd": snapshot.security.vol_5m_usd,
        "liquidity_usd": snapshot.security.liquidity_usd,
        "holders": snapshot.card.holders,
        "probability": result.probability,
        "decision": result.decision,
        "mode": result.mode,
        "hard_vetoes": result.hard_vetoes,
        "blocks": [asdict(b) for b in result.blocks],
        "liquidity_zone": asdict(result.liquidity_zone) if result.liquidity_zone else None,
        "wallet_audit": result.wallet_audit,
        "summary": result.summary,
    }
    with target.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return target


def log_outcome(
    symbol: str,
    address: str,
    horizon_minutes: int,
    entry_mc_usd: float,
    outcome_mc_usd: float,
    max_mc_usd: float,
    min_mc_usd: float,
    respected_liquidity_zone: Optional[bool] = None,
    log_path: Optional[Path] = None,
) -> Path:
    """Append a post-evaluation market outcome (+2m/+5m/+15m) for calibration."""
    target = log_path or DEFAULT_LOG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    roi_pct = ((outcome_mc_usd - entry_mc_usd) / entry_mc_usd * 100.0) if entry_mc_usd > 0 else 0.0
    max_roi_pct = ((max_mc_usd - entry_mc_usd) / entry_mc_usd * 100.0) if entry_mc_usd > 0 else 0.0

    record = {
        "record_type": "outcome",
        "logged_at": _utc_now_iso(),
        "symbol": symbol,
        "address": address,
        "horizon_minutes": horizon_minutes,
        "entry_mc_usd": entry_mc_usd,
        "outcome_mc_usd": outcome_mc_usd,
        "max_mc_usd": max_mc_usd,
        "min_mc_usd": min_mc_usd,
        "roi_pct": round(roi_pct, 2),
        "max_roi_pct": round(max_roi_pct, 2),
        "respected_liquidity_zone": respected_liquidity_zone,
    }
    with target.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return target
