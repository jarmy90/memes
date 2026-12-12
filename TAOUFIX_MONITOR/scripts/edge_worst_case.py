"""Edge en el PEOR CASO: las monedas sin desenlace cuentan como perdida total.

El edge normal solo mide las monedas que DexScreener consiguio seguir. Si las
que faltan son las que mueren en segundos, el edge real es mas bajo que el
medido. Este script las cuenta como -100% (pierdes la posicion entera) y
vuelve a medir. Si el edge sobrevive a esto, es real.

Uso:
  py -3 scripts/edge_worst_case.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.analyze_edge import (  # noqa: E402
    DEFAULT_DB,
    DEFAULT_IND,
    SIZE,
    load_features,
    load_independent,
    series_to_pts,
    simulate_pnl,
    stats_pnl,
    verdict,
)
from bot.research import madrid_hour_and_session  # noqa: E402

MIN_TICKS = 4
MIN_SPAN = 240.0


def registered_mints(db: Path) -> list[str]:
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
    try:
        return [r[0] for r in con.execute("SELECT mint FROM mints ORDER BY mint")]
    finally:
        con.close()


def age_bucket(age: float) -> str:
    if age < 0:
        return "EDAD_DESCONOCIDA"
    if age <= 5:
        return "RUNNER <= 5m"
    if age <= 25:
        return "ACTIVA 5-25m"
    if age <= 360:
        return "MEDIA 25m-6h"
    return "VIEJA > 6h"


def line(tag: str, vals: list[float]) -> str:
    s = stats_pnl(vals)
    if not s.get("n"):
        return f"  {tag:<26} sin muestra"
    return (
        f"  {tag:<26} N={s['n']:>4} win={s.get('win_pct')}% "
        f"mean={s.get('mean')} mediana={s.get('median')} PF={s.get('pf')} "
        f"PF_sin_top3={s.get('pf_sin_top3')} IC95=[{s.get('ic95_lo')},{s.get('ic95_hi')}]"
    )


def main() -> int:
    if not DEFAULT_IND.exists():
        print(f"No existe {DEFAULT_IND}. Arranca el monitor.")
        return 1
    ind = load_independent(DEFAULT_IND)
    feats = load_features(DEFAULT_DB)
    mints = registered_mints(DEFAULT_IND)
    if not mints:
        print("La base de desenlace esta vacia.")
        return 1

    # Por moneda: PnL real, o -SIZE si no hay serie con la que etiquetar.
    rows = []  # (mint, pnl_real|None, peor_caso, bucket_edad, franja)
    sin_serie = 0
    glitch = 0
    for mint in mints:
        series = ind.get(mint) or []
        p = None
        usable = len(series) >= MIN_TICKS and (series[-1][0] - series[0][0]) >= MIN_SPAN
        if usable:
            p = simulate_pnl(series_to_pts(series), 1.0)
            if p is None:
                glitch += 1
        else:
            sin_serie += 1
        f = feats.get(mint) or {}
        age = float(f.get("age_min_0") or -1.0)
        franja = madrid_hour_and_session(float(series[0][0]))[1] if series else "SIN_HORA"
        rows.append((p if p is not None else -SIZE, p, age_bucket(age), franja))

    real = [r[0] for r in rows if r[1] is not None]
    peor = [r[0] for r in rows]
    print("=" * 70)
    print("  EDGE EN EL PEOR CASO (sin desenlace = -100%)")
    print("=" * 70)
    print(f"  monedas registradas: {len(rows)}")
    print(f"  con serie util: {len(real)}   sin serie o corta: {sin_serie}   glitch descartado: {glitch}")
    print(f"  cada moneda sin serie cuenta como {-SIZE:.0f}$ de perdida\n")

    print("--- TODAS LAS MONEDAS ---")
    print(line("solo con datos", real))
    print(line("peor caso x1", peor))
    peor_x2 = [p - SIZE * 0.05 for p in peor]  # costes x2 sobre el nominal
    print(line("peor caso x2", peor_x2))

    cut = int(len(peor) * 0.6)
    print("\n--- POR EDAD (peor caso) ---")
    for bucket in ("RUNNER <= 5m", "ACTIVA 5-25m", "MEDIA 25m-6h", "VIEJA > 6h", "EDAD_DESCONOCIDA"):
        vals = [r[0] for r in rows if r[2] == bucket]
        if vals:
            print(line(bucket, vals))

    print("\n--- POR FRANJA (peor caso) ---")
    for franja in ("PRIME_USA_20_05", "TARDE_PRE_USA", "MANANA_EU", "SIN_HORA"):
        vals = [r[0] for r in rows if r[3] == franja]
        if vals:
            print(line(franja, vals))

    print("\n--- SOLO RUNNERS (<= 25m, peor caso) ---")
    run = [r[0] for r in rows if r[2] in ("RUNNER <= 5m", "ACTIVA 5-25m")]
    run_x2 = [p - SIZE * 0.05 for p in run]
    print(line("runner peor x1", run))
    print(line("runner peor x2", run_x2))
    pr = run[:cut] if run else []
    pn = run[cut:]
    st_r, st_rx2 = stats_pnl(run), stats_pnl(run_x2)
    print(f"\n  VEREDICTO runners: {verdict(st_r, st_rx2, stats_pnl(pr), stats_pnl(pn))}")
    print("  (N>=100, IC95>0, PF>=1.3, positivo en las dos mitades, aguanta x2)")

    print("\n--- Resumen ---")
    print(json.dumps({"monedas": len(rows), "con_datos": len(real), "sin_datos": sin_serie},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
