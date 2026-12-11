import asyncio
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

WORKSPACE_DIR = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.dashboard import create_app
from bot.executor_solana import (
    SPL_TOKEN_PROGRAM_ID,
    SolanaExecutor,
    SolanaExecutorConfig,
    load_keypair_from_secret,
    load_solana_config_from_env,
)
from bot.models import OutsideCard, SecurityPanel, TokenSnapshot
from bot.scoring import DEFAULT_CONFIG_PATH


def _unsigned_dummy_tx(payer: Pubkey) -> bytes:
    prog = Pubkey.from_string(SPL_TOKEN_PROGRAM_ID)
    ix = Instruction(prog, bytes([9]), [AccountMeta(payer, is_signer=True, is_writable=True)])
    msg = MessageV0.try_compile(
        payer=payer,
        instructions=[ix],
        address_lookup_table_accounts=[],
        recent_blockhash=Hash.default(),
    )
    tx = VersionedTransaction.populate(msg, [Signature.default()])
    return bytes(tx)


def _snap(symbol: str, mint: str, mc: float, ts: float = 1796700000.0) -> TokenSnapshot:
    return TokenSnapshot(
        timestamp=ts,
        card=OutsideCard(symbol=symbol, address=mint, market_cap_usd=mc, volume_usd=15000.0, holders=90, dev_sold=True),
        security=SecurityPanel(vol_5m_usd=12000.0, liquidity_usd=8000.0, net_vol_usd=3000.0),
    )


