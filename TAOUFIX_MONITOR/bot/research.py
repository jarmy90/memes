from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from bot.models import EvaluationResult, TokenSnapshot

MADRID_TZ = timezone(timedelta(hours=1))


def madrid_session_from_hour(hour: int) -> str:
    """Classify a Madrid hour (0-23) with 20:00-05:00 prioritized as California/USA prime."""
    h = int(hour) % 24
    if h >= 20 or h < 5:
        return "PRIME_USA_20_05"
    if 5 <= h <= 13:
        return "MANANA_EU"
    return "TARDE_PRE_USA"


def madrid_hour_and_session(ts: float) -> tuple[int, str]:
    """Return (hour_0_23, session_bucket) in Europe/Madrid fixed UTC+1."""
    dt = datetime.fromtimestamp(float(ts), tz=MADRID_TZ)
    return dt.hour, madrid_session_from_hour(dt.hour)

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_RESEARCH_DB = WORKSPACE_DIR / "data" / "research.db"

_HORIZONS: tuple[tuple[str, float], ...] = (
    ("mc_30s", 30.0),
    ("mc_1m", 60.0),
    ("mc_2m", 120.0),
    ("mc_5m", 300.0),
    ("mc_10m", 600.0),
    ("mc_15m", 900.0),
    ("mc_30m", 1800.0),
)

_COLUMNS: tuple[str, ...] = (
    "obs_id",
    "session_id",
    "address",
    "symbol",
    "t0",
    "obs_reason",
    "mc_0",
    "vol_5m_0",
    "vol_total_0",
    "vol_mc_ratio_0",
    "net_vol_0",
    "net_vol_ratio_0",
    "buys_0",
    "sells_0",
    "liq_0",
    "liq_mc_ratio_0",
    "app_vol_count_0",
    "age_min_0",
    "age_verified_0",
    "regime_0",
    "holders_0",
    "pro_holders_0",
    "pro_ratio_0",
    "dev_migrated_0",
    "dev_total_0",
    "top10_pct_0",
    "dev_pct_0",
    "snipers_count_0",
    "snipers_pct_0",
    "insiders_pct_0",
    "bundles_pct_0",
    "fresh_pct_0",
    "fresh_buys_0",
    "fresh_buys_ratio_0",
    "is_likely_scam_0",
    "wallets_audited_0",
    "organic_ratio_0",
    "suspicious_ratio_0",
    "zero_buy_0",
    "cluster_0",
    "cloned_0",
    "fresh_wallets_0",
    "fresh_wallet_ratio_0",
    "bundler_wallets_0",
    "real_cex_wallets_0",
    "trapped_ratio_0",
    "top_retention_0",
    "has_lz_0",
    "lz_low_0",
    "lz_high_0",
    "in_lz_0",
    "dist_to_lz_pct_0",
    "peak_mc_before_0",
    "drawdown_from_peak_0",
    "holders_delta_0",
    "liq_delta_pct_0",
    "b1_0",
    "b2_0",
    "b3_0",
    "b4_0",
    "prob_0",
    "decision_0",
    "display_decision_0",
    "mode_0",
    "audit_eligible_0",
    "audit_source_0",
    "vetoes_0",
    "fill_mc",
    "fill_ts",
    "last_ts",
    "last_mc",
    "ticks_after",
    "tracked_sec",
    "mc_30s",
    "mc_1m",
    "mc_2m",
    "mc_5m",
    "mc_10m",
    "mc_15m",
    "mc_30m",
    "mfe_mc",
    "mfe_pct",
    "time_to_mfe_sec",
    "mae_mc",
    "mae_pct",
    "time_to_mae_sec",
    "hit_p30_vs_m35",
    "hit_p50_vs_m35",
    "hit_p100_vs_m35",
    "shadow_pnl_usd",
    "shadow_closed",
    "shadow_close_reason",
    "hour_madrid_0",
    "session_bucket_0",
    "holders_vel_30s",
    "vol_vel_30s",
    "liq_vel_30s_pct",
    "mc_vel_30s_pct",
    "holders_vel_5s",
    "vol_vel_5s",
    "liq_vel_5s_pct",
    "mc_vel_5s_pct",
    "trajectory_json",
)


@dataclass
class _ShadowSimState:
    effective_entry_usd: float = 0.0
    remaining_fraction: float = 1.0
    realized_pnl_usd: float = 0.0
    taken: set[str] = field(default_factory=set)
    closed: bool = False
    close_reason: str = ""


@dataclass
class _ActiveObs:
    row: dict[str, Any]
    sim: _ShadowSimState = field(default_factory=_ShadowSimState)
    dirty: bool = True
    traj_points: list[list[Any]] = field(default_factory=list)
    last_traj_elapsed: float = 0.0
    vel_5s_locked: bool = False


