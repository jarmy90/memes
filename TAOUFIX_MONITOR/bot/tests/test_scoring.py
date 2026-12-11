import sys
import tempfile
import unittest
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.logger import log_evaluation, log_outcome
from bot.models import Candle, HolderRow, OutsideCard, SecurityPanel, TokenSnapshot
from bot.padre_cdp import build_demo_snapshots
from bot.scoring import ConditionalProbabilityEngine, detect_liquidity_zone


class TestConditionalProbabilityEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = ConditionalProbabilityEngine()

    def test_tttx_screenshot_real_data(self) -> None:
        """Verify exact wallet anomalies detected on TTTX from user's 3 screenshots."""
        demo = dict(build_demo_snapshots())
        tttx = demo["Captura TTTX real"]
        res = self.engine.evaluate(tttx)

        wa = res.wallet_audit
        self.assertEqual(wa["zero_buy_wallets"], 3)
        self.assertGreaterEqual(wa["cluster_wallets"], 2)
        self.assertGreaterEqual(wa["cloned_buy_pairs"], 1)
        self.assertGreaterEqual(wa["real_cex_wallets"], 2)

        b3_warnings = " ".join(res.blocks[2].warnings).lower()
        self.assertIn("manipulación oculta", b3_warnings)

    def test_mode_4a_early_entry(self) -> None:
        """Organic 25-wallet distribution with Vol > MC near Avg MC -> ENTRAR_TEMPRANO."""
        funders = ["Binance", "Coinbase", "Kraken", "Bitget", "OKX"]
        holders = [HolderRow(1, "PUMPFUN POOL", is_pool=True, remaining_usd=14500.0, remaining_pct=32.0)]
        for i in range(2, 27):
            amt = 55.0 + (i * 19.0) % 240.0
            avg_mc = 7800.0 + (i * 210.0)
            holders.append(
                HolderRow(
                    rank=i,
                    address=f"OrganicWallet{i:02d}",
                    sol_balance=8.0 + i * 0.7,
                    bought_usd=amt,
                    bought_avg_mc_usd=avg_mc,
                    unrealized_pnl_usd=amt * 0.35,
                    remaining_usd=amt * 1.35,
                    remaining_pct=1.1,
                    funded_by=funders[i % len(funders)],
                    funded_age_hours=72.0 + i * 12.0,
                )
            )

        snap = TokenSnapshot(
            timestamp=1000.0,
            card=OutsideCard(
                symbol="ORGPEPE",
                name="Organic Frog",
                address="Org111",
                age_minutes=4.0,
                volume_usd=26000.0,
                market_cap_usd=11800.0,
                holders=145,
                dev_sold=True,
                top10_pct=20.0,
            ),
            security=SecurityPanel(
                vol_5m_usd=22000.0,
                buys_usd=15000.0,
                sells_usd=7000.0,
                net_vol_usd=8000.0,
                liquidity_usd=14500.0,
                top10_pct=20.0,
                dev_holding_pct=0.0,
                snipers_pct=0.8,
                bundles_pct=3.5,
                burned_liq_pct=100.0,
                fresh_buys=8,
                fresh_holding_pct=3.0,
                pro_vol_1h_pct=32.0,
            ),
            holders=holders,
            prev_holders=110,
            prev_liquidity_usd=13000.0,
            prev_vol_5m_usd=14000.0,
        )

        res = self.engine.evaluate(snap)
        self.assertEqual(res.decision, "ENTRAR_TEMPRANO")
        self.assertGreaterEqual(res.probability, 0.70)

    def test_mode_4b_wait_then_enter_liquidity_zone(self) -> None:
        """Purple rectangle consolidation ~$10K-$12K -> rally $28K (WAIT) -> pullback $11.2K (ENTER)."""
        demo = dict(build_demo_snapshots())
        extended = demo["Modo 4B extendido (esperar rectángulo morado)"]
        pullback = demo["Modo 4B tocando rectángulo morado (entrar)"]

        res_ext = self.engine.evaluate(extended)
        self.assertIsNotNone(res_ext.liquidity_zone)
        assert res_ext.liquidity_zone is not None
        self.assertLessEqual(res_ext.liquidity_zone.mc_low, 11000.0)
        self.assertGreaterEqual(res_ext.liquidity_zone.mc_high, 11000.0)
        self.assertEqual(res_ext.decision, "ESPERAR_ZONA_LIQUIDEZ")

        res_pull = self.engine.evaluate(pullback)
        self.assertEqual(res_pull.decision, "ENTRAR_ZONA_LIQUIDEZ")
        self.assertGreaterEqual(res_pull.probability, 0.70)

    def test_hidden_fresh_scam_rejected(self) -> None:
        """Bundles 0% + Dev 0% + Vol > MC, but 70% fresh wallets with repeated sizes -> DESCARTAR."""
        holders = [HolderRow(1, "PUMPFUN POOL", is_pool=True, remaining_usd=8500.0, remaining_pct=30.0)]
        for i in range(2, 22):
            is_fresh = i <= 15  # 14/20 = 70% fresh
            holders.append(
                HolderRow(
                    rank=i,
                    address=f"Wallet{i:02d}",
                    is_fresh=is_fresh,
                    sol_balance=0.3 if is_fresh else 6.0,
                    bought_usd=300.0 if is_fresh else 45.0,
                    bought_avg_mc_usd=6500.0 if is_fresh else 7500.0,
                    unrealized_pnl_usd=25.0,
                    remaining_usd=325.0 if is_fresh else 50.0,
                    funded_by="SameHiddenFunder" if is_fresh else "Binance",
                    funded_age_hours=1.5 if is_fresh else 200.0,
                )
            )

        snap = TokenSnapshot(
            timestamp=1000.0,
            card=OutsideCard(
                symbol="FAKEGEM",
                name="Fake Gem",
                age_minutes=3.0,
                volume_usd=18000.0,
                market_cap_usd=9500.0,
                holders=90,
                dev_sold=True,
                top10_pct=28.0,
            ),
            security=SecurityPanel(
                vol_5m_usd=15000.0,
                net_vol_usd=2500.0,
                liquidity_usd=8500.0,
                top10_pct=28.0,
                dev_holding_pct=0.0,
                snipers_pct=0.0,
                bundles_pct=0.0,
                burned_liq_pct=100.0,
                fresh_buys=45,
                fresh_holding_pct=26.0,
            ),
            holders=holders,
        )

        res = self.engine.evaluate(snap)
        self.assertEqual(res.decision, "DESCARTAR")
        self.assertLess(res.probability, 0.45)

    def test_snipers_greater_than_bundlers_penalizes(self) -> None:
        """Coach rule: snipers > bundlers lowers Block 2 score relative to the reverse."""
        base_card = OutsideCard(symbol="TESTSNIP", volume_usd=15000, market_cap_usd=10000, holders=80, dev_sold=True)
        snap_snipers_high = TokenSnapshot(
            timestamp=1.0,
            card=base_card,
            security=SecurityPanel(
                vol_5m_usd=12000, liquidity_usd=9000, dev_holding_pct=0.0, snipers_pct=14.0, bundles_pct=2.0
            ),
        )
        snap_bundlers_high = TokenSnapshot(
            timestamp=1.0,
            card=base_card,
            security=SecurityPanel(
                vol_5m_usd=12000, liquidity_usd=9000, dev_holding_pct=0.0, snipers_pct=2.0, bundles_pct=14.0
            ),
        )

        res_snip = self.engine.evaluate(snap_snipers_high)
        res_bund = self.engine.evaluate(snap_bundlers_high)
        self.assertLess(res_snip.blocks[1].score_0_100, res_bund.blocks[1].score_0_100)
        self.assertIn("Más Snipers", " ".join(res_snip.blocks[1].warnings))

    def test_logger_writes_evaluation_and_outcome(self) -> None:
        demo = dict(build_demo_snapshots())
        snap = demo["Captura TTTX real"]
        res = self.engine.evaluate(snap)
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "evals.jsonl"
            log_evaluation(snap, res, log_path=log_file, tag="unit_test")
            log_outcome("TTTX", "5Ay...pump", 5, 7000.0, 12500.0, 14000.0, 6500.0, True, log_path=log_file)
            lines = log_file.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)

    def test_dead_old_coin_low_vol5m_penalized(self) -> None:
        """ASTRO-like old coin ($100K 24h vol, $5 Vol 5m) must NOT score high."""
        snap = TokenSnapshot(
            timestamp=1000.0,
            card=OutsideCard(
                symbol="ASTRO",
                age_minutes=120.0,
                volume_usd=100000.0,
                market_cap_usd=15900.0,
                holders=236,
                dev_sold=True,
                top10_pct=23.0,
            ),
            security=SecurityPanel(
                vol_5m_usd=5.0,
                liquidity_usd=5800.0,
                dev_holding_pct=0.0,
                top10_pct=23.0,
                bundles_pct=0.0,
            ),
        )
        res = self.engine.evaluate(snap)
        self.assertEqual(res.regime, "ESTABLECIDA")
        self.assertLess(res.blocks[0].score_0_100, 40.0)
        self.assertEqual(res.decision, "DESCARTAR")

    def test_empty_ghost_stub_scores_low(self) -> None:
        """Ghost WS stub ($1.2K MC, $0 Vol, $0 Liq, 0 Holders) must score < 30% and DESCARTAR."""
        snap = TokenSnapshot(
            timestamp=1000.0,
            card=OutsideCard(
                symbol="JyGkp5",
                age_minutes=0.2,
                volume_usd=0.0,
                market_cap_usd=1200.0,
                holders=0,
                dev_sold=True,
            ),
            security=SecurityPanel(vol_5m_usd=0.0, liquidity_usd=0.0),
        )
        res = self.engine.evaluate(snap)
        self.assertEqual(res.decision, "DESCARTAR")
        self.assertLess(res.probability, 0.30)

    def test_young_runner_not_blocked_by_small_bounce_above_zone(self) -> None:
        """Strong 2m coin at $10K MC above a $7K-$8K base (not deeply extended) gets ENTRAR_TEMPRANO."""
        candles = [
            Candle(timestamp=1.0, open_mc=6800, high_mc=8100, low_mc=6700, close_mc=7700, volume_usd=4000),
            Candle(timestamp=2.0, open_mc=7700, high_mc=8200, low_mc=6800, close_mc=7500, volume_usd=7000),
            Candle(timestamp=3.0, open_mc=7500, high_mc=9600, low_mc=6900, close_mc=9400, volume_usd=12000),
            Candle(timestamp=4.0, open_mc=9400, high_mc=11200, low_mc=9200, close_mc=10000, volume_usd=18000),
        ]
        snap = TokenSnapshot(
            timestamp=1000.0,
            card=OutsideCard(
                symbol="YRNR",
                address="YoungRunner111",
                age_minutes=2.0,
                age_verified=True,
                volume_usd=22000.0,
                market_cap_usd=10000.0,
                holders=85,
                dev_sold=True,
                top10_pct=21.0,
                snipers_pct=1.0,
                bundlers_or_fresh_pct=4.0,
                app_vol_count=3,
            ),
            security=SecurityPanel(
                vol_5m_usd=22000.0,
                net_vol_usd=3500.0,
                liquidity_usd=7200.0,
                top10_pct=21.0,
                dev_holding_pct=0.0,
                snipers_pct=1.0,
                bundles_pct=4.0,
                burned_liq_pct=100.0,
            ),
            candles=candles,
        )
        res = self.engine.evaluate(snap)
        self.assertIsNotNone(res.liquidity_zone)
        self.assertEqual(res.decision, "ENTRAR_TEMPRANO")


if __name__ == "__main__":
    unittest.main()