class TestSolanaExecutor(unittest.IsolatedAsyncioTestCase):
    def test_keypair_loading_base58_and_json_array_and_never_exposed_in_status(self) -> None:
        kp = Keypair()
        b58_secret = str(kp)
        arr_secret = json.dumps(list(bytes(kp)))

        kp1 = load_keypair_from_secret(b58_secret)
        kp2 = load_keypair_from_secret(arr_secret)
        self.assertIsNotNone(kp1)
        self.assertIsNotNone(kp2)
        assert kp1 is not None and kp2 is not None
        self.assertEqual(str(kp1.pubkey()), str(kp.pubkey()))
        self.assertEqual(str(kp2.pubkey()), str(kp.pubkey()))

        with tempfile.TemporaryDirectory() as tmp:
            env_p = Path(tmp) / ".env"
            env_p.write_text(
                f"SOLANA_RPC_URL=https://mainnet.helius-rpc.com/?api-key=test123\n"
                f"SOLANA_PRIVATE_KEY={b58_secret}\n"
                f"SOLANA_TRADE_SOL=0.99\n"
                f"SOLANA_HARD_MAX_SOL_CAP=0.25\n",
                encoding="utf-8",
            )
            cfg, loaded_kp = load_solana_config_from_env(env_p)
            self.assertEqual(cfg.execution_mode, "SIMULADOR")
            self.assertEqual(cfg.trade_sol, 0.25)  # clamped by hard_max_sol_cap
            ex = SolanaExecutor(cfg, loaded_kp, positions_path=Path(tmp) / "p.json", events_path=Path(tmp) / "e.jsonl")
            status_json = json.dumps(ex.get_status_payload())
            self.assertNotIn(b58_secret, status_json)
            self.assertIn(str(kp.pubkey()), status_json)

    async def test_safety_rails_cap_reserve_killswitch_and_double_buy_lock(self) -> None:
        kp = Keypair()
        ata_pub = str(Keypair().pubkey())
        mint = str(Keypair().pubkey())

        state = {"sol_lamports": int(0.08 * 1e9), "send_calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "sendTransaction":
                state["send_calls"] += 1
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "sig1"})
            if m == "getSignatureStatuses":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": None, "confirmationStatus": "confirmed"}]}})
            if m == "getTokenAccountsByOwner":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": "1000000", "decimals": 6, "uiAmount": 1.0}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(
                    execution_mode="LIVE_SOLANA",
                    rpc_url="https://mainnet.helius-rpc.com/?api-key=test123",
                    trade_sol=0.50,
                    hard_max_sol_cap=0.10,
                    min_sol_reserve_sol=0.05,
                    priority_fee_sol=0.001,
                ),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            # 1. Insufficient balance because reserve (0.05) + clamped trade (0.10) > 0.08
            pos_fail = await ex.on_v2_signal(_snap("LOW", mint, 8000.0), "V2_50W_LIMPIAS")
            self.assertIsNone(pos_fail)
            self.assertEqual(state["send_calls"], 0)

            # 2. Sufficient balance + clamped trade (0.10) + duplicate lock blocks 2nd entry on same mint
            state["sol_lamports"] = int(0.50 * 1e9)
            pos1 = await ex.on_v2_signal(_snap("OK1", mint, 8000.0), "V2_50W_LIMPIAS")
            self.assertIsNotNone(pos1)
            self.assertEqual(state["send_calls"], 1)
            pos_dup = await ex.on_v2_signal(_snap("OK1", mint, 8100.0), "V2_50W_LIMPIAS")
            self.assertIsNone(pos_dup)
            self.assertEqual(state["send_calls"], 1)

            # 3. Kill-switch blocks any new mint
            ex.config.kill_switch = True
            mint2 = str(Keypair().pubkey())
            self.assertIsNone(await ex.on_v2_signal(_snap("KS", mint2, 8000.0), "V2_50W_LIMPIAS"))
            await client.aclose()

    async def test_dry_run_builds_signs_and_simulates_without_sending(self) -> None:
        kp = Keypair()
        mint = str(Keypair().pubkey())
        counts = {"simulate": 0, "send": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": int(1.0 * 1e9)}})
            if m == "simulateTransaction":
                counts["simulate"] += 1
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"err": None, "unitsConsumed": 42000, "logs": ["OK"]}}})
            if m == "sendTransaction":
                counts["send"] += 1
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="DRY_RUN_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=test123", trade_sol=0.06),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            pos = await ex.on_v2_signal(_snap("DRY", mint, 7500.0), "V2_RUNNER_5S")
            self.assertIsNotNone(pos)
            assert pos is not None
            self.assertTrue(pos.dry_run)
            self.assertEqual(counts["simulate"], 1)
            self.assertEqual(counts["send"], 0)
            await client.aclose()

    async def test_live_buy_confirm_v2_partials_and_ata_close_rent_recovery(self) -> None:
        kp = Keypair()
        mint = str(Keypair().pubkey())
        ata_pub = str(Keypair().pubkey())
        state = {
            "sol_lamports": int(1.00 * 1e9),
            "token_raw": 0,
            "pump_actions": [],
            "send_calls": 0,
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                req_json = json.loads(request.content.decode())
                action = req_json["action"]
                state["pump_actions"].append((action, req_json["amount"]))
                if action == "buy":
                    state["sol_lamports"] -= int(0.061 * 1e9)
                    state["token_raw"] = 1_000_000_000  # 1000 tokens (6 dec)
                elif action == "sell":
                    amt = req_json["amount"]
                    if amt == "100%":
                        frac = 1.0
                        state["token_raw"] = 0
                    else:
                        sold_raw = int(round(float(amt) * 1e6))
                        frac = min(1.0, sold_raw / max(1, state["token_raw"]))
                        state["token_raw"] = max(0, state["token_raw"] - sold_raw)
                    state["sol_lamports"] += int(0.03 * 1e9 * frac + 0.025 * 1e9)
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))

            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "getLatestBlockhash":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"blockhash": str(Hash.default())}}})
            if m == "sendTransaction":
                state["send_calls"] += 1
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": f"txsig_{state['send_calls']}"})
            if m == "getSignatureStatuses":
                sig = body["params"][0][0]
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": None, "confirmationStatus": "confirmed", "sig": sig}]}})
            if m == "getTokenAccountsByOwner":
                raw = state["token_raw"]
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": str(raw), "decimals": 6, "uiAmount": raw / 1e6}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=test123", trade_sol=0.06, close_empty_ata=True, exit_strategy="v2_aguantar_25"),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            pos = await ex.on_v2_signal(_snap("LIVE", mint, 10000.0), "V2_50W_LIMPIAS", now_ts=1000.0)
            self.assertIsNotNone(pos)
            assert pos is not None
            self.assertFalse(pos.dry_run)

            # Dip -40% -> must hold under v2_aguantar_25
            await ex.on_price_tick(mint, 6000.0, now_ts=1010.0)
            self.assertEqual(pos.status, "OPEN")

            # Rally +38% -> TP1_25, +75% -> TP2_25, +100% peak -> -20% drop -> TRAILING_STOP -> CloseAccount
            await ex.on_price_tick(mint, 13800.0, now_ts=1020.0)
            await ex.on_price_tick(mint, 17500.0, now_ts=1030.0)
            await ex.on_price_tick(mint, 20000.0, now_ts=1040.0)
            await ex.on_price_tick(mint, 15800.0, now_ts=1050.0)

            self.assertEqual(pos.status, "CLOSED")
            self.assertEqual([e.reason for e in pos.exits], ["TP1_25", "TP2_25", "TRAILING_STOP"])
            self.assertTrue(pos.ata_closed)
            self.assertGreater(pos.sol_recovered, pos.sol_spent)
            # 1 buy + 3 sells + 1 CloseAccount = 5 sendTransaction calls
            self.assertEqual(state["send_calls"], 5)
            await client.aclose()

    async def test_panic_sell_all_activates_kill_switch_and_exits_100pct(self) -> None:
        kp = Keypair()
        mint = str(Keypair().pubkey())
        ata_pub = str(Keypair().pubkey())
        state = {"sol_lamports": int(1.0 * 1e9), "token_raw": 500_000_000}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                req_json = json.loads(request.content.decode())
                if req_json["action"] == "sell":
                    state["token_raw"] = 0
                    state["sol_lamports"] += int(0.055 * 1e9)
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "getLatestBlockhash":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"blockhash": str(Hash.default())}}})
            if m == "sendTransaction":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "panicsig"})
            if m == "getSignatureStatuses":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": None, "confirmationStatus": "confirmed"}]}})
            if m == "getTokenAccountsByOwner":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": str(state["token_raw"]), "decimals": 6, "uiAmount": state["token_raw"] / 1e6}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=test123"),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            pos = await ex.on_v2_signal(_snap("PAN", mint, 9000.0), "V2_50W_LIMPIAS")
            self.assertIsNotNone(pos)
            assert pos is not None

            res = await ex.panic_sell_all()
            self.assertTrue(res["ok"])
            self.assertTrue(res["kill_switch"])
            self.assertEqual(res["closed_positions"], [pos.position_id])
            self.assertEqual(len(ex.open_positions), 0)
            await client.aclose()

    def test_dashboard_live_api_requires_confirm_for_real_mode_and_supports_panic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "config.json"
            shutil.copy2(DEFAULT_CONFIG_PATH, tmp_cfg)
            app = create_app(mode="demo", start_background=False, config_path=tmp_cfg)
            # Inject isolated keypair, temp storage & mock RPC into dashboard's SolanaExecutor (independent of host .env/data)
            app.state.dashboard.solana._keypair = Keypair()
            app.state.dashboard.solana.config.rpc_url = "https://mainnet.helius-rpc.com/?api-key=test123"
            app.state.dashboard.solana.config.hard_max_sol_cap = 0.25
            app.state.dashboard.solana.positions_path = Path(tmp) / "live_positions.json"
            app.state.dashboard.solana.events_path = Path(tmp) / "live_trades.jsonl"
            app.state.dashboard.solana.open_positions.clear()
            app.state.dashboard.solana.closed_positions.clear()

            with TestClient(app) as client:
                r0 = client.get("/api/live/status")
                self.assertEqual(r0.status_code, 200)
                self.assertEqual(r0.json()["execution_mode"], "SIMULADOR")

                # Must reject LIVE_SOLANA without confirm_live=True
                r_no_conf = client.post("/api/live/config", json={"execution_mode": "LIVE_SOLANA", "confirm_live": False})
                self.assertEqual(r_no_conf.status_code, 400)

                # Accepts LIVE_SOLANA with confirm_live=True and clamps trade_sol to hard_max_sol_cap
                r_ok = client.post("/api/live/config", json={"execution_mode": "LIVE_SOLANA", "confirm_live": True, "trade_sol": 0.99})
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.json()["execution_mode"], "LIVE_SOLANA")
                self.assertEqual(r_ok.json()["config"]["trade_sol"], 0.25)

                # Panic endpoint activates kill-switch
                r_pan = client.post("/api/live/panic")
                self.assertEqual(r_pan.status_code, 200)
                self.assertTrue(r_pan.json()["kill_switch"])

                # Root HTML includes separated two-tab layout and /api/state includes Solana KPIs + V2 radar reasons
                r_html = client.get("/")
                self.assertEqual(r_html.status_code, 200)
                self.assertIn('id="tabLive"', r_html.text)
                self.assertIn('id="tabSim"', r_html.text)
                self.assertIn("solRadarBody", r_html.text)

                st_payload = client.get("/api/state").json()
                self.assertIn("kpis", st_payload["solana"])
                self.assertIn("equity_curve", st_payload["solana"])
                self.assertIn("sol_price_usd", st_payload["solana"])

    async def test_sol_price_usd_live_kpis_equity_curve_and_legacy_reload(self) -> None:
        """Verify live SOL/USD pricing, real KPIs in USD+SOL, mc_history sparkline, equity_curve, and legacy json reload."""
        kp = Keypair()
        mint_live = str(Keypair().pubkey())

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "dexscreener.com" in url:
                return httpx.Response(
                    200,
                    json={
                        "pairs": [
                            {
                                "chainId": "solana",
                                "quoteToken": {"symbol": "USDC"},
                                "priceUsd": "85.50",
                                "liquidity": {"usd": 12000000.0},
                            }
                        ]
                    },
                )
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": int(0.70 * 1e9)}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            pos_path = Path(tmp) / "live_positions.json"
            # Legacy file without mc_history field (matches existing live_positions.json schema)
            legacy_data = {
                "open": [
                    {
                        "position_id": "SOL-0001",
                        "symbol": "POXCAT",
                        "mint": mint_live,
                        "profile": "V2_50W_LIMPIAS",
                        "opened_at": 1000.0,
                        "entry_mc": 10000.0,
                        "current_mc": 11000.0,
                        "peak_mc": 11500.0,
                        "peak_roi_pct": 15.0,
                        "sol_spent": 0.108,
                        "sol_recovered": 0.0784,
                        "initial_token_amount": 1000.0,
                        "remaining_token_amount": 500.0,
                        "token_decimals": 6,
                        "token_program_id": SPL_TOKEN_PROGRAM_ID,
                        "remaining_fraction": 0.50,
                        "buy_signature": "sig_buy",
                        "dry_run": False,
                        "status": "OPEN",
                        "closed_at": None,
                        "close_reason": "",
                        "last_tick_at": 1060.0,
                        "ata_closed": False,
                        "exits": [],
                    }
                ],
                "closed": [],
            }
            pos_path.write_text(json.dumps(legacy_data), encoding="utf-8")

            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123"),
                keypair=kp,
                positions_path=pos_path,
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            self.assertIn("SOL-0001", ex.open_positions)
            self.assertEqual(len(ex.open_positions["SOL-0001"].mc_history), 2)

            price = await ex.refresh_sol_price_usd(force=True)
            self.assertAlmostEqual(price or 0.0, 85.50, places=2)
            bal = await ex.get_sol_balance(force=True)
            self.assertAlmostEqual(bal, 0.70, places=4)

            await ex.on_price_tick(mint_live, 12000.0, now_ts=1070.0)
            self.assertEqual(len(ex.open_positions["SOL-0001"].mc_history), 3)

            payload = ex.get_status_payload()
            k = payload["kpis"]
            # Remaining 50% of 0.108 SOL at 12000/10000 (=1.2x) -> deployed = 0.0648 SOL
            self.assertAlmostEqual(k["deployed_sol"], 0.0648, places=4)
            self.assertAlmostEqual(k["equity_sol"], 0.7648, places=4)
            self.assertAlmostEqual(k["equity_usd"], round(0.7648 * 85.50, 2), places=2)
            self.assertAlmostEqual(k["total_recovered_sol"], 0.0784, places=4)
            self.assertGreaterEqual(len(payload["equity_curve"]), 1)

            # Verify DashboardState radar includes descriptive v2_reason
            from bot.dashboard import DashboardState
            tmp_cfg = Path(tmp) / "config.json"
            shutil.copy2(DEFAULT_CONFIG_PATH, tmp_cfg)
            ds = DashboardState(mode="demo", config_path=tmp_cfg)
            await ds.process_snapshot(_snap("RADTEST", mint_live, 11000.0))
            radar_rows = ds._serialize_radar()
            self.assertEqual(len(radar_rows), 1)
            self.assertIn("v2_reason", radar_rows[0])
            self.assertNotEqual(radar_rows[0]["v2_reason"], "Sin señal V2")
            await client.aclose()

    async def test_failed_buy_cooldown_429_retry_api_key_sanitization_and_reload(self) -> None:
        """Verify failed buy sets 120s cooldown, HTTP 429 retries, API keys redact, and open positions reload."""
        kp = Keypair()
        mint_fail = str(Keypair().pubkey())
        mint_ok = str(Keypair().pubkey())
        ata_pub = str(Keypair().pubkey())
        state = {"bal_calls": 0, "sol_lamports": int(1.0 * 1e9), "token_raw": 1_000_000_000}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                state["bal_calls"] += 1
                if state["bal_calls"] == 1:
                    return httpx.Response(429, json={"error": "rate limited"})
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "sendTransaction":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "sig_retry"})
            if m == "getSignatureStatuses":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": {"InstructionError": [3, {"Custom": 6005}]}, "confirmationStatus": "confirmed"}]}})
            if m == "getTokenAccountsByOwner":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": str(state["token_raw"]), "decimals": 6, "uiAmount": 1000.0}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            pos_path = Path(tmp) / "live_positions.json"
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123"),
                keypair=kp,
                positions_path=pos_path,
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            # 1. HTTP 429 on first getBalance retries cleanly and succeeds
            bal = await ex.get_sol_balance(force=True)
            self.assertAlmostEqual(bal, 1.0, places=4)
            self.assertEqual(state["bal_calls"], 2)

            # 2. Failed on-chain buy (Custom: 6005) triggers 120s cooldown
            self.assertIsNone(await ex.on_v2_signal(_snap("FAIL", mint_fail, 8000.0), "V2_50W_LIMPIAS"))
            self.assertFalse(ex.can_attempt_buy(mint_fail))

            # 3. API-key redaction in errors/events
            from bot.executor_solana import _sanitize_error
            self.assertEqual(_sanitize_error("https://mainnet.helius-rpc.com/?api-key=secret123 failed"), "https://mainnet.helius-rpc.com/?api-key=*** failed")
            for ev in ex.events:
                self.assertNotIn("secret123", ev.detail)

            # 4. Persistence & restart reload: save an open position and reload in a fresh instance
            from bot.executor_solana import LivePartialExit, LivePosition
            ex.open_positions["SOL-0009"] = LivePosition(
                position_id="SOL-0009", symbol="MPOX", mint=mint_ok, profile="V2_50W_LIMPIAS",
                opened_at=1000.0, entry_mc=6300.0, current_mc=8100.0, peak_mc=8400.0, peak_roi_pct=33.3,
                sol_spent=0.1045, sol_recovered=0.0, initial_token_amount=970000.0, remaining_token_amount=970000.0,
                exits=[LivePartialExit(1010.0, "TP1_25", 0.25, 242500.0, 8600.0, 36.5, 0.035, "sig_tp1")],
            )
            ex._persist_positions()

            ex2 = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="SIMULADOR", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123"),
                keypair=kp,
                positions_path=pos_path,
                events_path=Path(tmp) / "ev.jsonl",
            )
            self.assertIn("SOL-0009", ex2.open_positions)
            self.assertEqual(ex2.open_positions["SOL-0009"].symbol, "MPOX")
            self.assertEqual(len(ex2.open_positions["SOL-0009"].exits), 1)
            self.assertEqual(ex2._pos_seq, 9)
            self.assertIn(mint_ok, ex2._entered_mints)
            await client.aclose()

    async def test_concurrent_v2_buys_serialized_respect_max_open_and_exact_sol_spent(self) -> None:
        """Concurrent V2 signals serialize via _buy_lock: cap max_open_positions=2 and record individual sol_spent."""
        kp = Keypair()
        mints = [str(Keypair().pubkey()) for _ in range(3)]
        ata_pub = str(Keypair().pubkey())
        state = {"sol_lamports": int(1.0 * 1e9), "sends": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "getLatestBlockhash":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"blockhash": str(Hash.default())}}})
            if m == "sendTransaction":
                state["sends"] += 1
                state["sol_lamports"] -= int(0.062 * 1e9)
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": f"sig_conc_{state['sends']}"})
            if m == "getSignatureStatuses":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": None, "confirmationStatus": "confirmed"}]}})
            if m == "getTokenAccountsByOwner":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": "500000000", "decimals": 6, "uiAmount": 500.0}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123", trade_sol=0.06, max_open_positions=2),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            results = await asyncio.gather(
                ex.on_v2_signal(_snap("C1", mints[0], 8000.0), "V2_50W_LIMPIAS"),
                ex.on_v2_signal(_snap("C2", mints[1], 8500.0), "V2_50W_LIMPIAS"),
                ex.on_v2_signal(_snap("C3", mints[2], 9000.0), "V2_50W_LIMPIAS"),
            )
            opened = [r for r in results if r is not None]
            self.assertEqual(len(opened), 2)
            self.assertEqual(len(ex.open_positions), 2)
            self.assertEqual(state["sends"], 2)
            for p in opened:
                self.assertAlmostEqual(p.sol_spent, 0.062, places=4)
            await client.aclose()

    async def test_pumpfun_onchain_curve_overrides_stale_meteora_ghost_pool(self) -> None:
        """On-chain Pump.fun BondingCurve reads real MC and _pick_best_dexscreener_mc ignores $1.19 ghost pools."""
        import base64
        import struct
        from bot.executor_solana import _pick_best_dexscreener_mc

        pairs = [
            {"chainId": "solana", "dexId": "meteora", "marketCap": 12365.0, "liquidity": {"usd": 1.19}},
            {"chainId": "solana", "dexId": "pumpfun", "marketCap": 17741.34, "liquidity": None},
        ]
        self.assertAlmostEqual(_pick_best_dexscreener_mc(pairs), 17741.34, places=2)

        kp = Keypair()
        mint = str(Keypair().pubkey())
        # Encode Pump.fun BondingCurve: 8-byte discriminator + <QQQQQ?
        raw_curve = b"\x00" * 8 + struct.pack(
            "<QQQQQ?",
            412_191_252_000_000,   # v_tok (6 dec)
            78_090_000_000,        # v_sol (9 dec)
            100_000_000_000_000,   # r_tok
            30_000_000_000,        # r_sol
            1_000_000_000_000_000, # supply 1B (6 dec)
            False,                 # complete
        )
        b64_curve = base64.b64encode(raw_curve).decode("ascii")

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            if body["method"] == "getAccountInfo":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"data": [b64_curve, "base64"]}}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123"),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            ex.sol_price_usd = 60.4
            curve = await ex._fetch_pumpfun_curve_mc_usd(mint)
            self.assertIsNotNone(curve)
            assert curve is not None
            mc_usd, complete, supply_ui = curve
            self.assertFalse(complete)
            self.assertAlmostEqual(supply_ui, 1_000_000_000.0, places=0)
            self.assertAlmostEqual(mc_usd, 11442.84, delta=5.0)
            await client.aclose()

    async def test_live_buy_calibrates_entry_mc_to_real_onchain_fill(self) -> None:
        """entry_mc calibrates to actual on-chain fill cost per token when sol_price_usd is known."""
        kp = Keypair()
        mint = str(Keypair().pubkey())
        ata_pub = str(Keypair().pubkey())
        state = {"sol_lamports": int(1.0 * 1e9), "token_raw": 850_000_000_000}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "getLatestBlockhash":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"blockhash": str(Hash.default())}}})
            if m == "sendTransaction":
                state["sol_lamports"] -= int(0.10 * 1e9)
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "sig_fill_cal"})
            if m == "getSignatureStatuses":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": None, "confirmationStatus": "confirmed"}]}})
            if m == "getTokenAccountsByOwner":
                raw = state["token_raw"]
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": str(raw), "decimals": 6, "uiAmount": raw / 1e6}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123", trade_sol=0.10),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            ex.sol_price_usd = 60.0
            pos = await ex.on_v2_signal(_snap("FILL", mint, 6100.0), "V2_50W_LIMPIAS")
            self.assertIsNotNone(pos)
            assert pos is not None
            # 0.10 SOL * $60 / 850,000 tokens * 1B supply = $7,058.82
            self.assertAlmostEqual(pos.entry_mc, 7058.82, places=2)
            await client.aclose()

    async def test_live_exit_v2_mitad_45_takes_50pct_at_45_and_trails_18pct(self) -> None:
        """Default v2_mitad_45 holds -40% dip, sells 50% at +45% (TP1_50), then trails -18% on the rest."""
        kp = Keypair()
        mint = str(Keypair().pubkey())
        ata_pub = str(Keypair().pubkey())
        state = {"sol_lamports": int(1.0 * 1e9), "token_raw": 0, "send_calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                req_json = json.loads(request.content.decode())
                if req_json["action"] == "buy":
                    state["sol_lamports"] -= int(0.061 * 1e9)
                    state["token_raw"] = 1_000_000_000
                elif req_json["action"] == "sell":
                    amt = req_json["amount"]
                    if amt == "100%":
                        frac = 1.0
                        state["token_raw"] = 0
                    else:
                        sold_raw = int(round(float(amt) * 1e6))
                        frac = min(1.0, sold_raw / max(1, state["token_raw"]))
                        state["token_raw"] = max(0, state["token_raw"] - sold_raw)
                    state["sol_lamports"] += int(0.05 * 1e9 * frac + 0.015 * 1e9)
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": state["sol_lamports"]}})
            if m == "getLatestBlockhash":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"blockhash": str(Hash.default())}}})
            if m == "sendTransaction":
                state["send_calls"] += 1
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": f"txm45_{state['send_calls']}"})
            if m == "getSignatureStatuses":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"err": None, "confirmationStatus": "confirmed"}]}})
            if m == "getTokenAccountsByOwner":
                raw = state["token_raw"]
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": [{"pubkey": ata_pub, "account": {"owner": SPL_TOKEN_PROGRAM_ID, "data": {"parsed": {"info": {"tokenAmount": {"amount": str(raw), "decimals": 6, "uiAmount": raw / 1e6}}}}}}]}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=test123", trade_sol=0.06, close_empty_ata=True),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            self.assertEqual(ex.config.exit_strategy, "v2_mitad_45")
            pos = await ex.on_v2_signal(_snap("M45", mint, 10000.0), "V2_50W_LIMPIAS", now_ts=1000.0)
            assert pos is not None

            await ex.on_price_tick(mint, 6000.0, now_ts=1010.0)   # -40% dip -> hold
            self.assertEqual(pos.status, "OPEN")

            await ex.on_price_tick(mint, 14600.0, now_ts=1020.0)  # +46% -> TP1_50 (50%)
            self.assertEqual(pos.status, "OPEN")
            self.assertAlmostEqual(pos.remaining_fraction, 0.50, places=3)
            self.assertEqual([e.reason for e in pos.exits], ["TP1_50"])

            await ex.on_price_tick(mint, 20000.0, now_ts=1030.0)  # +100% peak
            await ex.on_price_tick(mint, 16200.0, now_ts=1040.0)  # -19% from peak <= 0.82 -> TRAILING_STOP
            self.assertEqual(pos.status, "CLOSED")
            self.assertEqual([e.reason for e in pos.exits], ["TP1_50", "TRAILING_STOP"])
            self.assertTrue(pos.ata_closed)
            await client.aclose()

    async def test_onchain_price_ignores_stale_ws_square_wave_and_aborts_stale_prebuy(self) -> None:
        """Ignore stale WS ticks once on-chain curve updates, and abort buy if curve is >20% below WS."""
        import base64
        import struct
        from bot.executor_solana import LivePosition

        kp = Keypair()
        mint_open = str(Keypair().pubkey())
        mint_stale = str(Keypair().pubkey())
        calls = {"pumpportal": 0, "send": 0}

        # Encode curve MC ~= $2,232 at SOL=$60: v_sol=37.2B / v_tok=1B * 1e9 * 60 -> ~$2,232
        raw_curve = b"\x00" * 8 + struct.pack(
            "<QQQQQ?",
            1_000_000_000_000_000,
            37_200_000_000,
            100_000_000_000_000,
            7_200_000_000,
            1_000_000_000_000_000,
            False,
        )
        b64_curve = base64.b64encode(raw_curve).decode("ascii")

        def handler(request: httpx.Request) -> httpx.Response:
            if "pumpportal" in str(request.url):
                calls["pumpportal"] += 1
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            body = json.loads(request.content.decode())
            m = body["method"]
            if m == "getBalance":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": int(1.0 * 1e9)}})
            if m == "getAccountInfo":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"data": [b64_curve, "base64"]}}})
            if m == "sendTransaction":
                calls["send"] += 1
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=secret123", trade_sol=0.06),
                keypair=kp,
                positions_path=Path(tmp) / "pos.json",
                events_path=Path(tmp) / "ev.jsonl",
                http_client=client,
            )
            ex.sol_price_usd = 60.0
            ex.open_positions["SOL-0001"] = LivePosition(
                position_id="SOL-0001", symbol="ROB", mint=mint_open, profile="V2_50W_LIMPIAS",
                opened_at=1000.0, entry_mc=4190.0, current_mc=4190.0, peak_mc=4190.0, peak_roi_pct=0.0,
                sol_spent=0.10, sol_recovered=0.0, initial_token_amount=1000.0, remaining_token_amount=1000.0,
                dry_run=False, last_tick_at=1000.0,
            )

            # 1. On-chain tick at $2,232 -> ignored by SL test? Wait: keep above -48% e.g. $2,500 so pos stays OPEN!
            await ex.on_price_tick(mint_open, 2500.0, now_ts=1005.0, source="onchain")
            self.assertAlmostEqual(ex.open_positions["SOL-0001"].current_mc, 2500.0, places=1)
            # Stale WS tick jumps back up to $5,445 -> MUST be ignored (no square wave / fake peak!)
            await ex.on_price_tick(mint_open, 5445.0, now_ts=1006.0, source="ws")
            self.assertAlmostEqual(ex.open_positions["SOL-0001"].current_mc, 2500.0, places=1)
            self.assertAlmostEqual(ex.open_positions["SOL-0001"].peak_mc, 4190.0, places=1)

            # 2. Pre-buy staleness check: WS says $5,445, on-chain curve is $2,232 -> abort without calling PumpPortal
            res = await ex.on_v2_signal(_snap("ROB2", mint_stale, 5445.0), "V2_50W_LIMPIAS", now_ts=1010.0)
            self.assertIsNone(res)
            self.assertEqual(calls["pumpportal"], 0)
            self.assertEqual(calls["send"], 0)
            self.assertFalse(ex.can_attempt_buy(mint_stale, now_ts=1015.0))
            await client.aclose()

    def test_daily_loss_filters_old_days_and_reset_session_archives_closed(self) -> None:
        """9s confirm timeout, daily_loss ignores prior days, and reset_session_stats archives closed & resets SL."""
        import time as _time
        from bot.executor_solana import LivePosition

        with tempfile.TemporaryDirectory() as tmp:
            pos_path = Path(tmp) / "live_positions.json"
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", daily_max_loss_sol=0.35, kill_switch=True),
                keypair=Keypair(),
                positions_path=pos_path,
                events_path=Path(tmp) / "ev.jsonl",
            )
            self.assertEqual(ex.config.confirm_timeout_sec, 9.0)

            now = _time.time()
            # Closed 2 days ago: must NOT count toward today's daily_loss_used_sol()
            ex.closed_positions.append(
                LivePosition(
                    position_id="SOL-OLD", symbol="OLD", mint=str(Keypair().pubkey()), profile="V2_50W_LIMPIAS",
                    opened_at=now - 172900, entry_mc=6000.0, current_mc=3000.0, peak_mc=6000.0, peak_roi_pct=0.0,
                    sol_spent=0.30, sol_recovered=0.05, initial_token_amount=1000.0, remaining_token_amount=0.0,
                    remaining_fraction=0.0, dry_run=False, status="CLOSED", closed_at=now - 172800, close_reason="STOP_LOSS_HARD",
                )
            )
            self.assertAlmostEqual(ex.daily_loss_used_sol(), 0.0, places=5)

            # Closed today (-0.10 SOL loss) + 1 open position
            ex.closed_positions.append(
                LivePosition(
                    position_id="SOL-TDY", symbol="TDY", mint=str(Keypair().pubkey()), profile="V2_50W_LIMPIAS",
                    opened_at=now - 60, entry_mc=6000.0, current_mc=3000.0, peak_mc=6000.0, peak_roi_pct=0.0,
                    sol_spent=0.15, sol_recovered=0.05, initial_token_amount=1000.0, remaining_token_amount=0.0,
                    remaining_fraction=0.0, dry_run=False, status="CLOSED", closed_at=now - 10, close_reason="STOP_LOSS_HARD",
                )
            )
            ex.open_positions["SOL-OPN"] = LivePosition(
                position_id="SOL-OPN", symbol="OPN", mint=str(Keypair().pubkey()), profile="V2_50W_LIMPIAS",
                opened_at=now - 30, entry_mc=6000.0, current_mc=6500.0, peak_mc=6500.0, peak_roi_pct=8.3,
                sol_spent=0.10, sol_recovered=0.0, initial_token_amount=1000.0, remaining_token_amount=1000.0,
                remaining_fraction=1.0, dry_run=False, status="OPEN", last_tick_at=now,
            )
            self.assertAlmostEqual(ex.daily_loss_used_sol(), 0.10, places=5)

            res = ex.reset_session_stats()
            self.assertTrue(res["ok"])
            self.assertEqual(res["archived_closed"], 2)
            self.assertEqual(res["open_preserved"], 1)
            self.assertEqual(len(ex.closed_positions), 0)
            self.assertEqual(len(ex.open_positions), 1)
            self.assertFalse(ex.config.kill_switch)
            self.assertAlmostEqual(ex.daily_loss_used_sol(), 0.0, places=5)
            archives = list(Path(tmp).glob("live_positions_archive_*.json"))
            self.assertEqual(len(archives), 1)

    def test_remote_basic_auth_protects_tunneled_requests_while_localhost_is_open(self) -> None:
        """Tunneled/remote traffic requires HTTP Basic Auth while localhost remains open."""
        import base64

        app = create_app(
            mode="demo",
            start_background=False,
            remote_user="taoufik",
            remote_pass="S3cr3t-Movil!",
        )
        with TestClient(app) as client:
            # 1. Local testserver access works with no auth prompt
            r_local = client.get("/api/state")
            self.assertEqual(r_local.status_code, 200)

            # 2. Cloudflare forwarded header without auth -> 401 + WWW-Authenticate
            r_noauth = client.get("/api/state", headers={"CF-Connecting-IP": "1.2.3.4"})
            self.assertEqual(r_noauth.status_code, 401)
            self.assertIn("Basic", r_noauth.headers.get("WWW-Authenticate", ""))
            self.assertEqual(r_noauth.headers.get("X-Robots-Tag"), "noindex, nofollow")

            # 3. Wrong password -> 401
            bad_tok = base64.b64encode(b"taoufik:wrongpass").decode("ascii")
            r_bad = client.get(
                "/api/state",
                headers={"CF-Connecting-IP": "1.2.3.4", "Authorization": f"Basic {bad_tok}"},
            )
            self.assertEqual(r_bad.status_code, 401)

            # 4. Valid Basic Auth -> 200 + noindex header
            good_tok = base64.b64encode(b"taoufik:S3cr3t-Movil!").decode("ascii")
            r_ok = client.get(
                "/api/state",
                headers={"CF-Connecting-IP": "1.2.3.4", "Authorization": f"Basic {good_tok}"},
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.headers.get("X-Robots-Tag"), "noindex, nofollow")

    async def test_non_sol_pumpfun_curve_returns_none_and_routes_via_jupiter(self) -> None:
        """Multi-quote Pump.fun curves (e.g. WBTC/PUMP at offset 83..115) return None and route via Jupiter."""
        import base64
        import struct

        kp = Keypair()
        non_sol_mint = str(Keypair().pubkey())
        sol_zero_mint = str(Keypair().pubkey())
        quote_mint_bytes = bytes(Keypair().pubkey())

        def _make_206_curve(v_tok: int, v_sol: int, q_bytes: bytes) -> str:
            buf = bytearray(206)
            buf[:8] = b"\x17\xb7\xf8\x37\x60\xd8\xac\x60"
            struct.pack_into("<QQQQQ?", buf, 8, v_tok, v_sol, v_tok, v_sol, 1_000_000_000_000_000, False)
            buf[83:115] = q_bytes
            return base64.b64encode(bytes(buf)).decode("ascii")

        non_sol_pda, _ = Pubkey.find_program_address([b"bonding-curve", bytes(Pubkey.from_string(non_sol_mint))], Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"))
        sol_zero_pda, _ = Pubkey.find_program_address([b"bonding-curve", bytes(Pubkey.from_string(sol_zero_mint))], Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"))
        calls = {"pumpportal": 0, "jupiter_quote": 0, "jupiter_swap": 0}
        dummy_b64 = base64.b64encode(_unsigned_dummy_tx(kp.pubkey())).decode("ascii")

        def handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "pumpportal" in u:
                calls["pumpportal"] += 1
                return httpx.Response(200, content=_unsigned_dummy_tx(kp.pubkey()))
            if "lite-api.jup.ag/swap/v1/quote" in u:
                calls["jupiter_quote"] += 1
                return httpx.Response(200, json={"inputMint": "So1", "outputMint": non_sol_mint, "outAmount": "12345"})
            if "lite-api.jup.ag/swap/v1/swap" in u:
                calls["jupiter_swap"] += 1
                return httpx.Response(200, json={"swapTransaction": dummy_b64})
            body = json.loads(request.content.decode())
            if body["method"] == "getAccountInfo":
                acct = body["params"][0]
                if acct == str(non_sol_pda):
                    data_b64 = _make_206_curve(1_010_605_360_708_344, 7_477_713, quote_mint_bytes)
                elif acct == str(sol_zero_pda):
                    data_b64 = _make_206_curve(1_000_000_000_000_000, 30_000_000_000, b"\x00" * 32)
                else:
                    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": None}})
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"value": {"data": [data_b64, "base64"]}}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})

        with tempfile.TemporaryDirectory() as tmp:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            ex = SolanaExecutor(
                SolanaExecutorConfig(execution_mode="LIVE_SOLANA", rpc_url="https://mainnet.helius-rpc.com/?api-key=test"),
                keypair=kp,
                positions_path=Path(tmp) / "p.json",
                events_path=Path(tmp) / "e.jsonl",
                http_client=client,
            )
            ex.sol_price_usd = 60.0

            # 1. Non-SOL quote curve must return None and mark mint for Jupiter routing
            mc_non = await ex._fetch_pumpfun_curve_mc_usd(non_sol_mint)
            self.assertIsNone(mc_non)
            self.assertIn(non_sol_mint, ex._non_sol_curve_mints)

            # 2. SOL-quoted 206-byte curve (zeros at 83..115) computes USD MC normally ($1,800 @ $60/SOL)
            mc_sol = await ex._fetch_pumpfun_curve_mc_usd(sol_zero_mint)
            self.assertIsNotNone(mc_sol)
            assert mc_sol is not None
            self.assertAlmostEqual(mc_sol[0], 1800.0, places=1)
            self.assertNotIn(sol_zero_mint, ex._non_sol_curve_mints)

            # 3. Build swap tx for non-SOL curve -> Jupiter called directly, PumpPortal skipped
            raw = await ex._build_unsigned_swap_tx("buy", non_sol_mint, 0.1, True, 100_000_000, 15.0)
            self.assertIsNotNone(raw)
            self.assertEqual(calls["pumpportal"], 0)
            self.assertEqual(calls["jupiter_quote"], 1)
            self.assertEqual(calls["jupiter_swap"], 1)
            await client.aclose()


if __name__ == "__main__":
    unittest.main()
