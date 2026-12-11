import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.models import BlockScore, EvaluationResult, LiquidityZone, OutsideCard, SecurityPanel, TokenSnapshot
from bot.research import ResearchRecorder, madrid_hour_and_session
from bot.research_report import _simulate_trajectory_exit, generate_report


def _snap(symbol: str, addr: str, mc: float, ts: float, vol_5m: float = 18000.0, liq: float = 6500.0, holders: int = 85, age_minutes: float = 2.0) -> TokenSnapshot:
    return TokenSnapshot(
        timestamp=ts,
        card=OutsideCard(
            symbol=symbol,
            name=symbol,
            address=addr,
            age_minutes=age_minutes,
            age_verified=True,
            volume_usd=vol_5m,
            market_cap_usd=mc,
            holders=holders,
            pro_holders=int(holders * 0.35),
            dev_sold=True,
            top10_pct=22.0,
            snipers_count=4,
            snipers_pct=1.0,
            insiders_pct=2.0,
            bundlers_or_fresh_pct=4.0,
            app_vol_count=3,
        ),
        security=SecurityPanel(
            vol_5m_usd=vol_5m,
            net_vol_usd=2500.0,
            liquidity_usd=liq,
            top10_pct=22.0,
            dev_holding_pct=0.0,
            snipers_pct=1.0,
            snipers_count=4,
            insiders_pct=2.0,
            bundles_pct=4.0,
            burned_liq_pct=100.0,
        ),
    )


def _eval(symbol: str, addr: str, dec: str, prob: float, mc_lz: float = 9500.0) -> EvaluationResult:
    return EvaluationResult(
        symbol=symbol,
        address=addr,
        probability=prob,
        decision=dec,
        mode="MODO_4A_ENTRADA_TEMPRANA" if dec.startswith("ENTRAR") else "DESCARTAR",
        blocks=[
            BlockScore("B1", 1.1, 75.0),
            BlockScore("B2", 0.7, 67.0),
            BlockScore("B3", 0.0, 50.0),
            BlockScore("B4", 0.3, 57.0),
        ],
        liquidity_zone=LiquidityZone(
            mc_low=mc_lz * 0.9,
            mc_high=mc_lz * 1.05,
            strength=0.7,
            wick_touches=3,
            holder_cluster_pct=40.0,
        ),
        wallet_audit={"total_audited": 0},
        regime="NEW_RUNNER",
    )


