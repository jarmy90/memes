"""Auditoria de calidad de datos: cobertura Padre + desenlace independiente.

Uso: py -3 scripts/audit_data.py
"""
from __future__ import annotations

import sqlite3
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "data" / "research.db"
IND = ROOT / "data" / "independent_outcomes.db"


def q(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[tuple]:
    return con.execute(sql, args).fetchall()


def one(con: sqlite3.Connection, sql: str, args: tuple = ()) -> object:
    r = con.execute(sql, args).fetchone()
    return r[0] if r else None


def audit_research() -> dict:
    print("\n=== 1. BASE PADRE (research.db) ===")
    if not RES.exists():
        print("  NO EXISTE. El monitor no ha corrido con --live.")
        return {}
    con = sqlite3.connect(f"file:{RES}?mode=ro", uri=True, timeout=10)
    rows = one(con, "SELECT COUNT(*) FROM observations")
    coins = one(con, "SELECT COUNT(DISTINCT address) FROM observations")
    print(f"  Observaciones: {rows}   Monedas distintas: {coins}")
    if not rows:
        con.close()
        return {}
    last = one(con, "SELECT MAX(last_ts) FROM observations")
    print(f"  Ultimo dato (epoch): {last}")
    cov = {}
    for c in ("mc_30s", "mc_1m", "mc_2m", "mc_5m", "mc_10m", "mc_15m", "mc_30m"):
        n = one(con, f"SELECT COUNT(*) FROM observations WHERE {c} IS NOT NULL")
        cov[c] = round(n / rows * 100.0, 1)
    print(f"  Cobertura Padre: {cov}")
    audited = one(con, "SELECT COUNT(*) FROM observations WHERE wallets_audited_0 >= 5")
    print(f"  Con 50 wallets auditadas: {audited} ({round(audited / rows * 100.0, 1)}%)")
    traj = one(con, "SELECT COUNT(*) FROM observations WHERE length(trajectory_json) > 10")
    print(f"  Con trayectoria guardada: {traj} ({round(traj / rows * 100.0, 1)}%)")
    decs = q(con, "SELECT display_decision_0, COUNT(*) FROM observations GROUP BY 1 ORDER BY 2 DESC LIMIT 6")
    print(f"  Decisiones mas comunes: {decs}")

    # Cobertura del Bloque 3 sobre las monedas que pasan los filtros base
    cut = one(con, "SELECT MAX(t0) FROM observations") - 7200.0
    base = (
        "FROM observations WHERE t0>=? AND mc_0>=5000 AND vol_5m_0>=5000 AND liq_0>=2000"
    )
    tot = one(con, "SELECT COUNT(DISTINCT address) " + base, (cut,)) or 0
    aud = one(
        con, "SELECT COUNT(DISTINCT address) " + base + " AND wallets_audited_0>=5", (cut,)
    ) or 0
    pct = round(aud / max(tot, 1) * 100.0, 1)
    print("\n  Por franja horaria (se guardan todas las franjas):")
    for s, n, a in q(
        con,
        """SELECT session_bucket_0, COUNT(DISTINCT address),
                  COUNT(DISTINCT CASE WHEN wallets_audited_0>=5 THEN address END)
           FROM observations WHERE t0>=? GROUP BY 1 ORDER BY 2 DESC""",
        (cut,),
    ):
        print(f"    {s:<18} monedas={n:<5} con50W={a}")

    print(f"\n  Bloque 3 sobre tus filtros (MC 5K / Vol5m 5K / Liq 2K), ultimas 2h:")
    print(f"    monedas que pasan: {tot}")
    print(f"    con 50 wallets auditadas: {aud} ({pct}%)")
    if tot and pct < 85.0:
        print(f"    AVISO: {tot - aud} monedas sin auditoria de wallets. Sube la prioridad de auditoria.")
    con.close()
    return {"rows": rows, "coins": coins, "cov": cov, "base_audit_pct": pct}


def audit_independent() -> dict:
    print("\n=== 2. DESENLACE INDEPENDIENTE (independent_outcomes.db) ===")
    if not IND.exists():
        print("  NO EXISTE. El poller DexScreener no ha corrido.")
        return {}
    con = sqlite3.connect(f"file:{IND}?mode=ro", uri=True, timeout=10)
    mints = one(con, "SELECT COUNT(*) FROM mints")
    ticks = one(con, "SELECT COUNT(*) FROM ticks")
    print(f"  Monedas registradas: {mints}   Ticks: {ticks}")
    if not mints:
        con.close()
        return {}

    per = [r[0] for r in q(con, "SELECT COUNT(*) FROM ticks GROUP BY mint")]
    zero = mints - len(per)
    with_ticks = len(per)
    print(f"  Monedas con >=1 tick: {with_ticks}   con 0 ticks: {zero} "
          f"({round(zero / mints * 100.0, 1)}% sin indexar todavia)")
    if per:
        print(f"  Ticks por moneda: min={min(per)} mediana={statistics.median(per)} max={max(per)}")

    gaps = []
    for (m,) in q(con, "SELECT DISTINCT mint FROM ticks"):
        ts = [r[0] for r in q(con, "SELECT ts FROM ticks WHERE mint=? ORDER BY ts", (m,))]
        for a, b in zip(ts, ts[1:]):
            gaps.append(b - a)
    if gaps:
        gaps.sort()
        print(f"  Intervalo entre ticks: mediana={statistics.median(gaps):.1f}s  "
              f"p90={gaps[int(len(gaps) * 0.9)]:.1f}s  max={max(gaps):.1f}s")

    span = q(con, "SELECT MIN(first_seen_ts), MAX(ts) FROM mints, ticks")
    print(f"  Ventana observada: {round((float(span[0][1]) - float(span[0][0])) / 60.0, 1)} min")

    horizons = (30, 60, 120, 300, 600, 900, 1800, 3600)
    cov = {}
    for h in horizons:
        n = one(
            con,
            "SELECT COUNT(*) FROM mints m WHERE EXISTS ("
            "SELECT 1 FROM ticks t WHERE t.mint=m.mint AND t.ts>=m.first_seen_ts+?)",
            (h,),
        )
        cov[f"mc_{h}s"] = round(n / mints * 100.0, 1)
    print(f"  Cobertura independiente: {cov}")
    con.close()
    return {"mints": mints, "ticks": ticks, "zero": zero, "cov": cov}


def audit_overlap(r: dict, i: dict) -> None:
    print("\n=== 3. CRUCE PADRE <-> DESENLACE (solo desde que hay desenlace) ===")
    if not (RES.exists() and IND.exists() and r and i):
        print("  Faltan datos para cruzar.")
        return
    cr = sqlite3.connect(f"file:{RES}?mode=ro", uri=True, timeout=10)
    ci = sqlite3.connect(f"file:{IND}?mode=ro", uri=True, timeout=10)
    start = ci.execute("SELECT MIN(first_seen_ts) FROM mints").fetchone()[0]
    if start is None:
        print("  Desenlace vacio.")
        cr.close()
        ci.close()
        return
    padre = {
        x[0]
        for x in cr.execute(
            "SELECT DISTINCT address FROM observations WHERE t0 >= ?", (float(start) - 60.0,)
        ).fetchall()
    }
    indep = {x[0] for x in ci.execute("SELECT mint FROM mints").fetchall()}
    both = padre & indep
    print(f"  Desde el inicio del desenlace -> Padre vio {len(padre)} monedas.")
    print(f"  En desenlace: {len(indep)}   En los dos: {len(both)}")
    ratio = len(both) / max(len(padre), 1) * 100.0
    print(f"  Cobertura del desenlace sobre lo nuevo de Padre: {round(ratio, 1)}%")
    if ratio < 95.0:
        print(f"  AVISO: {len(padre) - len(both)} monedas nuevas de Padre sin registrar en el desenlace.")
    cr.close()
    ci.close()


def audit_dropped() -> None:
    """Comprueba que las monedas que mueren siguen teniendo seguimiento."""
    if not IND.exists():
        return
    print("\n=== 3B. MONEDAS QUE MUEREN (la prueba del sesgo) ===")
    con = sqlite3.connect(f"file:{IND}?mode=ro", uri=True, timeout=10)
    rows = con.execute(
        """SELECT m.mint, m.first_mc, MAX(t.mc_usd), MIN(t.mc_usd), COUNT(t.mc_usd),
                  (SELECT mc_usd FROM ticks x WHERE x.mint=m.mint ORDER BY x.ts DESC LIMIT 1)
           FROM mints m JOIN ticks t ON t.mint=m.mint
           GROUP BY m.mint HAVING COUNT(t.mc_usd) >= 3"""
    ).fetchall()
    if not rows:
        print("  Aun no hay monedas con 3+ ticks.")
        con.close()
        return
    muertas = [r for r in rows if r[5] and r[5] <= r[2] * 0.5]
    print(f"  Monedas con 3+ ticks: {len(rows)}")
    print(f"  Cayeron -50% o mas desde su maximo: {len(muertas)}")
    for mint, first_mc, hi, lo, n, last in muertas[:5]:
        print(f"    {mint[:8]}.. max=${hi:,.0f} ultimo=${last:,.0f} ({round((last / hi - 1) * 100)}%) ticks={n}")
    if muertas:
        print("  OK: las monedas que se caen SIGUEN con datos. No hay corte en el ultimo dato de Padre.")
    con.close()


def main() -> int:
    print("=" * 70)
    print("  AUDITORIA DE DATOS - TAOUFIX MONITOR")
    print("=" * 70)
    r = audit_research()
    i = audit_independent()
    audit_overlap(r, i)
    audit_dropped()

    print("\n=== 4. QUE FALTA PARA CALCULAR EDGE ===")
    if r and i:
        cov5 = i["cov"].get("mc_300s", 0)
        cov30 = i["cov"].get("mc_1800s", 0)
        if cov5 < 50 and i["mints"] < 300:
            print("  - Pocas horas de captura. La cobertura a 5/30 min sube sola con el tiempo.")
        print("  - Necesitas N>=100 monedas con desenlace completo a 30-60 min.")
        print("  - Necesitas 3+ dias en hora USA para tener muestras por dia y por hora.")
    else:
        print("  - Falta arrancar el monitor y dejarlo correr.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
