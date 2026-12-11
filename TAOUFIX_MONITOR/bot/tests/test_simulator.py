import base64
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import msgpack
from fastapi.testclient import TestClient

WORKSPACE_DIR = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.dashboard import create_app
from bot.decisor_v2 import evaluate_v2_entry
from bot.models import BlockScore, EvaluationResult, OutsideCard, SecurityPanel, TokenSnapshot
from bot.padre_ws import LivePadreTracker, _is_holders_all_entries, decode_msgpack_frame, parse_padre_all_entries
from bot.scoring import DEFAULT_CONFIG_PATH, ConditionalProbabilityEngine
from bot.simulator import PaperTradingSimulator, SimulatorConfig


def _make_eval_pair(symbol: str, address: str, mc: float, holders: int = 100, liq: float = 12000.0) -> tuple[TokenSnapshot, EvaluationResult]:
    snap = TokenSnapshot(
        timestamp=1000.0,
        card=OutsideCard(symbol=symbol, address=address, market_cap_usd=mc, volume_usd=25000.0, holders=holders, dev_sold=True),
        security=SecurityPanel(vol_5m_usd=20000.0, liquidity_usd=liq, net_vol_usd=6000.0),
    )
    res = EvaluationResult(
        symbol=symbol,
        address=address,
        probability=0.78,
        decision="ENTRAR_TEMPRANO",
        mode="MODO_4A_ENTRADA_TEMPRANA",
        blocks=[
            BlockScore("B1", 1.0, 75.0),
            BlockScore("B2", 0.9, 72.0),
            BlockScore("B3", 1.5, 82.0),
            BlockScore("B4", 0.6, 65.0),
        ],
        liquidity_zone=None,
        wallet_audit={"total_audited": 10},
    )
    return snap, res


