"""Desenlace independiente via DexScreener — corrige sesgo de supervivencia.

Problema: research.db sigue la moneda solo si sigue visible en Trenches.
mc_15m ~20% y mc_30m 0% -> PF falso.

Solucion: para cada mint visto, pedir MC a DexScreener durante 60 min
aunque salga de Trenches. Si no hay dato, se marca UNKNOWN y se excluye.
Nunca se imputa.

Uso en live (dashboard):
  tracker = IndependentOutcomeTracker()
  tracker.register_mint(mint, symbol, mc_hint)
  await tracker.poll_loop_forever(stop_event)  # cada 25 s, batch 30

Uso manual:
  python -m bot.outcome_tracker --once
  python -m bot.outcome_tracker --stats
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
import urllib.request
from pathlib import Path
from typing import Any

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = WORKSPACE_DIR / "data" / "independent_outcomes.db"

DEX_URL = "https://api.dexscreener.com/tokens/v1/solana/{mints}"
BATCH = 30
POLL_SEC = 15.0
TRACK_SEC = 3600.0  # 60 min
HORIZONS = (30, 60, 120, 300, 600, 900, 1800, 3600)
MAX_PER_CYCLE = 240  # 8 lotes de 30 = 8 peticiones por ciclo


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10.0)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute(
        """CREATE TABLE IF NOT EXISTS mints (
          mint TEXT PRIMARY KEY, symbol TEXT, first_seen_ts REAL,
          first_mc REAL, status TEXT DEFAULT 'TRACKING')"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS ticks (
          mint TEXT, ts REAL, mc_usd REAL, price_usd REAL, liq_usd REAL)"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_ticks_mint ON ticks(mint, ts);")
    # migracion simple
    cols = {r[1] for r in con.execute("PRAGMA table_info(mints)").fetchall()}
    if "status" not in cols:
        con.execute("ALTER TABLE mints ADD COLUMN status TEXT DEFAULT 'TRACKING'")
    con.commit()
    return con


SOL_MINT = "So11111111111111111111111111111111111111112"


