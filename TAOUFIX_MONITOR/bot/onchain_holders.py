"""Auditoria de holders FUERA de Padre.

Por que existe: Padre no siempre publica la lista de 50 wallets. Cuando no la
publica, esa moneda se queda sin Bloque 3. Este modulo saca el dato de fuera,
como haria una persona mirando la moneda: desde un explorador independiente.

Fuente: API publica de RugCheck (sin clave).
    GET https://api.rugcheck.xyz/v1/tokens/<mint>/report

Que se guarda de cada moneda:
  - total de holders
  - los 20 holders mas grandes, con su wallet y su % del suministro
  - top 10 % y top 20 % juntos
  - cuantos de esos holders estan marcados como insider
  - % del creador
  - si la wallet es de exchange, locker o AMM (etiquetas conocidas)
  - avisos de riesgo que da el explorador

Uso desde codigo:
    aud = OnchainAuditor()
    await aud.start(stop_event) o crear tarea con aud.run_forever(stop)
    aud.request(mint)
    aud.get(mint)      # ultimo resultado o None

Uso desde consola:
    py -3 -m bot.onchain_holders <mint>
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = WORKSPACE_DIR / "data" / "onchain.db"
BASE_URL = "https://api.rugcheck.xyz/v1/tokens"
CACHE_SEC = 600.0
MAX_CONCURRENT = 3


def _get(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "taoufix-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS onchain_audits (
                mint TEXT PRIMARY KEY,
                ts REAL,
                holders_ok INTEGER,
                total_holders INTEGER,
                top10_pct REAL,
                top20_pct REAL,
                insider_holders INTEGER,
                insider_pct REAL,
                creator_pct REAL,
                known_wallets INTEGER,
                score REAL,
                risks TEXT,
                wallets_json TEXT
            )
            """
        )
        c.commit()


def audit_mint(mint: str) -> dict[str, Any]:
    """Lee el informe publico del token y devuelve el resumen. Bloqueante."""
    res: dict[str, Any] = {
        "mint": mint,
        "holders_ok": False,
        "total_holders": 0,
        "top10_pct": 0.0,
        "top20_pct": 0.0,
        "insider_holders": 0,
        "insider_pct": 0.0,
        "creator_pct": 0.0,
        "known_wallets": 0,
        "score": 0.0,
        "risks": [],
        "wallets": [],
    }
    try:
        data = _get(f"{BASE_URL}/{mint}/report")
    except Exception as e:  # noqa: BLE001
        res["error"] = f"{type(e).__name__}: {e}"
        return res

    if not isinstance(data, dict):
        res["error"] = "respuesta vacia"
        return res

    holders = data.get("topHolders") or []
    known = data.get("knownAccounts") or {}
    supply_raw = float(((data.get("token") or {}).get("supply")) or 0.0)
    decimals = int(((data.get("token") or {}).get("decimals")) or 6)
    supply = supply_raw / (10**decimals) if supply_raw > 0 else 0.0

    wallets: list[dict[str, Any]] = []
    for h in holders[:20]:
        if not isinstance(h, dict):
            continue
        pct = float(h.get("pct") or 0.0)
        wallets.append(
            {
                "token_account": str(h.get("address") or ""),
                "wallet": str(h.get("owner") or ""),
                "pct": round(pct, 3),
                "insider": bool(h.get("insider")),
            }
        )

    pcts = sorted((w["pct"] for w in wallets), reverse=True)
    insider_w = [w for w in wallets if w["insider"]]
    creator_pct = 0.0
    creator_bal = float(data.get("creatorBalance") or 0.0)
    if supply > 0 and creator_bal > 0:
        creator_pct = round(creator_bal / (10**decimals) / supply * 100.0, 3)

    known_hits = 0
    for w in wallets:
        if w["wallet"] and w["wallet"] in known:
            known_hits += 1

    risks = data.get("risks") or []
    risk_names = [
        str((r or {}).get("name") or "") for r in risks if isinstance(r, dict)
    ]

    res.update(
        {
            "holders_ok": bool(wallets),
            "total_holders": int(data.get("totalHolders") or 0),
            "top10_pct": round(sum(pcts[:10]), 2),
            "top20_pct": round(sum(pcts[:20]), 2),
            "insider_holders": len(insider_w),
            "insider_pct": round(sum(w["pct"] for w in insider_w), 2),
            "creator_pct": creator_pct,
            "known_wallets": known_hits,
            "score": float(data.get("score") or 0.0),
            "risks": risk_names,
            "wallets": wallets,
        }
    )
    return res