class TestSimulatorAndStream(unittest.TestCase):
    def test_partials_25_full_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(exit_strategy="partials_25", position_size_usd=150.0, execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "trades.jsonl",
            )
            snap, res = _make_eval_pair("WIN25", "AddrWin25", 10000.0)
            trade = sim.on_evaluation(snap, res, now_ts=1000.0)
            self.assertIsNotNone(trade)
            assert trade is not None

            # Coach 25% partials: TP1 (+35%), TP2 (+70%), TP3 (+120%), then -18% trailing drop from peak
            sim.on_price_tick("AddrWin25", 13800.0, 140, 16000.0, now_ts=1020.0)
            self.assertEqual(len(trade.exits), 1)
            self.assertEqual(trade.exits[0].reason, "TP1_25")
            self.assertAlmostEqual(trade.remaining_fraction, 0.75, places=3)

            sim.on_price_tick("AddrWin25", 17200.0, 190, 20000.0, now_ts=1040.0)
            self.assertEqual(trade.exits[1].reason, "TP2_25")
            self.assertAlmostEqual(trade.remaining_fraction, 0.50, places=3)

            sim.on_price_tick("AddrWin25", 22500.0, 240, 25000.0, now_ts=1060.0)
            self.assertEqual(trade.exits[2].reason, "TP3_25")
            self.assertAlmostEqual(trade.remaining_fraction, 0.25, places=3)

            sim.on_price_tick("AddrWin25", 18200.0, 210, 21000.0, now_ts=1080.0)
            self.assertEqual(trade.status, "CLOSED")
            self.assertEqual(trade.close_reason, "TRAILING_STOP")
            self.assertEqual(trade.verdict, "SUBIO_BIEN")
            self.assertGreaterEqual(trade.peak_roi_pct, 120.0)
            self.assertGreater(trade.total_pnl_usd, 60.0)

    def test_partials_50_and_full_100_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim50 = PaperTradingSimulator(
                SimulatorConfig(exit_strategy="partials_50", execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "t50.jsonl",
            )
            snap, res = _make_eval_pair("WIN50", "Addr50", 10000.0)
            t50 = sim50.on_evaluation(snap, res, now_ts=1000.0)
            assert t50 is not None
            sim50.on_price_tick("Addr50", 18500.0, now_ts=1010.0)
            self.assertEqual(t50.exits[0].reason, "TP1_50")
            self.assertAlmostEqual(t50.remaining_fraction, 0.50, places=3)
            sim50.on_price_tick("Addr50", 22000.0, now_ts=1020.0)
            sim50.on_price_tick("Addr50", 16000.0, now_ts=1030.0)  # -27% from 22K triggers 25% trail
            self.assertEqual(t50.status, "CLOSED")
            self.assertEqual(t50.close_reason, "TRAILING_STOP")

            sim100 = PaperTradingSimulator(
                SimulatorConfig(exit_strategy="full_100", execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "t100.jsonl",
            )
            snap2, res2 = _make_eval_pair("WIN100", "Addr100", 10000.0)
            t100 = sim100.on_evaluation(snap2, res2, now_ts=1000.0)
            assert t100 is not None
            sim100.on_price_tick("Addr100", 20500.0, now_ts=1015.0)
            self.assertEqual(t100.status, "CLOSED")
            self.assertEqual(t100.close_reason, "TP_100")
            self.assertGreater(t100.total_pnl_usd, 100.0)

    def test_fast_dump_hard_stop_and_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "dump.jsonl",
            )
            snap, res = _make_eval_pair("RUG", "AddrRug", 10000.0)
            trade = sim.on_evaluation(snap, res, now_ts=1000.0)
            assert trade is not None
            sim.on_price_tick("AddrRug", 5000.0, 80, 9000.0, now_ts=1020.0)
            self.assertEqual(trade.status, "CLOSED")
            self.assertEqual(trade.close_reason, "STOP_LOSS_HARD")
            self.assertEqual(trade.verdict, "HUNDIDA_RAPIDA")
            self.assertLess(trade.total_pnl_usd, 0.0)

    def test_structural_stop_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "struct.jsonl",
            )
            snap, res = _make_eval_pair("DEAD", "AddrDead", 10000.0, holders=100, liq=12000.0)
            trade = sim.on_evaluation(snap, res, now_ts=1000.0)
            assert trade is not None
            # -25% MC, -25% holders, -25% liquidity -> structural collapse
            sim.on_price_tick("AddrDead", 7500.0, holders=75, liquidity=9000.0, now_ts=1150.0)
            self.assertEqual(trade.status, "CLOSED")
            self.assertEqual(trade.close_reason, "STOP_LOSS_ESTRUCTURAL")

    def test_daily_stop_loss_blocks_auto_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(position_size_usd=200.0, daily_stop_loss_usd=150.0, execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "dsl.jsonl",
            )
            s1, r1 = _make_eval_pair("L1", "AddrL1", 10000.0)
            sim.on_evaluation(s1, r1, now_ts=1000.0)
            sim.on_price_tick("AddrL1", 5000.0, now_ts=1020.0)
            s2, r2 = _make_eval_pair("L2", "AddrL2", 10000.0)
            sim.on_evaluation(s2, r2, now_ts=1030.0)
            sim.on_price_tick("AddrL2", 5000.0, now_ts=1050.0)

            self.assertTrue(sim.daily_stop_hit)
            s3, r3 = _make_eval_pair("W3", "AddrW3", 10000.0)
            blocked = sim.on_evaluation(s3, r3, now_ts=1060.0)
            self.assertIsNone(blocked)

    def test_manual_buy_and_partial_sells(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(auto_trade=False, position_size_usd=100.0, execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "manual.jsonl",
            )
            snap, res = _make_eval_pair("MAN", "AddrMan", 10000.0)
            trade = sim.manual_buy(snap, res, now_ts=1000.0)
            assert trade is not None
            sim.on_price_tick("AddrMan", 12000.0, now_ts=1030.0)
            self.assertTrue(sim.manual_sell(trade.trade_id, 0.25, now_ts=1035.0))
            self.assertAlmostEqual(trade.remaining_fraction, 0.75, places=3)
            self.assertTrue(sim.manual_sell(trade.trade_id, 0.50, now_ts=1040.0))
            self.assertAlmostEqual(trade.remaining_fraction, 0.375, places=3)
            self.assertTrue(sim.manual_sell(trade.trade_id, 1.0, now_ts=1045.0))
            self.assertEqual(trade.status, "CLOSED")

    def test_msgpack_decoder_real_padre_frames(self) -> None:
        inspect_path = WORKSPACE_DIR / "data" / "padre_inspect.json"
        data = json.loads(inspect_path.read_text(encoding="utf-8"))
        decoded_count = 0
        tracker = LivePadreTracker()
        for f in data["ws_frame_samples"]:
            obj = decode_msgpack_frame(f["sample"])
            if obj is not None:
                decoded_count += 1
                tracker.ingest_ws_payload(f["sample"], now_ts=1000.0)
        self.assertGreater(decoded_count, 5)
        self.assertIn("FoYAVy8GdAqHVJo743qw4emD3PC774doschMmddnuk1n", tracker.tokens)

    def test_dashboard_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.json"
            shutil.copy2(DEFAULT_CONFIG_PATH, tmp_cfg)
            app = create_app(mode="demo", start_background=False, config_path=tmp_cfg)
            with TestClient(app) as client:
                r_root = client.get("/")
                self.assertEqual(r_root.status_code, 200)
                self.assertIn("Taoufik Bot", r_root.text)

                r_state = client.get("/api/state")
                self.assertEqual(r_state.status_code, 200)
                payload = r_state.json()
                self.assertIn("kpis", payload)
                self.assertIn("config", payload)
                self.assertIn("radar", payload)

                r_cfg = client.post(
                    "/api/config",
                    json={
                        "block_3_wallets": 1.65,
                        "exit_strategy": "partials_50",
                        "execution_preset": "P3",
                        "entry_audit_mode": "hibrido_runner",
                        "execution_latency_sec": 2.0,
                    },
                )
                self.assertEqual(r_cfg.status_code, 200)
                cfg_resp = r_cfg.json()["config"]
                self.assertAlmostEqual(cfg_resp["block_3_wallets"], 1.65, places=2)
                self.assertEqual(cfg_resp["exit_strategy"], "partials_50")
                self.assertEqual(cfg_resp["execution_preset"], "P3")
                self.assertEqual(cfg_resp["entry_audit_mode"], "hibrido_runner")
                self.assertAlmostEqual(cfg_resp["execution_latency_sec"], 2.0, places=2)

                r_reset = client.post("/api/reset")
                self.assertEqual(r_reset.status_code, 200)
                self.assertEqual(r_reset.json()["kpis"]["equity_usd"], 1000.0)

    def test_latency_queue_fills_at_later_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(execution_latency_sec=1.5),
                trades_log_path=Path(tmp) / "lat.jsonl",
            )
            snap, res = _make_eval_pair("LAT", "AddrLat", 10000.0)
            sim.on_evaluation(snap, res, now_ts=1000.0)
            self.assertEqual(len(sim.open_trades), 0)
            self.assertEqual(len(sim.pending_orders), 1)

            sim.on_price_tick("AddrLat", 11000.0, now_ts=1000.8)
            self.assertEqual(len(sim.open_trades), 0)

            sim.on_price_tick("AddrLat", 12000.0, now_ts=1001.6)
            self.assertEqual(len(sim.open_trades), 1)
            self.assertEqual(len(sim.pending_orders), 0)
            trade = next(iter(sim.open_trades.values()))
            self.assertEqual(trade.signal_mc, 10000.0)
            self.assertEqual(trade.entry_mc, 12000.0)
            self.assertAlmostEqual(trade.latency_slippage_pct, 20.0, places=1)

    def test_per_click_tx_fees_deducted_on_partials(self) -> None:
        def _run_with_fee(fee: float) -> tuple[float, float]:
            with tempfile.TemporaryDirectory() as tmp:
                sim = PaperTradingSimulator(
                    SimulatorConfig(
                        execution_latency_sec=0.0,
                        platform_fee_pct=0.0,
                        tx_fee_usd=fee,
                        entry_slippage_fee_pct=2.0,
                        exit_slippage_fee_pct=3.0,
                        exit_strategy="partials_25",
                    ),
                    trades_log_path=Path(tmp) / "fee.jsonl",
                )
                snap, res = _make_eval_pair("FEE", "AddrFee", 10000.0)
                t = sim.on_evaluation(snap, res, now_ts=1000.0)
                assert t is not None
                sim.on_price_tick("AddrFee", 13800.0, now_ts=1010.0)  # TP1_25 (+38%)
                sim.on_price_tick("AddrFee", 17200.0, now_ts=1020.0)  # TP2_25 (+72%)
                sim.on_price_tick("AddrFee", 22500.0, now_ts=1030.0)  # TP3_25 (+125%)
                sim.on_price_tick("AddrFee", 18200.0, now_ts=1040.0)  # trailing (-19%) closes -> 5 clicks total (1 buy + 3 TP + 1 trail)
                return t.fees_paid_usd, t.total_pnl_usd

        fees_p1, pnl_p1 = _run_with_fee(1.5)
        fees_p3, pnl_p3 = _run_with_fee(4.5)
        self.assertAlmostEqual(fees_p1, 7.5, places=2)   # 5 clicks * $1.5
        self.assertAlmostEqual(fees_p3, 22.5, places=2)  # 5 clicks * $4.5
        self.assertGreater(pnl_p1, pnl_p3)

    def test_entry_audit_modes_wallets_vs_hybrid_runner(self) -> None:
        snap, res = _make_eval_pair("RUN", "AddrRun", 10000.0, holders=60)
        res.wallet_audit = {"total_audited": 0}
        snap.card.age_minutes = 2.0
        snap.card.volume_usd = 25000.0  # 2.5x MC
        snap.card.top10_pct = 20.0

        with tempfile.TemporaryDirectory() as tmp:
            sim_safe = PaperTradingSimulator(
                SimulatorConfig(entry_audit_mode="solo_con_wallets", execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "s1.jsonl",
            )
            self.assertIsNone(sim_safe.on_evaluation(snap, res, now_ts=1000.0))

            # Old token (> 5m) blocked even in hibrido_runner
            snap_old, res_old = _make_eval_pair("OLD", "AddrOld", 10000.0, holders=60)
            res_old.wallet_audit = {"total_audited": 0}
            snap_old.card.age_minutes = 12.0
            sim_hyb = PaperTradingSimulator(
                SimulatorConfig(entry_audit_mode="hibrido_runner", execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "s2.jsonl",
            )
            self.assertIsNone(sim_hyb.on_evaluation(snap_old, res_old, now_ts=1000.0))

            # Explosive young runner (<= 5m, Vol/MC >= 2x, B1>=70, B2>=65) allowed in hibrido_runner
            trade = sim_hyb.on_evaluation(snap, res, now_ts=1000.0)
            self.assertIsNotNone(trade)
            assert trade is not None
            self.assertEqual(trade.audit_source, "RUNNER_FUERA")

    def test_padre_ws_exact_schema_mapping(self) -> None:
        """Verify 185-key Padre MessagePack schema (FATBOY card + WS walletAddress rows)."""
        token_payload = [
            5,
            101,
            {
                "type": "update",
                "update": {
                    "adds": [
                        {
                            "tokenAddress": "HpsFatboyPump1111111111111111111111111111pump",
                            "tokenInfo": {"symbol": "FATBOY", "name": "Fatboy The Callcat"},
                            "fdvInUsd": 5700.0,
                            "volumeInUsd": 26000.0,
                            "m5VolumeInUsd": 26000.0,
                            "liqInUsd": 8400.0,
                            "totalHolders": 123,
                            "totalProHolders": 90,
                            "top10HoldingPcnt": 15.0,
                            "devHoldingPcnt": 0.0,
                            "totalSnipers": 12,
                            "snipersHoldingPcnt": 1.0,
                            "insidersHoldingPcnt": 1.0,
                            "bundlesHoldingPcnt": 12.0,
                            "freshWalletsHoldingPcnt": 2.25,
                            "freshWalletBuys": 14,
                            "totalDevMigrationsCount": 244,
                            "totalDevCreatedCount": 17206,
                            "totalSupply": 1000000000.0,
                            "appVolumeInUsdSplit": {
                                "axiom": 9000.0,
                                "gmgn": 8000.0,
                                "terminal": 5000.0,
                                "fomo": 4000.0,
                            },
                        }
                    ],
                    "updates": [
                        {
                            "tokenAddress": "HpsFatboyPump1111111111111111111111111111pump",
                            "walletAddress": "WalletReal111",
                            "totalInvestedInUsdUi": 150.0,
                            "avgBuyPriceInUsdUi": 0.0000045,
                            "totalSoldInUsdUi": 0.0,
                            "currentValueInUsdUi": 210.0,
                            "unrealizedPnlInUsdUi": 60.0,
                            "isConfirmedBot": False,
                            "balance": 12.5,
                        }
                    ],
                },
            },
        ]
        b64 = base64.b64encode(msgpack.packb(token_payload, use_bin_type=True)).decode("ascii")
        tracker = LivePadreTracker()
        addrs = tracker.ingest_ws_payload(b64, now_ts=1000.0)
        self.assertIn("HpsFatboyPump1111111111111111111111111111pump", addrs)

        snap = tracker.build_snapshot("HpsFatboyPump1111111111111111111111111111pump", now_ts=1000.0)
        assert snap is not None
        self.assertEqual(snap.card.symbol, "FATBOY")
        self.assertEqual(snap.card.name, "Fatboy The Callcat")
        self.assertEqual(snap.card.holders, 123)
        self.assertEqual(snap.card.pro_holders, 90)
        self.assertEqual(snap.card.snipers_count, 12)
        self.assertAlmostEqual(snap.card.snipers_pct, 1.0, places=2)
        self.assertAlmostEqual(snap.card.insiders_pct, 1.0, places=2)
        self.assertAlmostEqual(snap.security.bundles_pct, 12.0, places=2)
        self.assertAlmostEqual(snap.security.fresh_holding_pct, 2.25, places=2)
        self.assertEqual(snap.card.dev_migrated, 244)
        self.assertEqual(snap.card.dev_total_tokens, 17206)
        self.assertEqual(snap.card.app_vol_count, 4)
        self.assertEqual(len(snap.holders), 1)
        self.assertAlmostEqual(snap.holders[0].bought_avg_mc_usd, 4500.0, places=1)

    def test_regime_adaptive_exits_runner_vs_established(self) -> None:
        """auto_por_edad applies distinct TP/SL levels for NEW_RUNNER, ACTIVA_MEDIA, ESTABLECIDA."""
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(exit_strategy="auto_por_edad", execution_latency_sec=0.0, max_open_positions=5),
                trades_log_path=Path(tmp) / "reg.jsonl",
            )
            # 1. NEW_RUNNER -> TP1 at +50%
            s_run, r_run = _make_eval_pair("NEW1", "AddrNew1", 10000.0)
            r_run.regime = "NEW_RUNNER"
            t_run = sim.on_evaluation(s_run, r_run, now_ts=1000.0)
            assert t_run is not None
            self.assertEqual(t_run.exit_profile, "RUNNER_RAPIDO")
            sim.on_price_tick("AddrNew1", 15200.0, now_ts=1010.0)
            self.assertEqual(len(t_run.exits), 1)
            self.assertEqual(t_run.exits[0].reason, "TP1_25")

            # 2. ACTIVA_MEDIA -> waits at +52%, triggers TP1 at +80%
            s_med, r_med = _make_eval_pair("MED1", "AddrMed1", 10000.0)
            r_med.regime = "ACTIVA_MEDIA"
            t_med = sim.on_evaluation(s_med, r_med, now_ts=1000.0)
            assert t_med is not None
            self.assertEqual(t_med.exit_profile, "MEDIA_COACH")
            sim.on_price_tick("AddrMed1", 15200.0, now_ts=1010.0)
            self.assertEqual(len(t_med.exits), 0)
            sim.on_price_tick("AddrMed1", 18200.0, now_ts=1020.0)
            self.assertEqual(len(t_med.exits), 1)

            # 3. ESTABLECIDA -> TP1 at +40% and tighter SL at -30%
            s_est, r_est = _make_eval_pair("EST1", "AddrEst1", 10000.0)
            r_est.regime = "ESTABLECIDA"
            t_est = sim.on_evaluation(s_est, r_est, now_ts=1000.0)
            assert t_est is not None
            self.assertEqual(t_est.exit_profile, "ESTABLECIDA")
            sim.on_price_tick("AddrEst1", 14200.0, now_ts=1010.0)
            self.assertEqual(t_est.exits[0].reason, "TP1_25")
            sim.on_price_tick("AddrEst1", 6900.0, now_ts=1020.0)  # -31% hits ESTABLECIDA -30% SL
            self.assertEqual(t_est.status, "CLOSED")
            self.assertEqual(t_est.close_reason, "STOP_LOSS_HARD")

    def test_iso_and_epoch_age_parsing_in_padre_ws(self) -> None:
        """Verify Unix s, Unix ms, ISO-8601 deployedAt/createdAt & m5VolumeInUsd=5 not masked."""
        now_ts = 1765047600.0  # 2025-12-06T19:00:00Z
        payload = [
            5,
            1,
            {
                "type": "update",
                "update": {
                    "adds": [
                        {
                            "tokenAddress": "IsoToken11111111111111111111111111111111pump",
                            "tokenInfo": {"symbol": "ISO", "name": "Iso Token"},
                            "fdvInUsd": 12000.0,
                            "volumeInUsd": 90000.0,
                            "m5VolumeInUsd": 5.0,
                            "liqInUsd": 6000.0,
                            "totalHolders": 120,
                            "deployedAt": "2025-12-06T17:00:00Z",
                        },
                        {
                            "tokenAddress": "MsToken111111111111111111111111111111111pump",
                            "tokenInfo": {"symbol": "MS", "name": "Ms Token"},
                            "fdvInUsd": 8000.0,
                            "volumeInUsd": 18000.0,
                            "m5VolumeInUsd": 18000.0,
                            "liqInUsd": 8000.0,
                            "totalHolders": 55,
                            "createdAt": (now_ts - 90.0) * 1000.0,  # 1.5 min ago in ms
                        },
                    ]
                },
            },
        ]
        b64 = base64.b64encode(msgpack.packb(payload, use_bin_type=True)).decode("ascii")
        tracker = LivePadreTracker()
        tracker.ingest_ws_payload(b64, now_ts=now_ts)

        snap_iso = tracker.build_snapshot("IsoToken11111111111111111111111111111111pump", now_ts=now_ts)
        snap_ms = tracker.build_snapshot("MsToken111111111111111111111111111111111pump", now_ts=now_ts)
        assert snap_iso is not None and snap_ms is not None
        self.assertAlmostEqual(snap_iso.card.age_minutes, 120.0, places=1)
        self.assertAlmostEqual(snap_iso.security.vol_5m_usd, 5.0, places=1)
        self.assertAlmostEqual(snap_ms.card.age_minutes, 1.5, places=1)
        self.assertTrue(snap_iso.card.age_verified)
        self.assertTrue(snap_ms.card.age_verified)

    def test_real_padre_fee_formula_matches_user_sessions(self) -> None:
        """1% platform fee + $1.05 fixed matches user Day 14/19 receipts (~$3.47 buy, ~$1.54 sell)."""
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(
                    position_size_usd=241.72,
                    platform_fee_pct=1.0,
                    tx_fee_usd=1.05,
                    entry_slippage_fee_pct=0.0,
                    exit_slippage_fee_pct=0.0,
                    execution_latency_sec=0.0,
                ),
                trades_log_path=Path(tmp) / "realfee.jsonl",
            )
            snap, res = _make_eval_pair("CASHR", "AddrCashr", 10000.0)
            trade = sim.on_evaluation(snap, res, now_ts=1000.0)
            assert trade is not None
            # Buy $241.72 -> 1% ($2.42) + $1.05 = $3.47 (real receipt: $3.37)
            self.assertAlmostEqual(trade.fees_paid_usd, 3.47, places=2)

            # Sell 20.5% at ~1x -> ~$48.85 gross -> 1% ($0.49) + $1.05 = $1.54 (real receipt: $1.56)
            sim._execute_sell_immediate(trade, 0.205, "PARTIAL_TEST", now_ts=1010.0)
            self.assertAlmostEqual(trade.exits[0].tx_fee_usd, 1.54, places=2)

    def test_unverified_age_blocked_in_hybrid_runner(self) -> None:
        """Tokens without verified deployedAt/createdAt/DOM age cannot auto-enter as RUNNER_FUERA."""
        snap, res = _make_eval_pair("NOAGE", "AddrNoAge", 10000.0, holders=80, liq=10000.0)
        res.wallet_audit = {"total_audited": 0}
        snap.card.age_minutes = 0.5
        snap.card.age_verified = False
        snap.card.top10_pct = 20.0

        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(entry_audit_mode="hibrido_runner", execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "noage.jsonl",
            )
            self.assertIsNone(sim.on_evaluation(snap, res, now_ts=1000.0))

            snap.card.age_verified = True
            trade = sim.on_evaluation(snap, res, now_ts=1005.0)
            self.assertIsNotNone(trade)
            assert trade is not None
            self.assertEqual(trade.audit_source, "RUNNER_FUERA")

    def test_dict_valued_ws_security_keys_unwrapped(self) -> None:
        """Padre WS sends bundlesHoldingPcnt, freshWalletBuys and appVolUsd as dicts."""
        payload = [
            5,
            102,
            {
                "type": "update",
                "update": {
                    "adds": [
                        {
                            "tokenAddress": "BundDict11111111111111111111111111111111pump",
                            "tokenInfo": {"symbol": "BDICT", "name": "Bundle Dict"},
                            "fdvInUsd": 9200.0,
                            "m5VolumeInUsd": 14000.0,
                            "liqInUsd": 7100.0,
                            "totalHolders": 88,
                            "totalProHolders": 52,
                            "top10HoldingPcnt": 27.23,
                            "insidersHoldingPcnt": 0.55,
                            "snipersHoldingPcnt": 0.12,
                            "bundlesHoldingPcnt": {"current": 9.77, "ath": 34.12},
                            "freshWalletBuys": {"count": 128, "sol": 57.38},
                            "appVolUsd": {"axiom": 5768.3, "terminal": 6090.0, "gmgn": 1427.1},
                        }
                    ]
                },
            },
        ]
        b64 = base64.b64encode(msgpack.packb(payload, use_bin_type=True)).decode("ascii")
        tracker = LivePadreTracker()
        tracker.ingest_ws_payload(b64, now_ts=2000.0)
        snap = tracker.build_snapshot("BundDict11111111111111111111111111111111pump", now_ts=2000.0)
        assert snap is not None
        self.assertAlmostEqual(snap.security.bundles_pct, 9.77, places=2)
        self.assertEqual(snap.security.fresh_buys, 128)
        self.assertEqual(snap.card.app_vol_count, 3)

    def test_dom_trenches_pills_and_quote_pill_ignore(self) -> None:
        """merge_dom_context parses 4/5 Trenches pills, ignores tpo=quotePill, preserves WS precision."""
        dilbert_addr = "5XVzrhq3PFuLCMiGkane93yTjTmX9RW2wNwbkuj7pump"
        quote_addr = "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh"
        maxmas_addr = "9DsCq2ehyr9iZb2DYKwSuPV7wQzZYvNnTD8dm9JWpump"
        cap_addr = "JAH1111111111111111111111111111111111111pump"

        tracker = LivePadreTracker()
        # Seed delta-only WS state lacking symbol/pills/age for DILBERT & MAXMAS,
        # plus CAP with existing high-precision WS top10/insiders.
        tracker.tokens[dilbert_addr] = {"tokenAddress": dilbert_addr, "fdvInUsd": 6400.0, "_first_seen": 1000.0}
        tracker.tokens[maxmas_addr] = {"tokenAddress": maxmas_addr, "fdvInUsd": 6300.0, "_first_seen": 1000.0}
        tracker.tokens[cap_addr] = {
            "tokenAddress": cap_addr,
            "fdvInUsd": 6800.0,
            "top10HoldingPcnt": 16.43,
            "insidersHoldingPcnt": 0.41,
            "_first_seen": 1000.0,
        }

        dom_ctx = {
            "url": "https://trade.padre.gg/trenches",
            "title": "Padre",
            "cards": [
                {
                    # Only quotePill href should NEVER win over real address or shortAddr
                    "address": dilbert_addr,
                    "href": f"https://trade.padre.gg/trade/solana/{quote_addr}?tpo=quotePill",
                    "shortAddr": "5XV...pump",
                    "lines": ["0 SOL", "5XV…pump", "DILBERT", "Dilbert", "MC", "$6.4K", "V", "$7.2K", "F", "2.29", "45s"],
                    "pills": ["25%", "DS 1yr", "12 • 6%", "6%", "14%"],
                },
                {
                    "address": "",
                    "href": f"https://trade.padre.gg/trade/solana/{quote_addr}?tpo=quotePill",
                    "shortAddr": "9Ds...pump",
                    "lines": ["0 SOL", "24", "9Ds…pump", "MAXMAS", "Maxmas", "MC", "$6.3K", "V", "$11K", "F", "2.85", "1m"],
                    "pills": ["25%", "1.5% 5d", "11 • 8%", "6%", "25%"],
                },
                {
                    "address": cap_addr,
                    "href": "",
                    "shortAddr": "JAH...pump",
                    "lines": ["0 SOL", "18", "JAH…pump", "CAP", "Callout And Ape", "MC", "$6.8K", "V", "$12K", "F", "4.32", "31s"],
                    "pills": ["16%", "DS 15d", "10 • 2%", "0%"],  # 4 pills: 0% bundlers omitted
                },
            ],
            "tables": [],
        }

        tracker.merge_dom_context(dom_ctx)
        self.assertNotIn(quote_addr, tracker.tokens)
        self.assertIn(dilbert_addr, tracker.last_dom_updated_addrs)
        self.assertIn(maxmas_addr, tracker.last_dom_updated_addrs)

        s_dil = tracker.build_snapshot(dilbert_addr)
        s_max = tracker.build_snapshot(maxmas_addr)
        s_cap = tracker.build_snapshot(cap_addr)
        assert s_dil is not None and s_max is not None and s_cap is not None

        self.assertEqual(s_dil.card.symbol, "DILBERT")
        self.assertTrue(s_dil.card.age_verified)
        self.assertAlmostEqual(s_dil.card.age_minutes, 0.75, delta=0.1)
        self.assertAlmostEqual(s_dil.card.top10_pct, 25.0, places=1)
        self.assertAlmostEqual(s_dil.security.dev_holding_pct, 0.0, places=1)
        self.assertEqual(s_dil.card.snipers_count, 12)
        self.assertAlmostEqual(s_dil.card.snipers_pct, 6.0, places=1)
        self.assertAlmostEqual(s_dil.card.insiders_pct, 6.0, places=1)
        self.assertAlmostEqual(s_dil.security.bundles_pct, 14.0, places=1)

        self.assertEqual(s_max.card.symbol, "MAXMAS")
        self.assertAlmostEqual(s_max.security.dev_holding_pct, 1.5, places=1)
        self.assertAlmostEqual(s_max.security.bundles_pct, 25.0, places=1)

        # Preserve existing non-zero WS precision (16.43 and 0.41)
        self.assertAlmostEqual(s_cap.card.top10_pct, 16.43, places=2)
        self.assertAlmostEqual(s_cap.card.insiders_pct, 0.41, places=2)
        self.assertAlmostEqual(s_cap.security.bundles_pct, 0.0, places=1)

    def test_activity_stats_m5_overrides_micro_m5volume(self) -> None:
        """activityStats.m5 must supply real 5m volume/buys/netBuyUsd over micro m5VolumeInUsd."""
        payload = [
            5,
            105,
            {
                "type": "update",
                "update": {
                    "adds": [
                        {
                            "tokenAddress": "Act5m11111111111111111111111111111111111pump",
                            "tokenInfo": {"symbol": "ACT5", "name": "Activity Five"},
                            "fdvInUsd": 8500.0,
                            "volumeInUsd": 23144.29,
                            "m5VolumeInUsd": 6.07,
                            "liqInUsd": 4800.0,
                            "totalHolders": 95,
                            "activityStats": {
                                "m5": {
                                    "buys": 364,
                                    "sells": 323,
                                    "volUsd": 23144.29,
                                    "netBuyUsd": 1510.31,
                                    "appVolUsd": {"axiom": 10366.0, "terminal": 807.0, "gmgn": 800.0},
                                }
                            },
                        }
                    ]
                },
            },
        ]
        b64 = base64.b64encode(msgpack.packb(payload, use_bin_type=True)).decode("ascii")
        tracker = LivePadreTracker()
        tracker.ingest_ws_payload(b64, now_ts=2000.0)
        snap = tracker.build_snapshot("Act5m11111111111111111111111111111111111pump", now_ts=2000.0)
        assert snap is not None
        self.assertAlmostEqual(snap.security.vol_5m_usd, 23144.29, places=2)
        self.assertAlmostEqual(snap.security.net_vol_usd, 1510.31, places=2)
        self.assertEqual(snap.security.buys_count, 364)
        self.assertEqual(snap.card.app_vol_count, 3)

    def test_early_pumpfun_runner_bonding_curve_liq_enters(self) -> None:
        """Early 2m Pump.fun runner ($9.5K MC, $5K Liq, $20K Vol, 65 holders) opens in hibrido_runner."""
        snap = TokenSnapshot(
            timestamp=1000.0,
            card=OutsideCard(
                symbol="BNDFUN",
                name="Bonding Runner",
                address="BndFun111111111111111111111111111111111pump",
                age_minutes=2.0,
                age_verified=True,
                volume_usd=20000.0,
                market_cap_usd=9500.0,
                holders=65,
                dev_sold=True,
                top10_pct=24.0,
                snipers_count=4,
                snipers_pct=1.0,
                insiders_pct=2.0,
                bundlers_or_fresh_pct=4.0,
                app_vol_count=3,
            ),
            security=SecurityPanel(
                vol_5m_usd=20000.0,
                net_vol_usd=2200.0,
                liquidity_usd=5000.0,
                top10_pct=24.0,
                dev_holding_pct=0.0,
                snipers_pct=1.0,
                snipers_count=4,
                insiders_pct=2.0,
                bundles_pct=4.0,
                burned_liq_pct=100.0,
            ),
        )
        res = ConditionalProbabilityEngine().evaluate(snap)
        self.assertEqual(res.decision, "ENTRAR_TEMPRANO")
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(entry_audit_mode="hibrido_runner", execution_latency_sec=0.0),
                trades_log_path=Path(tmp) / "bnd.jsonl",
            )
            ok, source = sim.check_audit_eligibility(snap, res)
            self.assertTrue(ok)
            self.assertEqual(source, "RUNNER_FUERA")
            trade = sim.on_evaluation(snap, res, now_ts=1000.0)
            self.assertIsNotNone(trade)

    def test_runner_locks_multiple_partials_and_trailing_on_69pct_spike(self) -> None:
        """Replay +69.2% spike like microsoft: locks TP1 (+30%), TP2 (+60%) & -18% trailing stop."""
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(
                    position_size_usd=250.0,
                    platform_fee_pct=1.0,
                    tx_fee_usd=1.05,
                    entry_slippage_fee_pct=1.0,
                    exit_slippage_fee_pct=1.5,
                    execution_latency_sec=0.0,
                    exit_strategy="auto_por_edad",
                ),
                trades_log_path=Path(tmp) / "spike69.jsonl",
            )
            snap, res = _make_eval_pair("MSFT", "AddrMsft", 9000.0)
            res.regime = "NEW_RUNNER"
            trade = sim.on_evaluation(snap, res, now_ts=1000.0)
            assert trade is not None

            sim.on_price_tick("AddrMsft", 11800.0, now_ts=1005.0)  # +31.1% -> TP1_25
            sim.on_price_tick("AddrMsft", 14500.0, now_ts=1010.0)  # +61.1% -> TP2_25
            sim.on_price_tick("AddrMsft", 15230.0, now_ts=1015.0)  # +69.2% peak
            sim.on_price_tick("AddrMsft", 12400.0, now_ts=1025.0)  # -18.6% from peak -> TRAILING_STOP

            self.assertEqual(trade.status, "CLOSED")
            self.assertEqual([e.reason for e in trade.exits], ["TP1_25", "TP2_25", "TRAILING_STOP"])
            self.assertGreaterEqual(trade.total_pnl_usd, 75.0)

    def test_parse_padre_all_entries_detects_fresh_and_clusters(self) -> None:
        """Decode real 28-elem allEntries tuples and reject fresh/cluster scam coins in Block 3."""
        now_ts = 1796593240.0
        state = {"fdvInUsd": 18000.0, "totalSupply": 1_000_000_000.0}
        entries: list[list] = [
            # Pool tuple
            [now_ts, "Pool111", "400000000000000", False, True, None, None, None, None, None, None, 1, 38.0, None, None, False, None, "tx0", "Creator1", 4.0, now_ts - 300, None, None, None],
        ]
        # 15 non-pool fresh wallets funded <2h ago sharing 3 cluster funders + some Bought=$0 transfers
        for i in range(15):
            is_zero_buy = i < 4
            entries.append([
                now_ts,
                f"FreshHolder{i:02d}",
                "12000000000000",  # 12M tokens (~$216 at 18K MC)
                False,
                False,
                0.0 if is_zero_buy else 260.0,
                0.0,
                1,
                0,
                None,
                10,
                1,
                0.15,
                0.0 if is_zero_buy else 12000000000000,
                0,
                is_zero_buy,
                now_ts - 60,
                f"tx{i}",
                f"ClusterFunder{i % 3}",  # shared non-CEX cluster funders
                0.5,
                now_ts - 1800,  # 0.5h old fresh wallet
                None,
                None,
                None,
            ])

        rows = parse_padre_all_entries(entries, "MintScam", state, now_ts=now_ts)
        self.assertTrue(_is_holders_all_entries(entries))
        self.assertFalse(_is_holders_all_entries([["short", "tuple"]]))
        self.assertFalse(_is_holders_all_entries([]))
        self.assertEqual(len(rows), 16)
        self.assertTrue(rows[0].is_pool)

        snap = TokenSnapshot(
            timestamp=now_ts,
            card=OutsideCard(
                symbol="SACC",
                address="MintScam",
                age_minutes=5.0,
                age_verified=True,
                volume_usd=60000.0,
                market_cap_usd=18000.0,
                holders=150,
                dev_sold=True,
                top10_pct=20.0,
            ),
            security=SecurityPanel(vol_5m_usd=60000.0, liquidity_usd=7500.0, top10_pct=20.0, burned_liq_pct=100.0),
            holders=rows,
        )
        res = ConditionalProbabilityEngine().evaluate(snap)
        self.assertLess(res.blocks[2].score_0_100, 20.0)
        self.assertEqual(res.decision, "DESCARTAR")
        self.assertLess(res.probability, 0.45)

    def test_tight_structural_and_momentum_stop_loss(self) -> None:
        """Cut fast on -14% liquidity drain at -12% ROI, and on dead momentum -16% after 50s."""
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(execution_latency_sec=0.0, max_open_positions=4),
                trades_log_path=Path(tmp) / "tightsl.jsonl",
            )
            # 1. Tight structural stop: -14% liquidity drain while -12% underwater
            s1, r1 = _make_eval_pair("STRC", "AddrStrc", 10000.0, holders=100, liq=10000.0)
            t1 = sim.on_evaluation(s1, r1, now_ts=1000.0)
            assert t1 is not None
            sim.on_price_tick("AddrStrc", 8800.0, holders=95, liquidity=8500.0, now_ts=1015.0)  # -12% ROI, -15% liq
            self.assertEqual(t1.status, "CLOSED")
            self.assertEqual(t1.close_reason, "STOP_LOSS_ESTRUCTURAL")

            # 2. Fast-fail momentum stop: 50s elapsed, peak < +10%, price at -16%
            s2, r2 = _make_eval_pair("MOM", "AddrMom", 10000.0, holders=100, liq=10000.0)
            t2 = sim.on_evaluation(s2, r2, now_ts=2000.0)
            assert t2 is not None
            sim.on_price_tick("AddrMom", 10400.0, holders=102, liquidity=10100.0, now_ts=2020.0)  # +4% peak
            sim.on_price_tick("AddrMom", 8400.0, holders=100, liquidity=9800.0, now_ts=2050.0)   # 50s elapsed, -16% ROI
            self.assertEqual(t2.status, "CLOSED")
            self.assertEqual(t2.close_reason, "STOP_LOSS_MOMENTUM")

    def test_parse_all_entries_normalizes_raw_total_supply_1e15(self) -> None:
        """Normalize raw 1e15 (6 decimals) totalSupply so remaining_usd & avg_mc match real USD."""
        now_ts = 1796600000.0
        state = {
            "fdvInUsd": 18000.0,
            "totalSupply": 1_000_000_000_000_000,
            "decimals": 6,
        }
        entries = [
            [
                now_ts,
                "CleanHolder01",
                "12000000000000",  # 12M tokens = 1.2% -> $216 at $18K MC
                False,
                False,
                260.0,
                0.0,
                1,
                0,
                None,
                10,
                1,
                2.5,
                12000000000000,
                0,
                False,
                now_ts - 86400,
                "txclean",
                "BinanceFunder",
                12.0,
                now_ts - 86400 * 30,
                None,
                None,
                None,
            ]
        ]
        rows = parse_padre_all_entries(entries, "MintRaw1e15", state, now_ts=now_ts)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].remaining_usd, 216.0, places=2)
        self.assertAlmostEqual(rows[0].bought_avg_mc_usd, 21666.67, places=1)

        tracker = LivePadreTracker()
        tracker.tokens["MintRaw1e15"] = dict(state)
        tracker.ws_wallets_by_token["MintRaw1e15"] = {
            "CleanHolder01": {
                "address": "CleanHolder01",
                "totalInvestedInUsdUi": 260.0,
                "totalSoldInUsdUi": 0.0,
                "currentValueInUsdUi": 216.0,
                "unrealizedPnlInUsdUi": -44.0,
                "avgBuyPriceInUsdUi": 0.000018,
            }
        }
        ws_rows = tracker._ws_wallets_to_rows("MintRaw1e15", tracker.tokens["MintRaw1e15"])
        self.assertEqual(len(ws_rows), 1)
        self.assertAlmostEqual(ws_rows[0].bought_avg_mc_usd, 18000.0, places=1)

    def test_decisor_v2_three_proven_profiles_and_trapped_veto(self) -> None:
        """Verify V2_50W_LIMPIAS, V2_RUNNER_5S, V2_ESTABLECIDA_SOPORTE (Prime only) & VETO_TRAPPED_40."""
        import datetime

        tz_mad = datetime.timezone(datetime.timedelta(hours=1))
        t_prime = datetime.datetime(2026, 12, 7, 21, 0, tzinfo=tz_mad).timestamp()
        t_morning = datetime.datetime(2026, 12, 7, 10, 0, tzinfo=tz_mad).timestamp()

        # 1. Formula A: V2_50W_LIMPIAS
        s_a, r_a = _make_eval_pair("V2A", "AddrV2A", 12000.0, holders=95, liq=9000.0)
        s_a.card.snipers_pct = 1.0
        s_a.security.bundles_pct = 4.0
        r_a.wallet_audit = {"total_audited": 45, "cluster_wallets": 1, "fresh_wallets": 5, "trapped_ratio": 0.12}
        d_a = evaluate_v2_entry(s_a, r_a, now_ts=t_prime)
        self.assertTrue(d_a.should_enter)
        self.assertEqual(d_a.profile, "V2_50W_LIMPIAS")

        # Vol/MC = 10800 / 12000 = 0.90x < 1.2x must now be rejected cleanly
        s_a_low_vr, r_a_low_vr = _make_eval_pair("V2LOW", "AddrV2Low", 12000.0, holders=95, liq=9000.0)
        s_a_low_vr.security.vol_5m_usd = 10800.0
        s_a_low_vr.card.snipers_pct = 1.0
        s_a_low_vr.security.bundles_pct = 4.0
        r_a_low_vr.wallet_audit = {"total_audited": 45, "cluster_wallets": 1, "fresh_wallets": 5, "trapped_ratio": 0.12}
        d_low_vr = evaluate_v2_entry(s_a_low_vr, r_a_low_vr, now_ts=t_prime)
        self.assertFalse(d_low_vr.should_enter)
        self.assertIn("Vol/MC 0.90x<1.2x", d_low_vr.reason)

        # 2. Global Veto: VETO_TRAPPED_40
        r_trap = EvaluationResult(
            symbol=r_a.symbol, address=r_a.address, probability=0.78, decision="ENTRAR_TEMPRANO",
            mode=r_a.mode, blocks=r_a.blocks, liquidity_zone=None,
            wallet_audit={"total_audited": 45, "cluster_wallets": 1, "fresh_wallets": 5, "trapped_ratio": 0.45},
        )
        d_trap = evaluate_v2_entry(s_a, r_trap, now_ts=t_prime)
        self.assertFalse(d_trap.should_enter)
        self.assertEqual(d_trap.profile, "VETO_TRAPPED_40")

        # 3. Formula B: V2_RUNNER_5S (<$8K + clean 50W + liq >= $4.5K OK; $11K dead zone rejected; FIGHT-like blind/low-liq/fresh rejected)
        s_b = TokenSnapshot(
            timestamp=t_prime,
            card=OutsideCard(symbol="V2B", address="AddrV2B", age_minutes=2.0, volume_usd=12000.0, market_cap_usd=6500.0, holders=48, dev_sold=True, insiders_pct=3.0, snipers_pct=2.5),
            security=SecurityPanel(vol_5m_usd=10000.0, net_vol_usd=1800.0, liquidity_usd=5200.0, insiders_pct=3.0, snipers_pct=2.5, bundles_pct=0.0),
            holders_vel_5s=3,
        )
        r_b = EvaluationResult(
            symbol="V2B",
            address="AddrV2B",
            probability=0.52,
            decision="DESCARTAR",
            mode="DESCARTAR",
            blocks=r_a.blocks,
            liquidity_zone=None,
            wallet_audit={"total_audited": 30, "cluster_wallets": 1, "fresh_wallets": 3, "trapped_ratio": 0.10, "suspicious_ratio": 0.14},
        )
        d_b = evaluate_v2_entry(s_b, r_b, now_ts=t_prime)
        self.assertTrue(d_b.should_enter)
        self.assertEqual(d_b.profile, "V2_RUNNER_5S")

        s_b.card.market_cap_usd = 11000.0  # Dead zone $8K-$18K
        d_b_rej = evaluate_v2_entry(s_b, r_b, now_ts=t_prime)
        self.assertFalse(d_b_rej.should_enter)
        self.assertNotEqual(d_b_rej.reason, "Sin señal V2")
        self.assertIn("MC", d_b_rej.reason)

        # FIGHT-like token (low liq $2.5K, 36 snipers, 99 fresh buys, 0 audited) -> must be REJECTED
        s_fight = TokenSnapshot(
            timestamp=t_prime,
            card=OutsideCard(symbol="FIGHT", address="AddrFight", age_minutes=0.9, volume_usd=7080.0, market_cap_usd=5348.0, holders=74, snipers_count=36, dev_sold=True),
            security=SecurityPanel(vol_5m_usd=7080.0, net_vol_usd=1309.0, liquidity_usd=2563.0, fresh_buys=99),
            holders_vel_5s=4,
        )
        r_fight = EvaluationResult(symbol="FIGHT", address="AddrFight", probability=0.40, decision="DESCARTAR", mode="DESCARTAR", blocks=r_a.blocks, liquidity_zone=None, wallet_audit={"total_audited": 0})
        d_fight = evaluate_v2_entry(s_fight, r_fight, now_ts=t_prime)
        self.assertFalse(d_fight.should_enter)
        self.assertEqual(d_fight.profile, "VETO_LIQUIDEZ")

        # High suspicious_ratio (36% like Ride) -> must be REJECTED even if Cl<=2 & Fr<25%
        r_susp = EvaluationResult(
            symbol="RIDE",
            address="AddrRide",
            probability=0.28,
            decision="DESCARTAR",
            mode="DESCARTAR",
            blocks=r_a.blocks,
            liquidity_zone=None,
            wallet_audit={"total_audited": 47, "cluster_wallets": 2, "fresh_wallets": 7, "trapped_ratio": 0.05, "suspicious_ratio": 0.362},
        )
        d_susp = evaluate_v2_entry(s_a, r_susp, now_ts=t_prime)
        self.assertFalse(d_susp.should_enter)
        self.assertIn("Susp=36%", d_susp.reason)

        # 4. Formula C disabled: established coins without clean 50W audit must be REJECTED even in Prime
        s_c = TokenSnapshot(
            timestamp=t_prime,
            card=OutsideCard(symbol="LAU", address="AddrLau", age_minutes=420.0, volume_usd=95000.0, market_cap_usd=41000.0, holders=4200, dev_sold=True),
            security=SecurityPanel(vol_5m_usd=1500.0, net_vol_usd=120.0, liquidity_usd=12800.0),
            drawdown_from_peak_pct=-14.0,
        )
        r_c = EvaluationResult(symbol="LAU", address="AddrLau", probability=0.48, decision="DESCARTAR", mode="DESCARTAR", blocks=r_a.blocks, liquidity_zone=None, wallet_audit={"total_audited": 0})
        d_c_prime = evaluate_v2_entry(s_c, r_c, now_ts=t_prime)
        self.assertFalse(d_c_prime.should_enter)
        self.assertIn("50W", d_c_prime.reason)
        d_c_morn = evaluate_v2_entry(s_c, r_c, now_ts=t_morning)
        self.assertFalse(d_c_morn.should_enter)
        self.assertIn("50W", d_c_morn.reason)

    def test_v2_aguantar_25_holds_through_40pct_dip_and_takes_partials(self) -> None:
        """v2_aguantar_25 holds -40% dip on clean entries, takes +35/+70 partials + -20% trail, stops at -48%."""
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(
                    entry_audit_mode="decisor_v2",
                    exit_strategy="v2_aguantar_25",
                    execution_latency_sec=0.0,
                    position_size_usd=250.0,
                ),
                trades_log_path=Path(tmp) / "v2_exit.jsonl",
            )
            s1, r1 = _make_eval_pair("HOLD", "AddrHold", 6500.0, holders=95, liq=7500.0)
            s1.card.age_minutes = 2.0
            s1.holders_vel_5s = 4
            s1.security.net_vol_usd = 2000.0
            t1 = sim.on_evaluation(s1, r1, now_ts=1000.0)
            self.assertIsNotNone(t1)
            assert t1 is not None

            # Dip -40% with slight liq/holders drop -> must NOT stop out
            sim.on_price_tick("AddrHold", 3900.0, holders=80, liquidity=6000.0, now_ts=1015.0)
            self.assertEqual(t1.status, "OPEN")
            # Rally +35% -> TP1_25, +70% -> TP2_25, peak +90% -> -20% drop -> TRAILING_STOP
            sim.on_price_tick("AddrHold", 8900.0, holders=130, liquidity=9500.0, now_ts=1030.0)
            sim.on_price_tick("AddrHold", 11200.0, holders=160, liquidity=11000.0, now_ts=1045.0)
            sim.on_price_tick("AddrHold", 12350.0, holders=180, liquidity=12000.0, now_ts=1055.0)
            sim.on_price_tick("AddrHold", 9800.0, holders=170, liquidity=10500.0, now_ts=1065.0)
            self.assertEqual(t1.status, "CLOSED")
            self.assertEqual([e.reason for e in t1.exits], ["TP1_25", "TP2_25", "TRAILING_STOP"])
            self.assertGreater(t1.total_pnl_usd, 60.0)

            # Hard SL at -48%
            s2, r2 = _make_eval_pair("SL48", "AddrSl48", 6500.0, holders=95, liq=7500.0)
            s2.card.age_minutes = 2.0
            s2.holders_vel_5s = 4
            s2.security.net_vol_usd = 2000.0
            t2 = sim.on_evaluation(s2, r2, now_ts=2000.0)
            assert t2 is not None
            sim.on_price_tick("AddrSl48", 3300.0, holders=60, liquidity=4000.0, now_ts=2020.0)
            self.assertEqual(t2.status, "CLOSED")
            self.assertEqual(t2.close_reason, "STOP_LOSS_HARD")

    def test_stale_trade_and_pending_order_timeout_sweep(self) -> None:
        """Open trades and pending BUY orders without ticks expire cleanly via sweep_stale."""
        with tempfile.TemporaryDirectory() as tmp:
            sim = PaperTradingSimulator(
                SimulatorConfig(
                    execution_latency_sec=0.0,
                    stale_trade_timeout_sec=300.0,
                    stale_pending_order_sec=20.0,
                ),
                trades_log_path=Path(tmp) / "stale.jsonl",
            )
            s1, r1 = _make_eval_pair("BERD", "AddrBerd", 6000.0)
            t1 = sim.on_evaluation(s1, r1, now_ts=1000.0)
            assert t1 is not None
            self.assertEqual(len(sim.open_trades), 1)

            # Queue a delayed pending BUY directly
            sim.config.execution_latency_sec = 1.5
            s2, r2 = _make_eval_pair("PEND", "AddrPend", 7000.0)
            sim.on_evaluation(s2, r2, now_ts=1005.0)
            self.assertEqual(len(sim.pending_orders), 1)

            cleaned = sim.sweep_stale(now_ts=1305.0)
            self.assertEqual(cleaned, 2)
            self.assertEqual(len(sim.open_trades), 0)
            self.assertEqual(len(sim.pending_orders), 0)
            self.assertEqual(t1.status, "CLOSED")
            self.assertEqual(t1.close_reason, "STALE_TIMEOUT")

    def test_dashboard_defaults_to_v2_and_accepts_prime_toggle(self) -> None:
        """Dashboard boots with decisor_v2 + v2_mitad_45 + prime_hours_only=True and persists toggle."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.json"
            shutil.copy2(DEFAULT_CONFIG_PATH, tmp_cfg)
            app = create_app(mode="demo", start_background=False, config_path=tmp_cfg)
            with TestClient(app) as client:
                cfg0 = client.get("/api/state").json()["config"]
                self.assertEqual(cfg0["entry_audit_mode"], "decisor_v2")
                self.assertEqual(cfg0["exit_strategy"], "v2_mitad_45")
                self.assertTrue(cfg0["prime_hours_only"])

                cfg1 = client.post("/api/config", json={"prime_hours_only": False}).json()["config"]
                self.assertFalse(cfg1["prime_hours_only"])
                cfg2 = client.post("/api/config", json={"prime_hours_only": True}).json()["config"]
                self.assertTrue(cfg2["prime_hours_only"])


if __name__ == "__main__":
    unittest.main()