class ResearchRecorder:
    """Shadow research recorder tracking every live coin forward (entered & discarded)."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        enabled: bool = True,
        latency_sec: float = 1.5,
        position_size_usd: float = 250.0,
        platform_fee_pct: float = 1.0,
        tx_fee_usd: float = 1.05,
        entry_slip_pct: float = 1.0,
        exit_slip_pct: float = 1.5,
        max_track_sec: float = 1800.0,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_RESEARCH_DB
        self.enabled = enabled
        self.latency_sec = float(latency_sec)
        self.position_size_usd = float(position_size_usd)
        self.platform_fee_pct = float(platform_fee_pct)
        self.tx_fee_usd = float(tx_fee_usd)
        self.entry_slip_pct = float(entry_slip_pct)
        self.exit_slip_pct = float(exit_slip_pct)
        self.max_track_sec = float(max_track_sec)

        self.session_id = uuid.uuid4().hex[:12]
        self._seq = 0
        self._active: dict[str, list[_ActiveObs]] = {}
        # Observaciones que cruzan max_track_sec en este tick: ya cumplieron su
        # ultimo horizonte y se guardan una vez mas antes de salir de RAM.
        self._pending_final: list[_ActiveObs] = []
        self._obs_count_by_addr: dict[str, int] = {}
        self._peak_mc_by_addr: dict[str, float] = {}
        self._recent_by_addr: dict[str, list[tuple[float, float, int, float, float]]] = {}
        self._last_flush_ts = time.time()
        self._conn: Optional[sqlite3.Connection] = None

        if self.enabled:
            self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS observations (
                obs_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                address TEXT NOT NULL,
                symbol TEXT NOT NULL,
                t0 REAL NOT NULL,
                obs_reason TEXT NOT NULL,
                mc_0 REAL,
                vol_5m_0 REAL,
                vol_total_0 REAL,
                vol_mc_ratio_0 REAL,
                net_vol_0 REAL,
                net_vol_ratio_0 REAL,
                buys_0 INTEGER,
                sells_0 INTEGER,
                liq_0 REAL,
                liq_mc_ratio_0 REAL,
                app_vol_count_0 INTEGER,
                age_min_0 REAL,
                age_verified_0 INTEGER,
                regime_0 TEXT,
                holders_0 INTEGER,
                pro_holders_0 INTEGER,
                pro_ratio_0 REAL,
                dev_migrated_0 INTEGER,
                dev_total_0 INTEGER,
                top10_pct_0 REAL,
                dev_pct_0 REAL,
                snipers_count_0 INTEGER,
                snipers_pct_0 REAL,
                insiders_pct_0 REAL,
                bundles_pct_0 REAL,
                fresh_pct_0 REAL,
                fresh_buys_0 INTEGER,
                fresh_buys_ratio_0 REAL,
                is_likely_scam_0 INTEGER,
                wallets_audited_0 INTEGER,
                organic_ratio_0 REAL,
                suspicious_ratio_0 REAL,
                zero_buy_0 INTEGER,
                cluster_0 INTEGER,
                cloned_0 INTEGER,
                fresh_wallets_0 INTEGER,
                fresh_wallet_ratio_0 REAL,
                bundler_wallets_0 INTEGER,
                real_cex_wallets_0 INTEGER,
                trapped_ratio_0 REAL,
                top_retention_0 REAL,
                has_lz_0 INTEGER,
                lz_low_0 REAL,
                lz_high_0 REAL,
                in_lz_0 INTEGER,
                dist_to_lz_pct_0 REAL,
                peak_mc_before_0 REAL,
                drawdown_from_peak_0 REAL,
                holders_delta_0 INTEGER,
                liq_delta_pct_0 REAL,
                b1_0 REAL,
                b2_0 REAL,
                b3_0 REAL,
                b4_0 REAL,
                prob_0 REAL,
                decision_0 TEXT,
                display_decision_0 TEXT,
                mode_0 TEXT,
                audit_eligible_0 INTEGER,
                audit_source_0 TEXT,
                vetoes_0 TEXT,
                fill_mc REAL,
                fill_ts REAL,
                last_ts REAL,
                last_mc REAL,
                ticks_after INTEGER,
                tracked_sec REAL,
                mc_30s REAL,
                mc_1m REAL,
                mc_2m REAL,
                mc_5m REAL,
                mc_10m REAL,
                mc_15m REAL,
                mc_30m REAL,
                mfe_mc REAL,
                mfe_pct REAL,
                time_to_mfe_sec REAL,
                mae_mc REAL,
                mae_pct REAL,
                time_to_mae_sec REAL,
                hit_p30_vs_m35 INTEGER,
                hit_p50_vs_m35 INTEGER,
                hit_p100_vs_m35 INTEGER,
                shadow_pnl_usd REAL,
                shadow_closed INTEGER,
                shadow_close_reason TEXT,
                hour_madrid_0 INTEGER DEFAULT -1,
                session_bucket_0 TEXT DEFAULT '',
                holders_vel_30s INTEGER DEFAULT 0,
                vol_vel_30s REAL DEFAULT 0.0,
                liq_vel_30s_pct REAL DEFAULT 0.0,
                mc_vel_30s_pct REAL DEFAULT 0.0,
                holders_vel_5s INTEGER DEFAULT 0,
                vol_vel_5s REAL DEFAULT 0.0,
                liq_vel_5s_pct REAL DEFAULT 0.0,
                mc_vel_5s_pct REAL DEFAULT 0.0,
                trajectory_json TEXT DEFAULT ''
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_obs_addr ON observations(address);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_obs_dec ON observations(display_decision_0);")
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(observations)").fetchall()}
        extra_migrations = (
            ("fresh_wallets_0", "INTEGER DEFAULT 0"),
            ("fresh_wallet_ratio_0", "REAL DEFAULT 0.0"),
            ("bundler_wallets_0", "INTEGER DEFAULT 0"),
            ("real_cex_wallets_0", "INTEGER DEFAULT 0"),
            ("trapped_ratio_0", "REAL DEFAULT 0.0"),
            ("top_retention_0", "REAL DEFAULT 0.0"),
            ("hour_madrid_0", "INTEGER DEFAULT -1"),
            ("session_bucket_0", "TEXT DEFAULT ''"),
            ("holders_vel_30s", "INTEGER DEFAULT 0"),
            ("vol_vel_30s", "REAL DEFAULT 0.0"),
            ("liq_vel_30s_pct", "REAL DEFAULT 0.0"),
            ("mc_vel_30s_pct", "REAL DEFAULT 0.0"),
            ("holders_vel_5s", "INTEGER DEFAULT 0"),
            ("vol_vel_5s", "REAL DEFAULT 0.0"),
            ("liq_vel_5s_pct", "REAL DEFAULT 0.0"),
            ("mc_vel_5s_pct", "REAL DEFAULT 0.0"),
            ("trajectory_json", "TEXT DEFAULT ''"),
        )
        for col_name, col_type in extra_migrations:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE observations ADD COLUMN {col_name} {col_type}")
        conn.commit()
        self._conn = conn

    def _calc_fee(self, amount_usd: float) -> float:
        return max(0.0, amount_usd * (self.platform_fee_pct / 100.0) + self.tx_fee_usd)

    def _init_shadow_fill(self, obs: _ActiveObs, mc: float, ts: float) -> None:
        r = obs.row
        r["fill_mc"] = round(mc, 2)
        r["fill_ts"] = round(ts, 3)
        r["mfe_mc"] = round(mc, 2)
        r["mfe_pct"] = 0.0
        r["time_to_mfe_sec"] = 0.0
        r["mae_mc"] = round(mc, 2)
        r["mae_pct"] = 0.0
        r["time_to_mae_sec"] = 0.0

        buy_fee = min(self._calc_fee(self.position_size_usd), self.position_size_usd * 0.5)
        eff_entry = max(0.0, (self.position_size_usd - buy_fee) * (1.0 - self.entry_slip_pct / 100.0))
        obs.sim.effective_entry_usd = eff_entry
        obs.sim.remaining_fraction = 1.0
        obs.sim.realized_pnl_usd = 0.0
        obs.sim.taken = set()
        obs.sim.closed = False
        obs.sim.close_reason = ""
        self._update_shadow_pnl(obs, mc)

    def _sell_shadow_fraction(self, obs: _ActiveObs, frac_orig: float, mc: float, reason: str) -> None:
        sim = obs.sim
        fill_mc = float(obs.row["fill_mc"] or 0.0)
        if sim.closed or fill_mc <= 0:
            return
        sell_frac = min(sim.remaining_fraction, max(0.0, frac_orig))
        if sell_frac <= 1e-6:
            return
        mult = mc / fill_mc
        gross = sim.effective_entry_usd * sell_frac * mult * (1.0 - self.exit_slip_pct / 100.0)
        fee = self._calc_fee(gross)
        proceeds = max(0.0, gross - fee)
        cost = self.position_size_usd * sell_frac
        sim.realized_pnl_usd += proceeds - cost
        sim.remaining_fraction = round(max(0.0, sim.remaining_fraction - sell_frac), 4)
        sim.taken.add(reason)
        if sim.remaining_fraction <= 0.001:
            sim.remaining_fraction = 0.0
            sim.closed = True
            sim.close_reason = reason

    def _update_shadow_pnl(self, obs: _ActiveObs, mc: float) -> None:
        r = obs.row
        sim = obs.sim
        fill_mc = float(r["fill_mc"] or 0.0)
        if fill_mc <= 0:
            return
        roi_pct = (mc / fill_mc - 1.0) * 100.0

        if not sim.closed:
            if roi_pct <= -35.0:
                self._sell_shadow_fraction(obs, sim.remaining_fraction, mc, "STOP_LOSS_HARD")
            else:
                for tp_roi, tp_frac, tp_lbl in ((30.0, 0.25, "TP1_25"), (60.0, 0.25, "TP2_25"), (100.0, 0.25, "TP3_25")):
                    if not sim.closed and roi_pct >= tp_roi and tp_lbl not in sim.taken:
                        self._sell_shadow_fraction(obs, tp_frac, mc, tp_lbl)

                peak_mc = float(r["mfe_mc"] or fill_mc)
                peak_roi = float(r["mfe_pct"] or 0.0)
                if not sim.closed and peak_roi >= 35.0 and mc <= peak_mc * (1.0 - 0.18):
                    self._sell_shadow_fraction(obs, sim.remaining_fraction, mc, "TRAILING_STOP")
                elif not sim.closed and "TP1_25" in sim.taken and roi_pct <= 5.0:
                    self._sell_shadow_fraction(obs, sim.remaining_fraction, mc, "BREAKEVEN_LOCK")

        unrealized = 0.0
        if not sim.closed and sim.remaining_fraction > 0.001:
            mult = mc / fill_mc
            gross_mark = sim.effective_entry_usd * sim.remaining_fraction * mult * (1.0 - self.exit_slip_pct / 100.0)
            fee_mark = self._calc_fee(gross_mark)
            mark_val = max(0.0, gross_mark - fee_mark)
            rem_cost = self.position_size_usd * sim.remaining_fraction
            unrealized = mark_val - rem_cost

        r["shadow_pnl_usd"] = round(sim.realized_pnl_usd + unrealized, 2)
        r["shadow_closed"] = 1 if sim.closed else 0
        r["shadow_close_reason"] = sim.close_reason

    def _backfill_initial_features(self, r: dict[str, Any], snap: TokenSnapshot) -> None:
        c = snap.card
        sec = snap.security
        mc0 = float(r.get("mc_0") or 0.0)
        if int(r.get("holders_0") or 0) == 0 and c.holders > 0:
            r["holders_0"] = c.holders
            r["pro_holders_0"] = c.pro_holders
            r["pro_ratio_0"] = round(c.pro_holders / max(c.holders, 1), 3)
            fb = int(r.get("fresh_buys_0") or sec.fresh_buys or 0)
            r["fresh_buys_0"] = fb
            r["fresh_buys_ratio_0"] = round(fb / max(c.holders, 1), 3)
        if float(r.get("liq_0") or 0.0) == 0.0 and sec.liquidity_usd > 0:
            r["liq_0"] = round(float(sec.liquidity_usd), 2)
            if mc0 > 0:
                r["liq_mc_ratio_0"] = round(float(sec.liquidity_usd) / mc0, 3)
        if float(r.get("vol_5m_0") or 0.0) == 0.0 and sec.vol_5m_usd > 0:
            v5 = float(sec.vol_5m_usd)
            r["vol_5m_0"] = round(v5, 2)
            if mc0 > 0:
                r["vol_mc_ratio_0"] = round(v5 / mc0, 3)
            r["net_vol_0"] = round(sec.net_vol_usd, 2)
            r["net_vol_ratio_0"] = round(sec.net_vol_usd / max(v5, 1.0), 3)
            r["buys_0"] = sec.buys_count
            r["sells_0"] = sec.sells_count
        top10_cur = max(c.top10_pct, sec.top10_pct)
        if float(r.get("top10_pct_0") or 0.0) == 0.0 and top10_cur > 0:
            r["top10_pct_0"] = round(top10_cur, 2)
            r["dev_pct_0"] = round(sec.dev_holding_pct, 2)
            r["snipers_count_0"] = max(c.snipers_count, sec.snipers_count)
            r["snipers_pct_0"] = round(max(c.snipers_pct, sec.snipers_pct), 2)
            r["insiders_pct_0"] = round(max(c.insiders_pct, sec.insiders_pct), 2)
            r["bundles_pct_0"] = round(sec.bundles_pct, 2)
        if int(r.get("age_verified_0") or 0) == 0 and c.age_verified:
            r["age_min_0"] = round(c.age_minutes, 2)
            r["age_verified_0"] = 1

    def _backfill_wallet_audit(
        self,
        r: dict[str, Any],
        res: EvaluationResult,
        display_decision: str,
        audit_eligible: bool,
        audit_source: str,
    ) -> None:
        wa = res.wallet_audit or {}
        total_w = int(wa.get("total_audited", 0))
        if int(r.get("wallets_audited_0") or 0) > 0 or total_w < 5:
            return
        fresh_w = int(wa.get("fresh_wallets", 0))
        r["wallets_audited_0"] = total_w
        r["organic_ratio_0"] = float(wa.get("organic_ratio", 0.0))
        r["suspicious_ratio_0"] = float(wa.get("suspicious_ratio", 0.0))
        r["zero_buy_0"] = int(wa.get("zero_buy_wallets", 0))
        r["cluster_0"] = int(wa.get("cluster_wallets", 0))
        r["cloned_0"] = int(wa.get("cloned_buy_pairs", 0))
        r["fresh_wallets_0"] = fresh_w
        r["fresh_wallet_ratio_0"] = round(fresh_w / max(total_w, 1), 3)
        r["bundler_wallets_0"] = int(wa.get("bundler_wallets", 0))
        r["real_cex_wallets_0"] = int(wa.get("real_cex_wallets", 0))
        r["trapped_ratio_0"] = float(wa.get("trapped_ratio", 0.0))
        r["top_retention_0"] = float(wa.get("top_active_retention", 0.0))
        b_scores = [b.score_0_100 for b in res.blocks]
        if len(b_scores) >= 3:
            r["b3_0"] = round(b_scores[2], 1)
        r["prob_0"] = round(res.probability * 100.0, 2)
        r["decision_0"] = res.decision
        r["display_decision_0"] = display_decision
        r["audit_eligible_0"] = 1 if audit_eligible else 0
        r["audit_source_0"] = audit_source

    def _update_observation(
        self,
        obs: _ActiveObs,
        snap: TokenSnapshot,
        res: EvaluationResult,
        display_decision: str,
        audit_eligible: bool,
        audit_source: str,
        mc: float,
        ts: float,
    ) -> None:
        r = obs.row
        elapsed = max(0.0, ts - float(r["t0"]))
        if elapsed > self.max_track_sec + 60.0:
            return

        if elapsed <= 5.0:
            self._backfill_initial_features(r, snap)
        if elapsed <= 25.0:
            self._backfill_wallet_audit(r, res, display_decision, audit_eligible, audit_source)

        if not obs.vel_5s_locked and 4.0 <= elapsed <= 10.0:
            h0 = int(r.get("holders_0") or 0)
            v0 = float(r.get("vol_5m_0") or 0.0)
            l0 = float(r.get("liq_0") or 0.0)
            mc0 = float(r.get("mc_0") or 0.0)
            liq_cur = float(snap.security.liquidity_usd)
            v5_cur = float(snap.security.vol_5m_usd)
            r["holders_vel_5s"] = snap.card.holders - h0
            r["vol_vel_5s"] = round(v5_cur - v0, 2)
            r["liq_vel_5s_pct"] = round(((liq_cur - l0) / l0) * 100.0, 2) if l0 > 0 else 0.0
            r["mc_vel_5s_pct"] = round(((mc - mc0) / mc0) * 100.0, 2) if mc0 > 0 else 0.0
            obs.vel_5s_locked = True

        r["last_ts"] = round(ts, 3)
        r["last_mc"] = round(mc, 2)
        r["ticks_after"] = int(r["ticks_after"]) + 1
        r["tracked_sec"] = round(elapsed, 1)

        for col, h_sec in _HORIZONS:
            if r[col] is None and elapsed >= h_sec:
                r[col] = round(mc, 2)

        if float(r["fill_mc"] or 0.0) <= 0.0 and elapsed >= self.latency_sec:
            self._init_shadow_fill(obs, mc, ts)

        fill_mc = float(r["fill_mc"] or 0.0)
        new_mfe = False
        new_mae = False
        if fill_mc > 0.0:
            roi_pct = (mc / fill_mc - 1.0) * 100.0
            fill_elapsed = max(0.0, ts - float(r["fill_ts"] or ts))
            if r["mfe_mc"] is None or mc > float(r["mfe_mc"]):
                r["mfe_mc"] = round(mc, 2)
                r["mfe_pct"] = round(roi_pct, 2)
                r["time_to_mfe_sec"] = round(fill_elapsed, 1)
                new_mfe = True
            if r["mae_mc"] is None or mc < float(r["mae_mc"]):
                r["mae_mc"] = round(mc, 2)
                r["mae_pct"] = round(roi_pct, 2)
                r["time_to_mae_sec"] = round(fill_elapsed, 1)
                new_mae = True

            for flag_col, target in (("hit_p30_vs_m35", 30.0), ("hit_p50_vs_m35", 50.0), ("hit_p100_vs_m35", 100.0)):
                if int(r[flag_col]) == 0:
                    if roi_pct >= target:
                        r[flag_col] = 1
                    elif roi_pct <= -35.0:
                        r[flag_col] = -1

            self._update_shadow_pnl(obs, mc)

        step_sec = 3.0 if elapsed <= 60.0 else 10.0
        if elapsed <= 900.0 and len(obs.traj_points) < 120:
            since_last = elapsed - obs.last_traj_elapsed
            if since_last >= step_sec or ((new_mfe or new_mae) and since_last >= 2.0):
                obs.traj_points.append(
                    [
                        round(elapsed, 1),
                        round(mc, 1),
                        snap.card.holders,
                        round(float(snap.security.liquidity_usd), 1),
                        round(float(snap.security.vol_5m_usd), 1),
                    ]
                )
                obs.last_traj_elapsed = elapsed
                r["trajectory_json"] = json.dumps(obs.traj_points, separators=(",", ":"))

        obs.dirty = True

    def _build_observation(
        self,
        snap: TokenSnapshot,
        res: EvaluationResult,
        display_decision: str,
        audit_eligible: bool,
        audit_source: str,
        obs_reason: str,
        peak_before: float,
        ts: float,
    ) -> _ActiveObs:
        self._seq += 1
        c = snap.card
        sec = snap.security
        mc = float(c.market_cap_usd)
        vol_5m = float(sec.vol_5m_usd or (c.volume_usd if c.age_minutes <= 2.0 else 0.0))
        vol_ratio_src = vol_5m if c.age_minutes > 5.0 else max(float(c.volume_usd), vol_5m)
        liq = float(sec.liquidity_usd)

        lz = res.liquidity_zone
        has_lz = 1 if lz is not None else 0
        lz_low = float(lz.mc_low) if lz is not None else 0.0
        lz_high = float(lz.mc_high) if lz is not None else 0.0
        in_lz = 1 if (lz is not None and lz_low * 0.95 <= mc <= lz_high * 1.08) else 0
        dist_lz = (((mc - lz_high) / lz_high) * 100.0) if (lz is not None and lz_high > 0) else 0.0

        dd_pct = (((mc - peak_before) / peak_before) * 100.0) if peak_before > 0 else 0.0
        h_delta = (c.holders - snap.prev_holders) if snap.prev_holders is not None else 0
        liq_delta_pct = (
            ((liq - snap.prev_liquidity_usd) / snap.prev_liquidity_usd) * 100.0
            if (snap.prev_liquidity_usd is not None and snap.prev_liquidity_usd > 0)
            else 0.0
        )

        wa = res.wallet_audit or {}
        b_scores = [b.score_0_100 for b in res.blocks]
        while len(b_scores) < 4:
            b_scores.append(50.0)

        hour_madrid, session_bucket = madrid_hour_and_session(ts)
        recent = self._recent_by_addr.get(c.address or c.symbol, [])
        base_pt = None
        for pt in recent:
            if (ts - 40.0) <= pt[0] <= (ts - 15.0):
                base_pt = pt
                break
        if base_pt is None:
            for pt in recent:
                if pt[0] <= (ts - 5.0):
                    base_pt = pt
                    break
        h_vel = (c.holders - base_pt[2]) if base_pt is not None else 0
        v_vel = round(vol_5m - base_pt[4], 2) if base_pt is not None else 0.0
        l_vel_pct = (
            round(((liq - base_pt[3]) / base_pt[3]) * 100.0, 2)
            if (base_pt is not None and base_pt[3] > 0)
            else 0.0
        )
        mc_vel_pct = (
            round(((mc - base_pt[1]) / base_pt[1]) * 100.0, 2)
            if (base_pt is not None and base_pt[1] > 0)
            else 0.0
        )

        base_5s = None
        best_5s_err = 999.0
        for pt in recent:
            if (ts - 10.0) <= pt[0] <= (ts - 2.5):
                err = abs((ts - pt[0]) - 5.0)
                if err < best_5s_err:
                    best_5s_err = err
                    base_5s = pt
        if base_5s is None:
            for pt in recent:
                if pt[0] <= (ts - 1.5):
                    base_5s = pt
                    break
        if base_5s is not None:
            h_vel_5 = c.holders - base_5s[2]
            v_vel_5 = round(vol_5m - base_5s[4], 2)
            l_vel_5_pct = round(((liq - base_5s[3]) / base_5s[3]) * 100.0, 2) if base_5s[3] > 0 else 0.0
            mc_vel_5_pct = round(((mc - base_5s[1]) / base_5s[1]) * 100.0, 2) if base_5s[1] > 0 else 0.0
            vel_5s_locked = True
        else:
            h_vel_5 = 0
            v_vel_5 = 0.0
            l_vel_5_pct = 0.0
            mc_vel_5_pct = 0.0
            vel_5s_locked = False

        init_traj = [[0.0, round(mc, 1), c.holders, round(liq, 1), round(vol_5m, 1)]]

        row: dict[str, Any] = {
            "obs_id": f"{self.session_id}-{self._seq:06d}",
            "session_id": self.session_id,
            "address": c.address or c.symbol,
            "symbol": c.symbol,
            "t0": round(ts, 3),
            "obs_reason": obs_reason,
            "mc_0": round(mc, 2),
            "vol_5m_0": round(vol_5m, 2),
            "vol_total_0": round(c.volume_usd, 2),
            "vol_mc_ratio_0": round(vol_ratio_src / mc, 3) if mc > 0 else 0.0,
            "net_vol_0": round(sec.net_vol_usd, 2),
            "net_vol_ratio_0": round(sec.net_vol_usd / max(vol_5m, 1.0), 3) if vol_5m > 0 else 0.0,
            "buys_0": sec.buys_count,
            "sells_0": sec.sells_count,
            "liq_0": round(liq, 2),
            "liq_mc_ratio_0": round(liq / mc, 3) if mc > 0 else 0.0,
            "app_vol_count_0": c.app_vol_count,
            "age_min_0": round(c.age_minutes, 2),
            "age_verified_0": 1 if c.age_verified else 0,
            "regime_0": res.regime,
            "holders_0": c.holders,
            "pro_holders_0": c.pro_holders,
            "pro_ratio_0": round(c.pro_holders / max(c.holders, 1), 3) if c.holders > 0 else 0.0,
            "dev_migrated_0": c.dev_migrated,
            "dev_total_0": c.dev_total_tokens,
            "top10_pct_0": round(max(c.top10_pct, sec.top10_pct), 2),
            "dev_pct_0": round(sec.dev_holding_pct, 2),
            "snipers_count_0": max(c.snipers_count, sec.snipers_count),
            "snipers_pct_0": round(max(c.snipers_pct, sec.snipers_pct), 2),
            "insiders_pct_0": round(max(c.insiders_pct, sec.insiders_pct), 2),
            "bundles_pct_0": round(sec.bundles_pct, 2),
            "fresh_pct_0": round(sec.fresh_holding_pct, 2),
            "fresh_buys_0": sec.fresh_buys,
            "fresh_buys_ratio_0": round(sec.fresh_buys / max(c.holders, 1), 3) if c.holders > 0 else 0.0,
            "is_likely_scam_0": 1 if c.is_likely_scam else 0,
            "wallets_audited_0": int(wa.get("total_audited", 0)),
            "organic_ratio_0": float(wa.get("organic_ratio", 0.0)),
            "suspicious_ratio_0": float(wa.get("suspicious_ratio", 0.0)),
            "zero_buy_0": int(wa.get("zero_buy_wallets", 0)),
            "cluster_0": int(wa.get("cluster_wallets", 0)),
            "cloned_0": int(wa.get("cloned_buy_pairs", 0)),
            "fresh_wallets_0": int(wa.get("fresh_wallets", 0)),
            "fresh_wallet_ratio_0": round(int(wa.get("fresh_wallets", 0)) / max(int(wa.get("total_audited", 0)), 1), 3)
            if int(wa.get("total_audited", 0)) > 0
            else 0.0,
            "bundler_wallets_0": int(wa.get("bundler_wallets", 0)),
            "real_cex_wallets_0": int(wa.get("real_cex_wallets", 0)),
            "trapped_ratio_0": float(wa.get("trapped_ratio", 0.0)),
            "top_retention_0": float(wa.get("top_active_retention", 0.0)),
            "has_lz_0": has_lz,
            "lz_low_0": round(lz_low, 2),
            "lz_high_0": round(lz_high, 2),
            "in_lz_0": in_lz,
            "dist_to_lz_pct_0": round(dist_lz, 2),
            "peak_mc_before_0": round(peak_before, 2),
            "drawdown_from_peak_0": round(dd_pct, 2),
            "holders_delta_0": h_delta,
            "liq_delta_pct_0": round(liq_delta_pct, 2),
            "b1_0": round(b_scores[0], 1),
            "b2_0": round(b_scores[1], 1),
            "b3_0": round(b_scores[2], 1),
            "b4_0": round(b_scores[3], 1),
            "prob_0": round(res.probability * 100.0, 2),
            "decision_0": res.decision,
            "display_decision_0": display_decision,
            "mode_0": res.mode,
            "audit_eligible_0": 1 if audit_eligible else 0,
            "audit_source_0": audit_source,
            "vetoes_0": "; ".join(res.hard_vetoes),
            "fill_mc": round(mc, 2) if self.latency_sec <= 0.0 else 0.0,
            "fill_ts": round(ts, 3) if self.latency_sec <= 0.0 else 0.0,
            "last_ts": round(ts, 3),
            "last_mc": round(mc, 2),
            "ticks_after": 0,
            "tracked_sec": 0.0,
            "mc_30s": None,
            "mc_1m": None,
            "mc_2m": None,
            "mc_5m": None,
            "mc_10m": None,
            "mc_15m": None,
            "mc_30m": None,
            "mfe_mc": round(mc, 2) if self.latency_sec <= 0.0 else None,
            "mfe_pct": 0.0 if self.latency_sec <= 0.0 else None,
            "time_to_mfe_sec": 0.0 if self.latency_sec <= 0.0 else None,
            "mae_mc": round(mc, 2) if self.latency_sec <= 0.0 else None,
            "mae_pct": 0.0 if self.latency_sec <= 0.0 else None,
            "time_to_mae_sec": 0.0 if self.latency_sec <= 0.0 else None,
            "hit_p30_vs_m35": 0,
            "hit_p50_vs_m35": 0,
            "hit_p100_vs_m35": 0,
            "shadow_pnl_usd": 0.0,
            "shadow_closed": 0,
            "shadow_close_reason": "",
            "hour_madrid_0": hour_madrid,
            "session_bucket_0": session_bucket,
            "holders_vel_30s": h_vel,
            "vol_vel_30s": v_vel,
            "liq_vel_30s_pct": l_vel_pct,
            "mc_vel_30s_pct": mc_vel_pct,
            "holders_vel_5s": h_vel_5,
            "vol_vel_5s": v_vel_5,
            "liq_vel_5s_pct": l_vel_5_pct,
            "mc_vel_5s_pct": mc_vel_5_pct,
            "trajectory_json": json.dumps(init_traj, separators=(",", ":")),
        }
        obs = _ActiveObs(row=row, dirty=True, traj_points=init_traj, last_traj_elapsed=0.0, vel_5s_locked=vel_5s_locked)
        if self.latency_sec <= 0.0:
            self._init_shadow_fill(obs, mc, ts)
        return obs

    def record_tick(
        self,
        snap: TokenSnapshot,
        res: EvaluationResult,
        display_decision: str,
        audit_eligible: bool,
        audit_source: str,
        now_ts: Optional[float] = None,
    ) -> None:
        if not self.enabled:
            return
        addr = snap.card.address or snap.card.symbol
        mc = float(snap.card.market_cap_usd)
        if not addr or mc <= 0:
            return

        ts = float(now_ts if now_ts is not None else (snap.timestamp or time.time()))
        prev_peak = self._peak_mc_by_addr.get(addr, mc)
        new_peak = max(prev_peak, mc)
        self._peak_mc_by_addr[addr] = new_peak

        rec_list = self._recent_by_addr.setdefault(addr, [])
        rec_list.append(
            (ts, mc, snap.card.holders, float(snap.security.liquidity_usd), float(snap.security.vol_5m_usd))
        )
        cutoff = ts - 65.0
        while rec_list and rec_list[0][0] < cutoff:
            rec_list.pop(0)
        if len(rec_list) > 120:
            del rec_list[: len(rec_list) - 120]

        active_list = self._active.get(addr, [])
        still_active: list[_ActiveObs] = []
        for obs in active_list:
            self._update_observation(obs, snap, res, display_decision, audit_eligible, audit_source, mc, ts)
            if ts - float(obs.row["t0"]) <= self.max_track_sec:
                still_active.append(obs)
            else:
                # Ticks a 1800.0s exactos no existen: sin este guardado final,
                # mc_30m se quedaba siempre en NULL.
                if not any(o is obs for o in self._pending_final):
                    self._pending_final.append(obs)
        if still_active:
            self._active[addr] = still_active

        has_valid_activity = (
            snap.card.holders >= 10
            or snap.security.vol_5m_usd >= 500.0
            or snap.card.volume_usd >= 500.0
            or snap.security.liquidity_usd >= 1000.0
        )
        obs_cnt = self._obs_count_by_addr.get(addr, 0)
        if has_valid_activity and obs_cnt < 8:
            reason: Optional[str] = None
            if not active_list:
                reason = "FIRST_VALID"
            else:
                latest = active_list[-1]
                dt_last = ts - float(latest.row["t0"])
                last_dec = str(latest.row["display_decision_0"])
                is_upgrade = display_decision.startswith("ENTRAR") or display_decision == "PREFILTRO_ABRIR_FICHA"
                was_enter = last_dec.startswith("ENTRAR") or last_dec == "PREFILTRO_ABRIR_FICHA"
                last_pb_t0 = max(
                    (float(o.row["t0"]) for o in active_list if o.row["obs_reason"] == "PULLBACK_ZONE"),
                    default=0.0,
                )
                if is_upgrade and not was_enter and dt_last >= 30.0:
                    reason = "SIGNAL_UPGRADE"
                elif (
                    int(res.wallet_audit.get("total_audited", 0)) >= 5
                    and int(latest.row.get("wallets_audited_0") or 0) == 0
                    and dt_last > 25.0
                ):
                    reason = "WALLET_AUDITED"
                elif prev_peak >= mc * 1.18 and (ts - last_pb_t0) >= 45.0:
                    reason = "PULLBACK_ZONE"
                elif dt_last >= 180.0:
                    reason = "PERIODIC_3M"

            if reason is not None:
                obs = self._build_observation(
                    snap, res, display_decision, audit_eligible, audit_source, reason, new_peak, ts
                )
                self._active.setdefault(addr, []).append(obs)
                self._obs_count_by_addr[addr] = obs_cnt + 1

        if ts - self._last_flush_ts >= 5.0:
            self.flush_all(ts)

    def flush_all(self, now_ts: Optional[float] = None) -> int:
        if not self.enabled or self._conn is None:
            return 0
        ts = now_ts if now_ts is not None else time.time()
        dirty_rows: list[tuple[Any, ...]] = []
        for obs_list in self._active.values():
            for obs in obs_list:
                if obs.dirty:
                    dirty_rows.append(tuple(obs.row[c] for c in _COLUMNS))
                    obs.dirty = False
        for obs in self._pending_final:
            if obs.dirty:
                dirty_rows.append(tuple(obs.row[c] for c in _COLUMNS))
                obs.dirty = False
        self._pending_final.clear()

        if dirty_rows:
            placeholders = ",".join(["?"] * len(_COLUMNS))
            col_list = ",".join(_COLUMNS)
            sql = f"INSERT OR REPLACE INTO observations ({col_list}) VALUES ({placeholders})"
            self._conn.executemany(sql, dirty_rows)
            self._conn.commit()

        # Prune expired active observations and stale per-address caches to keep RAM bounded over 10h+ runs
        expire_sec = float(self.max_track_sec) + 30.0
        for addr in list(self._active.keys()):
            kept = [obs for obs in self._active[addr] if (ts - float(obs.row["t0"])) <= expire_sec]
            if kept:
                self._active[addr] = kept
            else:
                self._active.pop(addr, None)

        stale_cutoff = ts - 120.0
        for addr in list(self._recent_by_addr.keys()):
            hist = self._recent_by_addr[addr]
            if not hist or float(hist[-1][0]) < stale_cutoff:
                self._recent_by_addr.pop(addr, None)

        self._last_flush_ts = ts
        return len(dirty_rows)

    def close(self) -> None:
        self.flush_all()
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def get_stats(self) -> dict[str, Any]:
        if not self.enabled or self._conn is None:
            return {
                "enabled": False,
                "total_coins": 0,
                "total_observations": 0,
                "mature_1m": 0,
                "entered_obs": 0,
                "discarded_obs": 0,
                "false_negatives_50pct": 0,
                "audited_obs": 0,
                "db_path": str(self.db_path),
            }
        self.flush_all()
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT
                COUNT(DISTINCT address),
                COUNT(*),
                SUM(CASE WHEN tracked_sec >= 60.0 AND ticks_after >= 2 THEN 1 ELSE 0 END),
                SUM(CASE WHEN display_decision_0 LIKE 'ENTRAR%' THEN 1 ELSE 0 END),
                SUM(CASE WHEN display_decision_0 NOT LIKE 'ENTRAR%' THEN 1 ELSE 0 END),
                SUM(CASE WHEN display_decision_0 NOT LIKE 'ENTRAR%' AND tracked_sec >= 60.0 AND COALESCE(mfe_pct, 0) >= 50.0 THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(wallets_audited_0, 0) >= 5 THEN 1 ELSE 0 END)
            FROM observations
            """
        )
        row = cur.fetchone() or (0, 0, 0, 0, 0, 0, 0)
        return {
            "enabled": True,
            "total_coins": int(row[0] or 0),
            "total_observations": int(row[1] or 0),
            "mature_1m": int(row[2] or 0),
            "entered_obs": int(row[3] or 0),
            "discarded_obs": int(row[4] or 0),
            "false_negatives_50pct": int(row[5] or 0),
            "audited_obs": int(row[6] or 0),
            "db_path": str(self.db_path),
        }