def save(res: dict[str, Any], path: Path = DB_PATH) -> None:
    _init_db(path)
    with sqlite3.connect(path) as c:
        c.execute(
            """
            INSERT OR REPLACE INTO onchain_audits
            (mint, ts, holders_ok, total_holders, top10_pct, top20_pct,
             insider_holders, insider_pct, creator_pct, known_wallets, score,
             risks, wallets_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                res.get("mint", ""),
                time.time(),
                1 if res.get("holders_ok") else 0,
                int(res.get("total_holders") or 0),
                float(res.get("top10_pct") or 0.0),
                float(res.get("top20_pct") or 0.0),
                int(res.get("insider_holders") or 0),
                float(res.get("insider_pct") or 0.0),
                float(res.get("creator_pct") or 0.0),
                int(res.get("known_wallets") or 0),
                float(res.get("score") or 0.0),
                json.dumps(res.get("risks") or [], ensure_ascii=False),
                json.dumps(res.get("wallets") or [], ensure_ascii=False),
            ),
        )
        c.commit()


class OnchainAuditor:
    """Cola en segundo plano con cache. No bloquea el lector de Padre."""

    def __init__(self, path: Path = DB_PATH, cache_sec: float = CACHE_SEC) -> None:
        self.path = path
        self.cache_sec = cache_sec
        self.results: dict[str, dict[str, Any]] = {}
        self.last_ts: dict[str, float] = {}
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=400)
        self.pending: set[str] = set()
        self.done = 0
        self.failed = 0
        self.last_error = ""
        self._sem = asyncio.Semaphore(MAX_CONCURRENT)

    def get(self, mint: str) -> Optional[dict[str, Any]]:
        res = self.results.get(mint)
        if res and time.time() - self.last_ts.get(mint, 0.0) <= self.cache_sec * 3:
            return res
        return None

    def request(self, mint: str) -> bool:
        if not mint or len(mint) < 30:
            return False
        now = time.time()
        if now - self.last_ts.get(mint, 0.0) < self.cache_sec:
            return False
        if mint in self.pending or self.queue.full():
            return False
        self.pending.add(mint)
        try:
            self.queue.put_nowait(mint)
            return True
        except asyncio.QueueFull:
            self.pending.discard(mint)
            return False

    async def _one(self, mint: str) -> None:
        async with self._sem:
            try:
                res = await asyncio.to_thread(audit_mint, mint)
                self.results[mint] = res
                self.last_ts[mint] = time.time()
                if res.get("holders_ok"):
                    self.done += 1
                    await asyncio.to_thread(save, res, self.path)
                else:
                    self.failed += 1
                    self.last_error = f"{mint[:8]}: {res.get('error', 'sin holders')}"
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.failed += 1
                self.last_error = f"{type(e).__name__}: {e}"
            finally:
                self.pending.discard(mint)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        tasks: list[asyncio.Task[Any]] = []
        while not stop_event.is_set():
            try:
                mint = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            tasks = [t for t in tasks if not t.done()]
            tasks.append(asyncio.create_task(self._one(mint)))
        for t in tasks:
            t.cancel()

    def stats(self) -> dict[str, Any]:
        return {
            "done": self.done,
            "failed": self.failed,
            "queued": self.queue.qsize(),
            "pending": len(self.pending),
            "last_error": self.last_error,
        }


def main() -> int:
    import sys

    if len(sys.argv) < 2:
        print("Uso: py -3 -m bot.onchain_holders <mint>")
        return 1
    mint = sys.argv[1].strip()
    res = audit_mint(mint)
    print(f"holders totales: {res['total_holders']}")
    print(f"top 10: {res['top10_pct']}%   top 20: {res['top20_pct']}%")
    print(f"insiders: {res['insider_holders']} ({res['insider_pct']}%)")
    print(f"creador: {res['creator_pct']}%   wallets conocidas: {res['known_wallets']}")
    print(f"score: {res['score']}   riesgos: {res['risks']}")
    if res.get("error"):
        print(f"error: {res['error']}")
    for w in (res.get("wallets") or [])[:10]:
        print(f"  {(w['wallet'] or '(sin dueno)')[:12]}  {w['pct']:>6.2f}%  insider={w['insider']}")
    if res.get("holders_ok"):
        save(res)
        print(f"guardado en {DB_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