def _http_json(url: str, timeout: float = 12.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "taoufik-research/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def dex_reachable(timeout: float = 10.0) -> bool:
    """True si DexScreener responde 200. No mira si la moneda tiene MC."""
    try:
        return isinstance(_http_json(DEX_URL.format(mints=SOL_MINT), timeout), list)
    except Exception:
        return False


def fetch_dex_batch(mints: list[str], timeout: float = 12.0) -> dict[str, dict[str, float]]:
    """Devuelve {mint: {mc, price, liq}}.
    mc puede ser 0 si el par no lo publica (ej. pares viejos).
    Ese mint se guarda como mc=0 y NO se imputa en el analisis."""
    out: dict[str, dict[str, float]] = {}
    if not mints:
        return out
    for i in range(0, len(mints), BATCH):
        chunk = mints[i:i + BATCH]
        try:
            data = _http_json(DEX_URL.format(mints=",".join(chunk)), timeout)
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        for item in data:
            try:
                base = (item.get("baseToken") or {}).get("address", "")
                mc = float(item.get("marketCap") or item.get("fdv") or 0.0)
                price = float(item.get("priceUsd") or 0.0)
                liq = float((item.get("liquidity") or {}).get("usd") or 0.0)
                if base:
                    out[base] = {"mc": mc, "price": price, "liq": liq}
            except Exception:
                continue
    return out


class IndependentOutcomeTracker:
    def __init__(self, db_path: Path = DEFAULT_DB) -> None:
        self.db_path = Path(db_path)
        self.con = _connect(self.db_path)

    def register_mint(self, mint: str, symbol: str = "", mc_hint: float = 0.0) -> None:
        if not mint or len(mint) < 25:
            return
        now = time.time()
        self.con.execute(
            "INSERT OR IGNORE INTO mints(mint,symbol,first_seen_ts,first_mc) VALUES(?,?,?,?)",
            (mint, symbol[:16], now, float(mc_hint or 0.0)),
        )
        self.con.commit()

    def active_mints(self) -> list[tuple[str, float]]:
        now = time.time()
        # Las mas recientes primero y un tope por ciclo para no pasar el
        # limite de peticiones de DexScreener (300 por minuto).
        rows = self.con.execute(
            "SELECT mint, first_seen_ts FROM mints WHERE status='TRACKING' "
            "ORDER BY first_seen_ts DESC LIMIT ?",
            (MAX_PER_CYCLE,),
        ).fetchall()
        act = [(m, t) for m, t in rows if (now - float(t)) <= TRACK_SEC + 300]
        # cierra los viejos: si tienen >=3 ticks -> CLOSED, si no -> UNKNOWN
        for m, t in rows:
            if (now - float(t)) > TRACK_SEC + 300:
                n = self.con.execute("SELECT COUNT(*) FROM ticks WHERE mint=?", (m,)).fetchone()[0]
                st = "CLOSED" if n >= 3 else "UNKNOWN_EXCLUDED"
                self.con.execute("UPDATE mints SET status=? WHERE mint=?", (st, m))
        self.con.commit()
        return act

    def poll_once(self) -> int:
        act = self.active_mints()
        if not act:
            return 0
        mints = [m for m, _ in act]
        res = fetch_dex_batch(mints)
        now = time.time()
        n = 0
        for mint in mints:
            d = res.get(mint)
            if d is None or d["mc"] <= 0:
                continue  # desconocido en este tick, no imputar
            self.con.execute(
                "INSERT INTO ticks(mint,ts,mc_usd,price_usd,liq_usd) VALUES(?,?,?,?,?)",
                (mint, now, d["mc"], d["price"], d["liq"]),
            )
            n += 1
        self.con.commit()
        return n

    def outcome_at(self, mint: str, horizon_sec: float) -> float | None:
        """MC independiente mas cercano a first_seen + horizon. None si desconocido."""
        row = self.con.execute("SELECT first_seen_ts FROM mints WHERE mint=?", (mint,)).fetchone()
        if not row:
            return None
        t0 = float(row[0])
        target = t0 + float(horizon_sec)
        r = self.con.execute(
            "SELECT mc_usd FROM ticks WHERE mint=? AND ts>=? ORDER BY ts ASC LIMIT 1",
            (mint, target),
        ).fetchone()
        if r:
            return float(r[0])
        # sin tick posterior: desconocido, no imputar
        return None

    def stats(self) -> dict[str, Any]:
        nm = self.con.execute("SELECT COUNT(*) FROM mints").fetchone()[0]
        nt = self.con.execute("SELECT COUNT(*) FROM ticks").fetchone()[0]
        by_st = dict(self.con.execute("SELECT status, COUNT(*) FROM mints GROUP BY status").fetchall())
        cov: dict[str, float] = {}
        mints = [r[0] for r in self.con.execute("SELECT mint FROM mints LIMIT 5000").fetchall()]
        for h in HORIZONS:
            ok = sum(1 for m in mints if self.outcome_at(m, h) is not None)
            cov[f"mc_{h}s"] = round(ok / max(len(mints), 1) * 100.0, 1)
        return {"mints": nm, "ticks": nt, "by_status": by_st, "coverage_pct": cov}


async def poll_loop_forever(tracker: IndependentOutcomeTracker, stop_event=None) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            tracker.poll_once()
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait() if stop_event else asyncio.sleep(POLL_SEC), timeout=POLL_SEC)
        except Exception:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Independent DexScreener outcome tracker.")
    ap.add_argument("--once", action="store_true", help="Un poll batch ahora.")
    ap.add_argument("--stats", action="store_true", help="Muestra cobertura.")
    ap.add_argument("--register", type=str, default="", help="Registra un mint manual.")
    args = ap.parse_args()
    tr = IndependentOutcomeTracker()
    if args.register:
        tr.register_mint(args.register, symbol="MANUAL")
        print(f"registrado {args.register}")
    if args.once:
        n = tr.poll_once()
        print(f"ticks guardados: {n}")
    if args.stats or (not args.once and not args.register):
        print(json.dumps(tr.stats(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