class TestResearchRecorderAndReport(unittest.TestCase):
    def test_shadow_recorder_tracks_entered_discarded_and_pullback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "research.db"
            csv_path = Path(tmp) / "export.csv"
            rec = ResearchRecorder(db_path=db_path, enabled=True, latency_sec=1.5)
            try:
                t0 = 10000.0
                # 1. Entered winner with 1.5s latency
                s_win = _snap("WINR", "AddrWinr", 10000.0, t0)
                r_win = _eval("WINR", "AddrWinr", "ENTRAR_TEMPRANO", 0.78)
                rec.record_tick(s_win, r_win, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0)

                # Before 1.5s latency -> fill_mc not locked yet
                rec.record_tick(_snap("WINR", "AddrWinr", 10500.0, t0 + 0.8), r_win, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0 + 0.8)
                self.assertEqual(rec._active["AddrWinr"][0].row["fill_mc"], 0.0)

                # After 1.5s latency -> fill_mc locks at 11000.0
                rec.record_tick(_snap("WINR", "AddrWinr", 11000.0, t0 + 2.0), r_win, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0 + 2.0)
                self.assertEqual(rec._active["AddrWinr"][0].row["fill_mc"], 11000.0)

                # Horizons & +80% pump vs fill -> +80% (19800), then pullback to 16000 (triggers PULLBACK_ZONE)
                rec.record_tick(_snap("WINR", "AddrWinr", 15000.0, t0 + 32.0), r_win, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0 + 32.0)
                rec.record_tick(_snap("WINR", "AddrWinr", 19800.0, t0 + 65.0), r_win, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0 + 65.0)
                rec.record_tick(_snap("WINR", "AddrWinr", 15200.0, t0 + 125.0), r_win, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0 + 125.0)

                # 2. Discarded false-negative rocket (+80% MFE despite DESCARTAR at t0)
                s_fn = _snap("FNEG", "AddrFneg", 8000.0, t0)
                r_fn = _eval("FNEG", "AddrFneg", "DESCARTAR", 0.48)
                rec.record_tick(s_fn, r_fn, "DESCARTAR", False, "BLOQUEADO_NO_RUNNER", now_ts=t0)
                rec.record_tick(_snap("FNEG", "AddrFneg", 8000.0, t0 + 2.0), r_fn, "DESCARTAR", False, "BLOQUEADO_NO_RUNNER", now_ts=t0 + 2.0)
                rec.record_tick(_snap("FNEG", "AddrFneg", 14400.0, t0 + 40.0), r_fn, "DESCARTAR", False, "BLOQUEADO_NO_RUNNER", now_ts=t0 + 40.0)  # +80%
                rec.record_tick(_snap("FNEG", "AddrFneg", 14800.0, t0 + 70.0), r_fn, "DESCARTAR", False, "BLOQUEADO_NO_RUNNER", now_ts=t0 + 70.0)

                stats = rec.get_stats()
                self.assertTrue(stats["enabled"])
                self.assertEqual(stats["total_coins"], 2)
                self.assertEqual(stats["total_observations"], 3)  # WINR FIRST_VALID, WINR PULLBACK_ZONE, FNEG FIRST_VALID
                self.assertEqual(stats["false_negatives_50pct"], 1)
            finally:
                rec.close()

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            rows = {r["obs_id"]: dict(r) for r in conn.execute("SELECT * FROM observations").fetchall()}
            conn.close()
            self.assertEqual(len(rows), 3)

            fneg = next(r for r in rows.values() if r["symbol"] == "FNEG")
            self.assertEqual(fneg["hit_p50_vs_m35"], 1)
            self.assertGreaterEqual(fneg["mfe_pct"], 80.0)
            self.assertGreater(fneg["shadow_pnl_usd"], 50.0)

            winr_first = next(r for r in rows.values() if r["symbol"] == "WINR" and r["obs_reason"] == "FIRST_VALID")
            self.assertIsNotNone(winr_first["mc_30s"])
            self.assertIsNotNone(winr_first["mc_1m"])
            self.assertIsNotNone(winr_first["mc_2m"])
            self.assertGreater(winr_first["shadow_pnl_usd"], 40.0)

            report = generate_report(db_path=db_path, min_sec=60.0, min_n=1, export_csv=True, csv_path=csv_path)
            self.assertIn("1. RESUMEN DEL DATASET", report)
            self.assertIn("2. AUDITORÍA DEL MODELO ACTUAL", report)
            self.assertIn("TOP FALSOS NEGATIVOS", report)
            self.assertIn("4. PROBABILIDAD CONDICIONADA POR FILTRO INDIVIDUAL", report)
            self.assertIn("5. EVALUACIÓN DE HIPÓTESIS COMBINADAS", report)
            self.assertIn("FNEG", report)
            self.assertTrue(csv_path.exists())
            csv_lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(csv_lines), 4)  # header + 3 rows

    def test_backfills_split_ws_fields_within_5s(self) -> None:
        """Missing holders_0 / liq_0 from split WS frames are backfilled <=5s, not overwritten after >5s."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "backfill.db"
            rec = ResearchRecorder(db_path=db_path, enabled=True, latency_sec=1.5)
            try:
                t0 = 20000.0
                # First frame has Vol5m=8000, MC=10000, but holders=0 and liq=0
                s0 = _snap("SPLT", "AddrSplt", 10000.0, t0, vol_5m=8000.0, liq=0.0, holders=0)
                r0 = _eval("SPLT", "AddrSplt", "DESCARTAR", 0.45)
                rec.record_tick(s0, r0, "DESCARTAR", False, "BLOQUEADO", now_ts=t0)
                self.assertEqual(rec._active["AddrSplt"][0].row["holders_0"], 0)
                self.assertEqual(rec._active["AddrSplt"][0].row["liq_0"], 0.0)

                # 1.5s later holders=120, liq=5500 arrive -> backfilled
                s1 = _snap("SPLT", "AddrSplt", 10200.0, t0 + 1.5, vol_5m=8500.0, liq=5500.0, holders=120)
                rec.record_tick(s1, r0, "DESCARTAR", False, "BLOQUEADO", now_ts=t0 + 1.5)
                row = rec._active["AddrSplt"][0].row
                self.assertEqual(row["holders_0"], 120)
                self.assertAlmostEqual(row["liq_0"], 5500.0, places=1)
                self.assertAlmostEqual(row["vol_5m_0"], 8000.0, places=1)  # already non-zero, untouched

                # 10s later holders/liq change further -> must NOT overwrite initial snapshot values
                s2 = _snap("SPLT", "AddrSplt", 12000.0, t0 + 10.0, vol_5m=12000.0, liq=7000.0, holders=200)
                rec.record_tick(s2, r0, "DESCARTAR", False, "BLOQUEADO", now_ts=t0 + 10.0)
                self.assertEqual(row["holders_0"], 120)
                self.assertAlmostEqual(row["liq_0"], 5500.0, places=1)
            finally:
                rec.close()

    def test_wallet_audit_backfill_and_migration(self) -> None:
        """Migrating an old-schema DB preserves rows and 50W audit arriving <=25s backfills Block 3."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "migrate.db"
            # Create legacy DB missing the 6 new columns with 1 pre-existing row
            legacy_conn = sqlite3.connect(str(db_path))
            legacy_conn.execute(
                """
                CREATE TABLE observations (
                    obs_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    address TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    t0 REAL NOT NULL,
                    obs_reason TEXT NOT NULL,
                    mc_0 REAL, vol_5m_0 REAL, vol_total_0 REAL, vol_mc_ratio_0 REAL,
                    net_vol_0 REAL, net_vol_ratio_0 REAL, buys_0 INTEGER, sells_0 INTEGER,
                    liq_0 REAL, liq_mc_ratio_0 REAL, app_vol_count_0 INTEGER, age_min_0 REAL,
                    age_verified_0 INTEGER, regime_0 TEXT, holders_0 INTEGER, pro_holders_0 INTEGER,
                    pro_ratio_0 REAL, dev_migrated_0 INTEGER, dev_total_0 INTEGER, top10_pct_0 REAL,
                    dev_pct_0 REAL, snipers_count_0 INTEGER, snipers_pct_0 REAL, insiders_pct_0 REAL,
                    bundles_pct_0 REAL, fresh_pct_0 REAL, fresh_buys_0 INTEGER, fresh_buys_ratio_0 REAL,
                    is_likely_scam_0 INTEGER, wallets_audited_0 INTEGER, organic_ratio_0 REAL,
                    suspicious_ratio_0 REAL, zero_buy_0 INTEGER, cluster_0 INTEGER, cloned_0 INTEGER,
                    has_lz_0 INTEGER, lz_low_0 REAL, lz_high_0 REAL, in_lz_0 INTEGER,
                    dist_to_lz_pct_0 REAL, peak_mc_before_0 REAL, drawdown_from_peak_0 REAL,
                    holders_delta_0 INTEGER, liq_delta_pct_0 REAL, b1_0 REAL, b2_0 REAL,
                    b3_0 REAL, b4_0 REAL, prob_0 REAL, decision_0 TEXT, display_decision_0 TEXT,
                    mode_0 TEXT, audit_eligible_0 INTEGER, audit_source_0 TEXT, vetoes_0 TEXT,
                    fill_mc REAL, fill_ts REAL, last_ts REAL, last_mc REAL, ticks_after INTEGER,
                    tracked_sec REAL, mc_30s REAL, mc_1m REAL, mc_2m REAL, mc_5m REAL,
                    mc_10m REAL, mc_15m REAL, mc_30m REAL, mfe_mc REAL, mfe_pct REAL,
                    time_to_mfe_sec REAL, mae_mc REAL, mae_pct REAL, time_to_mae_sec REAL,
                    hit_p30_vs_m35 INTEGER, hit_p50_vs_m35 INTEGER, hit_p100_vs_m35 INTEGER,
                    shadow_pnl_usd REAL, shadow_closed INTEGER, shadow_close_reason TEXT
                )
                """
            )
            legacy_conn.execute(
                "INSERT INTO observations (obs_id, session_id, address, symbol, t0, obs_reason, tracked_sec, ticks_after) "
                "VALUES ('old-1', 's0', 'AddrOld', 'OLD', 100.0, 'FIRST_VALID', 90.0, 5)"
            )
            legacy_conn.commit()
            legacy_conn.close()

            rec = ResearchRecorder(db_path=db_path, enabled=True, latency_sec=1.5)
            try:
                t0 = 30000.0
                s0 = _snap("MIG", "AddrMig", 10000.0, t0)
                r0 = _eval("MIG", "AddrMig", "PREFILTRO_ABRIR_FICHA", 0.70)
                rec.record_tick(s0, r0, "PREFILTRO_ABRIR_FICHA", False, "BLOQUEADO_SIN_WALLETS", now_ts=t0)
                self.assertEqual(rec._active["AddrMig"][0].row["wallets_audited_0"], 0)

                # 10s later background 50-wallet audit completes
                r_aud = _eval("MIG", "AddrMig", "DESCARTAR", 0.32)
                r_aud.blocks[2] = BlockScore("B3", -1.6, 16.8)
                r_aud.wallet_audit = {
                    "total_audited": 45,
                    "organic_ratio": 0.11,
                    "suspicious_ratio": 0.62,
                    "zero_buy_wallets": 3,
                    "cluster_wallets": 5,
                    "cloned_buy_pairs": 1,
                    "fresh_wallets": 25,
                    "bundler_wallets": 4,
                    "real_cex_wallets": 1,
                    "trapped_ratio": 0.72,
                    "top_active_retention": 0.40,
                }
                rec.record_tick(_snap("MIG", "AddrMig", 9500.0, t0 + 10.0), r_aud, "DESCARTAR", True, "CON_WALLETS", now_ts=t0 + 10.0)
                rec.record_tick(_snap("MIG", "AddrMig", 9200.0, t0 + 70.0), r_aud, "DESCARTAR", True, "CON_WALLETS", now_ts=t0 + 70.0)

                row = rec._active["AddrMig"][0].row
                self.assertEqual(row["wallets_audited_0"], 45)
                self.assertEqual(row["fresh_wallets_0"], 25)
                self.assertAlmostEqual(row["fresh_wallet_ratio_0"], 0.556, places=3)
                self.assertAlmostEqual(row["trapped_ratio_0"], 0.72, places=2)
                self.assertAlmostEqual(row["b3_0"], 16.8, places=1)
                self.assertEqual(row["display_decision_0"], "DESCARTAR")
                stats = rec.get_stats()
                self.assertEqual(stats["total_coins"], 2)  # old-1 + AddrMig preserved
                self.assertEqual(stats["audited_obs"], 1)
            finally:
                rec.close()

            report = generate_report(db_path=db_path, min_sec=60.0, min_n=1)
            self.assertIn("4B. BLOQUE 3", report)
            self.assertIn("4C. MATRIZ TIMING", report)

    def test_velocity_30s_trajectory_and_offline_exit_backtest(self) -> None:
        """Verify 5s/30s burst velocity, Madrid session buckets, 3s/10s trajectory_json, and Section 6 exit backtest."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "traj.db"
            rec = ResearchRecorder(db_path=db_path, enabled=True, latency_sec=1.5)
            try:
                # 2026-12-07 20:00:00 UTC+1 = 19:00:00Z -> PRIME_USA_19H
                import datetime, json as _json
                t_start = datetime.datetime(2026, 12, 7, 20, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=1))).timestamp()
                r0 = _eval("VEL", "AddrVel", "DESCARTAR", 0.50)
                r1 = _eval("VEL", "AddrVel", "ENTRAR_TEMPRANO", 0.78)

                # Initial tick (weak filters): holders=30, vol=3000, liq=4000, mc=8000
                rec.record_tick(_snap("VEL", "AddrVel", 8000.0, t_start, vol_5m=3000.0, liq=4000.0, holders=30), r0, "DESCARTAR", False, "BLOQ", now_ts=t_start)
                # +5s burst on FIRST_VALID -> holders=34 (+4), vol=4600 (+1600), liq=4200 (+5%)
                rec.record_tick(_snap("VEL", "AddrVel", 8400.0, t_start + 5.0, vol_5m=4600.0, liq=4200.0, holders=34), r0, "DESCARTAR", False, "BLOQ", now_ts=t_start + 5.0)
                # +27s tick so 5s lookback exists before SIGNAL_UPGRADE at +32s
                rec.record_tick(_snap("VEL", "AddrVel", 9000.0, t_start + 27.0, vol_5m=7000.0, liq=4500.0, holders=38), r0, "DESCARTAR", False, "BLOQ", now_ts=t_start + 27.0)

                obs_first = rec._active["AddrVel"][0].row
                self.assertEqual(obs_first["holders_vel_5s"], 4)
                self.assertAlmostEqual(obs_first["vol_vel_5s"], 1600.0, places=1)
                self.assertAlmostEqual(obs_first["liq_vel_5s_pct"], 5.0, places=1)

                # +32s: rapid acceleration -> holders=42 (+4 in 5s, +12 in 30s), vol=9000 -> SIGNAL_UPGRADE
                t_up = t_start + 32.0
                rec.record_tick(_snap("VEL", "AddrVel", 9600.0, t_up, vol_5m=9000.0, liq=4800.0, holders=42), r1, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t_up)

                # Trajectory ticks over next 70s including 3s early points
                for dt_s, cur_mc, cur_h, cur_liq, cur_v in (
                    (2.0, 9600.0, 44, 4900.0, 9500.0),
                    (3.5, 10800.0, 48, 5100.0, 11000.0),
                    (7.0, 12000.0, 54, 5400.0, 12500.0),
                    (15.0, 13200.0, 60, 5600.0, 14000.0),
                    (35.0, 17500.0, 82, 6500.0, 21000.0),
                    (65.0, 14000.0, 78, 6000.0, 22000.0),
                ):
                    rec.record_tick(_snap("VEL", "AddrVel", cur_mc, t_up + dt_s, vol_5m=cur_v, liq=cur_liq, holders=cur_h), r1, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t_up + dt_s)

                obs_up = [o for o in rec._active["AddrVel"] if o.row["obs_reason"] == "SIGNAL_UPGRADE"][0].row
                self.assertEqual(obs_up["hour_madrid_0"], 20)
                self.assertEqual(obs_up["session_bucket_0"], "PRIME_USA_20_05")
                self.assertEqual(obs_up["holders_vel_5s"], 4)
                self.assertAlmostEqual(obs_up["vol_vel_5s"], 2000.0, places=1)
                self.assertEqual(obs_up["holders_vel_30s"], 12)
                self.assertAlmostEqual(obs_up["vol_vel_30s"], 6000.0, places=1)
                self.assertAlmostEqual(obs_up["liq_vel_30s_pct"], 20.0, places=1)

                pts = _json.loads(obs_up["trajectory_json"])
                self.assertGreaterEqual(len(pts), 5)
                self.assertEqual(pts[0][0], 0.0)
                self.assertGreater(pts[-1][0], 60.0)
            finally:
                rec.close()

            rep_prime = generate_report(db_path=db_path, min_sec=60.0, min_n=1, session_filter="PRIME_USA_20_05")
            self.assertIn("4D. VELOCIDAD EN RÁFAGA 5s Y 30s", rep_prime)
            self.assertIn("Holders >= +4 / 5s", rep_prime)
            self.assertIn("4E. RENDIMIENTO POR FRANJA HORARIA", rep_prime)
            self.assertIn("6. BACKTEST OFFLINE DE SALIDAS", rep_prime)
            self.assertIn("Coach 25% Parciales", rep_prime)

            rep_eu = generate_report(db_path=db_path, min_sec=60.0, min_n=1, session_filter="MANANA_EU")
            self.assertIn("Sin observaciones registradas para la franja", rep_eu)

    def test_flush_all_prunes_expired_memory_preserving_sqlite(self) -> None:
        """Expired observations & stale address histories are pruned from RAM during 10h runs."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "prune.db"
            rec = ResearchRecorder(db_path=db_path, enabled=True)
            rec.max_track_sec = 60.0
            try:
                t0 = 1700000000.0
                r0 = _eval("OLD", "AddrOld", "DESCARTAR", 0.35)
                rec.record_tick(_snap("OLD", "AddrOld", 8000.0, t0), r0, "DESCARTAR", False, "BLOQ", now_ts=t0)
                self.assertIn("AddrOld", rec._active)
                self.assertIn("AddrOld", rec._recent_by_addr)

                # Flush past max_track_sec + 30s and >120s address staleness
                t_later = t0 + 130.0
                written = rec.flush_all(now_ts=t_later)
                self.assertGreaterEqual(written, 1)
                self.assertNotIn("AddrOld", rec._active)
                self.assertNotIn("AddrOld", rec._recent_by_addr)
            finally:
                rec.close()

            conn = sqlite3.connect(str(db_path))
            try:
                count = conn.execute("SELECT COUNT(*) FROM observations WHERE address='AddrOld'").fetchone()[0]
                self.assertEqual(count, 1)
            finally:
                conn.close()

    def test_dip_recovery_art_of_holding_and_prime_20_05_window(self) -> None:
        """Verify 20:00-05:00 Madrid session boundaries & 'art of holding' -30%..-50% dip recovery."""
        import datetime

        tz_mad = datetime.timezone(datetime.timedelta(hours=1))
        self.assertEqual(madrid_hour_and_session(datetime.datetime(2026, 12, 7, 19, 30, tzinfo=tz_mad).timestamp()), (19, "TARDE_PRE_USA"))
        self.assertEqual(madrid_hour_and_session(datetime.datetime(2026, 12, 7, 20, 0, tzinfo=tz_mad).timestamp()), (20, "PRIME_USA_20_05"))
        self.assertEqual(madrid_hour_and_session(datetime.datetime(2026, 12, 8, 4, 30, tzinfo=tz_mad).timestamp()), (4, "PRIME_USA_20_05"))
        self.assertEqual(madrid_hour_and_session(datetime.datetime(2026, 12, 8, 5, 0, tzinfo=tz_mad).timestamp()), (5, "MANANA_EU"))

        # Coin 1: Healthy dip -40% while holders grow (40->52) and liq holds (5000->4700), then rallies +65%
        pts_healthy = [
            [0.0, 10000.0, 40, 5000.0, 15000.0],
            [5.0, 6000.0, 52, 4700.0, 18000.0],
            [20.0, 10500.0, 65, 5400.0, 22000.0],
            [40.0, 14000.0, 80, 6200.0, 26000.0],
            [70.0, 16500.0, 95, 7000.0, 31000.0],
        ]
        self.assertGreater(_simulate_trajectory_exit(pts_healthy, "hold_cond_h_liq") or 0.0, 0.0)
        self.assertLess(_simulate_trajectory_exit(pts_healthy, "scalp") or 0.0, 0.0)

        # Coin 2: Unhealthy dip -35% with holders/liq draining (40->24, 5000->2800), then dumps -75%
        pts_bad = [
            [0.0, 10000.0, 40, 5000.0, 15000.0],
            [5.0, 6500.0, 24, 2800.0, 12000.0],
            [20.0, 4500.0, 18, 1900.0, 12500.0],
            [70.0, 2500.0, 12, 1200.0, 12800.0],
        ]
        pnl_cond_bad = _simulate_trajectory_exit(pts_bad, "hold_cond_h_liq")
        pnl_blind_bad = _simulate_trajectory_exit(pts_bad, "hold_sana_50")
        assert pnl_cond_bad is not None and pnl_blind_bad is not None
        self.assertGreater(pnl_cond_bad, pnl_blind_bad)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "diprec.db"
            rec = ResearchRecorder(db_path=db_path, enabled=True, latency_sec=1.5)
            try:
                t_prime = datetime.datetime(2026, 12, 7, 21, 0, tzinfo=tz_mad).timestamp()

                r_good = _eval("SANA", "AddrSana", "ENTRAR_TEMPRANO", 0.79)
                r_good.wallet_audit = {
                    "total_audited": 45,
                    "organic_ratio": 0.80,
                    "fresh_wallets": 4,
                    "cluster_wallets": 0,
                    "zero_buy_wallets": 0,
                    "trapped_ratio": 0.15,
                    "top_active_retention": 0.95,
                }
                for dt_s, mc, h, liq in (
                    (0.0, 10000.0, 40, 5000.0),
                    (5.0, 6000.0, 52, 4700.0),
                    (20.0, 10500.0, 65, 5400.0),
                    (40.0, 14000.0, 80, 6200.0),
                    (70.0, 16500.0, 95, 7000.0),
                ):
                    rec.record_tick(_snap("SANA", "AddrSana", mc, t_prime + dt_s, liq=liq, holders=h), r_good, "ENTRAR_TEMPRANO", True, "CON_WALLETS", now_ts=t_prime + dt_s)

                r_bad = _eval("BAD", "AddrBad", "DESCARTAR", 0.30)
                r_bad.wallet_audit = {
                    "total_audited": 45,
                    "organic_ratio": 0.15,
                    "fresh_wallets": 32,
                    "cluster_wallets": 8,
                    "zero_buy_wallets": 4,
                    "trapped_ratio": 0.70,
                    "top_active_retention": 0.40,
                }
                for dt_s, mc, h, liq in (
                    (0.0, 10000.0, 40, 5000.0),
                    (5.0, 6500.0, 24, 2800.0),
                    (20.0, 4500.0, 18, 1900.0),
                    (70.0, 2500.0, 12, 1200.0),
                ):
                    rec.record_tick(_snap("BAD", "AddrBad", mc, t_prime + dt_s, liq=liq, holders=h), r_bad, "DESCARTAR", True, "CON_WALLETS", now_ts=t_prime + dt_s)
            finally:
                rec.close()

            rep = generate_report(db_path=db_path, min_sec=60.0, min_n=1, session_filter="PRIME_USA_20_05")
            self.assertIn("Prime CA/USA 20:00-05:00", rep)
            self.assertIn("6B. EL ARTE DE AGUANTAR", rep)
            self.assertIn("Aguantar -50% si H/Liq aguantan", rep)
            self.assertIn("6.1 BACKTEST SOLO EN MONEDAS SANAS", rep)
            self.assertIn("21:00-21:59 [PRIME]", rep)

    def test_coin_type_profiles_runner_vs_established_and_outlier_guard(self) -> None:
        """Verify Runner <=25m vs Community Hours vs Multi-Day report sections & MC glitch filter."""
        # Glitch jump >10x single step or >40x total must be ignored by Section 6 simulator
        glitch_pts = [
            [0.0, 25000.0, 50, 5000.0, 10000.0],
            [5.0, 25000000.0, 50, 5000.0, 10000.0],
        ]
        self.assertIsNone(_simulate_trajectory_exit(glitch_pts, "coach25"))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "profiles.db"
            rec = ResearchRecorder(db_path=db_path, enabled=True, latency_sec=1.5)
            try:
                t0 = 1796647000.0

                # 1. 2m Runner with +5 holders in 5s and $10K Vol 5m
                r_run = _eval("RUN2M", "AddrRun2m", "ENTRAR_TEMPRANO", 0.78)
                for dt_s, mc, h, liq, v5 in (
                    (0.0, 9000.0, 40, 4500.0, 10000.0),
                    (5.0, 10500.0, 45, 4800.0, 12000.0),
                    (35.0, 13500.0, 60, 5500.0, 16000.0),
                    (70.0, 12500.0, 62, 5400.0, 17000.0),
                ):
                    rec.record_tick(_snap("RUN2M", "AddrRun2m", mc, t0 + dt_s, vol_5m=v5, liq=liq, holders=h, age_minutes=2.0), r_run, "ENTRAR_TEMPRANO", True, "RUNNER_FUERA", now_ts=t0 + dt_s)

                # 2. 7h Community coin (LAURA-like: healthy 50W, >4000 holders, $1.2K Vol 5m, pullback -15%)
                r_laura = _eval("LAURA7H", "AddrLaura7h", "ENTRAR_ZONA_LIQUIDEZ", 0.72, mc_lz=42000.0)
                r_laura.wallet_audit = {
                    "total_audited": 48,
                    "organic_ratio": 0.75,
                    "fresh_wallets": 3,
                    "cluster_wallets": 1,
                    "zero_buy_wallets": 0,
                    "trapped_ratio": 0.15,
                    "top_active_retention": 0.95,
                }
                for dt_s, mc, h, liq, v5 in (
                    (0.0, 48000.0, 4700, 12800.0, 1200.0),
                    (5.0, 41000.0, 4705, 12700.0, 1300.0),
                    (35.0, 45500.0, 4712, 12900.0, 1450.0),
                    (70.0, 47600.0, 4720, 13000.0, 1600.0),
                ):
                    rec.record_tick(_snap("LAURA7H", "AddrLaura7h", mc, t0 + dt_s, vol_5m=v5, liq=liq, holders=h, age_minutes=420.0), r_laura, "ENTRAR_ZONA_LIQUIDEZ", True, "CON_WALLETS", now_ts=t0 + dt_s)

                # 3. 24d Farm/Scam coin (GHOST-like: $0 Vol 5m, cluster wallets)
                r_ghost = _eval("GHOST24D", "AddrGhost24d", "DESCARTAR", 0.18, mc_lz=22000.0)
                r_ghost.wallet_audit = {
                    "total_audited": 45,
                    "organic_ratio": 0.12,
                    "fresh_wallets": 2,
                    "cluster_wallets": 20,
                    "zero_buy_wallets": 12,
                    "trapped_ratio": 0.25,
                    "top_active_retention": 0.80,
                }
                for dt_s, mc, h, liq, v5 in (
                    (0.0, 23600.0, 74, 5180.0, 0.0),
                    (10.0, 23400.0, 74, 5180.0, 0.0),
                    (40.0, 22900.0, 73, 5100.0, 0.0),
                    (75.0, 22200.0, 72, 5050.0, 0.0),
                ):
                    rec.record_tick(_snap("GHOST24D", "AddrGhost24d", mc, t0 + dt_s, vol_5m=v5, liq=liq, holders=h, age_minutes=34560.0), r_ghost, "DESCARTAR", True, "CON_WALLETS", now_ts=t0 + dt_s)
            finally:
                rec.close()

            rep = generate_report(db_path=db_path, min_sec=60.0, min_n=1)
            self.assertIn("4F. PERFIL POR TIPO DE COIN", rep)
            self.assertIn("4F.1 RUNNERS (<= 25m)", rep)
            self.assertIn("4F.2 MEDIAS Y ESTABLECIDAS (> 25m)", rep)
            self.assertIn("Comunidad Horas (6h - 24h)", rep)
            self.assertIn("Establecida Días (> 24h)", rep)
            self.assertIn("6.2 BACKTEST RUNNERS (<= 25m", rep)
            self.assertIn("6.3 BACKTEST MEDIAS Y ESTABLECIDAS (> 25m", rep)


if __name__ == "__main__":
    unittest.main()
