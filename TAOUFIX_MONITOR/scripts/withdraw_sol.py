from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from solders.hash import Hash
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.executor_solana import SolanaExecutor


async def _run_withdraw(to_addr: str, sol_amount: float | None, send_all: bool) -> int:
    ex = SolanaExecutor.from_env(WORKSPACE_DIR / ".env")
    try:
        conn = await ex.test_connection()
        if not conn.get("ok"):
            print(f"Error de conexión: {conn.get('error')}")
            return 1
        assert ex._keypair is not None
        bal = float(conn["sol_balance"])
        lamports_bal = int(round(bal * 1e9))
        fee_buffer = 10_000  # 0.00001 SOL (> 5000 base fee)
        if send_all:
            lamports_send = max(0, lamports_bal - fee_buffer)
        else:
            lamports_send = int(round(float(sol_amount or 0.0) * 1e9))
        if lamports_send <= 0 or lamports_send + fee_buffer > lamports_bal:
            print(f"Saldo insuficiente ({bal:.6f} SOL) para enviar {lamports_send / 1e9:.6f} SOL.")
            return 1

        to_pub = Pubkey.from_string(to_addr.strip())
        ix = transfer(TransferParams(from_pubkey=ex._keypair.pubkey(), to_pubkey=to_pub, lamports=lamports_send))
        bh_res = await ex._rpc_call("getLatestBlockhash", [{"commitment": "confirmed"}])
        bh = Hash.from_string(bh_res["value"]["blockhash"])
        msg = MessageV0.try_compile(
            payer=ex._keypair.pubkey(),
            instructions=[ix],
            address_lookup_table_accounts=[],
            recent_blockhash=bh,
        )
        signed = VersionedTransaction(msg, [ex._keypair])
        ok, status = await ex._broadcast_and_confirm(bytes(signed), str(signed.signatures[0]))
        if not ok:
            print(f"Error enviando: {status}")
            return 1
        print(f"Enviado {lamports_send / 1e9:.6f} SOL -> {to_pub} ({status})")
        print(f"https://solscan.io/tx/{signed.signatures[0]}")
        return 0
    finally:
        await ex.aclose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Withdraw SOL from local bot wallet back to Phantom.")
    parser.add_argument("--to", required=True, help="Destination Solana address.")
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--sol", type=float, help="Amount of SOL to withdraw.")
    grp.add_argument("--all", action="store_true", help="Withdraw all SOL minus tx fee.")
    args = parser.parse_args()
    return asyncio.run(_run_withdraw(args.to, args.sol, args.all))


if __name__ == "__main__":
    raise SystemExit(main())
