"""Donde estan los ganadores: SOLO runners (<= 25 min) y las pistas del minuto cero.

No mide los 4 filtros del coach. Mide cada pista por separado, en runners, con
costes reales x2 y quitando las 3 mejores monedas. Una pista solo vale si su
grupo gana dinero y el IC95 de su media no toca el cero.

Uso:
  py -3 scripts/runners_edge.py
  py -3 scripts/runners_edge.py --db data\\research.db --ind data\\independent_outcomes.db
"""
from __future__ import annotations

import argparse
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
MAX_AGE = 25.0
MIN_GROUP = 30


def get(f: dict, key: str) -> float | None:
    v = f.get(key)
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def hour_of(f: dict) -> int | None:
    h = get(f, "hour_madrid_0")
    if h is not None and h >= 0:
        return int(h)
    t0 = get(f, "t0")
    if t0 is None:
        return None
    return int(madrid_hour_and_session(t0)[0])


def session_of(f: dict) -> str:
    s = str(f.get("session_bucket_0") or "").strip()
    if s:
        return s
    t0 = get(f, "t0")
    if t0 is None:
        return "SIN_HORA"
    return madrid_hour_and_session(t0)[1]


# (titulo, columna, grupos). Un grupo es (nombre, funcion que recibe el valor).
CLUES: list[tuple[str, str, list[tuple[str, object]]]] = [
    (
        "velocidad holders 5s",
        "holders_vel_5s",
        [("sin subida", lambda v: v <= 0), ("+1 a +3", lambda v: 1 <= v <= 3), ("+4 o mas", lambda v: v >= 4)],
    ),
    (
        "velocidad holders 30s",
        "holders_vel_30s",
        [("< +5", lambda v: v < 5), ("+5 a +14", lambda v: 5 <= v <= 14), ("+15 o mas", lambda v: v >= 15)],
    ),
    (
        "volumen 5m / MC",
        "vol_mc_ratio_0",
        [
            ("< 0.5x", lambda v: v < 0.5),
            ("0.5 - 1.2x", lambda v: 0.5 <= v < 1.2),
            ("1.2 - 2.5x", lambda v: 1.2 <= v < 2.5),
            (">= 2.5x", lambda v: v >= 2.5),
        ],
    ),
    (
        "volumen 5m ($)",
        "vol_5m_0",
        [
            ("< 5K", lambda v: v < 5000),
            ("5K - 8K", lambda v: 5000 <= v < 8000),
            ("8K - 15K", lambda v: 8000 <= v < 15000),
            (">= 15K", lambda v: v >= 15000),
        ],
    ),
    (
        "net vol (compras - ventas)",
        "net_vol_ratio_0",
        [
            ("<= 0 (vende)", lambda v: v <= 0),
            ("0 - 0.2", lambda v: 0 < v < 0.2),
            ("0.2 - 0.5", lambda v: 0.2 <= v < 0.5),
            (">= 0.5", lambda v: v >= 0.5),
        ],
    ),
    (
        "liquidez ($)",
        "liq_0",
        [
            ("< 5K", lambda v: v < 5000),
            ("5K - 8K", lambda v: 5000 <= v < 8000),
            ("8K - 15K", lambda v: 8000 <= v < 15000),
            (">= 15K", lambda v: v >= 15000),
        ],
    ),
    (
        "holders",
        "holders_0",
        [
            ("< 40", lambda v: v < 40),
            ("40 - 99", lambda v: 40 <= v < 100),
            ("100 - 249", lambda v: 100 <= v < 250),
            (">= 250", lambda v: v >= 250),
        ],
    ),
    (
        "MC entrada ($)",
        "mc_0",
        [
            ("< 8K", lambda v: v < 8000),
            ("8K - 18K", lambda v: 8000 <= v < 18000),
            ("18K - 45K", lambda v: 18000 <= v < 45000),
            (">= 45K", lambda v: v >= 45000),
        ],
    ),
    (
        "bundler wallets (50W)",
        "bundler_wallets_0",
        [("0", lambda v: v <= 0), ("1 - 2", lambda v: 1 <= v <= 2), ("3 o mas", lambda v: v >= 3)],
    ),
    (
        "clusters (50W)",
        "cluster_0",
        [("0", lambda v: v <= 0), ("1 - 2", lambda v: 1 <= v <= 2), ("3 o mas", lambda v: v >= 3)],
    ),
    (
        "fresh wallet ratio (50W)",
        "fresh_wallet_ratio_0",
        [("< 0.15", lambda v: v < 0.15), ("0.15 - 0.35", lambda v: 0.15 <= v < 0.35), (">= 0.35", lambda v: v >= 0.35)],
    ),
    (
        "trapped ratio (50W)",
        "trapped_ratio_0",
        [("< 0.25", lambda v: v < 0.25), ("0.25 - 0.40", lambda v: 0.25 <= v < 0.40), (">= 0.40", lambda v: v >= 0.40)],
    ),
    (
        "organic ratio (50W)",
        "organic_ratio_0",
        [("< 0.20", lambda v: v < 0.20), ("0.20 - 0.45", lambda v: 0.20 <= v < 0.45), (">= 0.45", lambda v: v >= 0.45)],
    ),
    (
        "top10 %",
        "top10_pct_0",
        [("<= 25", lambda v: v <= 25), ("25 - 35", lambda v: 25 < v <= 35), ("> 35", lambda v: v > 35)],
    ),
    (
        "snipers / bundlers %",
        "snipers_pct_0",
        [("<= 2", lambda v: v <= 2), ("2 - 8", lambda v: 2 < v <= 8), ("> 8", lambda v: v > 8)],
    ),
    (
        "estado (caida desde pico)",
        "drawdown_from_peak_0",
        [("en maximo (> -5%)", lambda v: v > -5), ("-5 a -20%", lambda v: -20 <= v <= -5), ("< -20%", lambda v: v < -20)],
    ),
]


def row(tag: str, st: dict) -> str:
    if not st.get("n"):
        return f"  {tag:<20} sin muestra"
    return (
        f"  {tag:<20} N={st['n']:>4} win={st['win_pct']:>5}% "
        f"media={st['mean']:>8}$ mediana={st['median']:>8}$ "
        f"PF={st['pf']:>5} PF_sin_top3={st['pf_sin_top3']:>5} "
        f"IC95=[{st['ic95_lo']}, {st['ic95_hi']}]"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--ind", default=str(DEFAULT_IND))
    args = ap.parse_args()
    db, ind_path = Path(args.db), Path(args.ind)

    if not ind_path.exists() or not db.exists():
        print("Faltan las bases. Arranca el monitor y deja pasar unas horas.")
        return 1
    ind = load_independent(ind_path)
    feats = load_features(db)
    if not ind:
        print("La base de desenlace esta vacia.")
        return 1

    base_pnls: list[float] = []
    rows: list[tuple[float, float, dict]] = []  # (pnl x1, pnl x2, features)
    descartadas = {"sin_serie": 0, "glitch": 0, "edad_desconocida": 0, "no_runner": 0}

    for mint, series in ind.items():
        f = feats.get(mint) or {}
        age = get(f, "age_min_0")
        if age is None or age < 0:
            descartadas["edad_desconocida"] += 1
            continue
        if age > MAX_AGE:
            descartadas["no_runner"] += 1
            continue
        if len(series) < MIN_TICKS or (series[-1][0] - series[0][0]) < MIN_SPAN:
            descartadas["sin_serie"] += 1
            continue
        pts = series_to_pts(series)
        p1 = simulate_pnl(pts, 1.0)
        if p1 is None:
            descartadas["glitch"] += 1
            continue
        p2 = simulate_pnl(pts, 2.0)
        rows.append((p1, p2, f))
        base_pnls.append(p2)

    if not rows:
        print("No hay runners con serie util todavia.")
        return 1

    base = stats_pnl(base_pnls)
    cut = int(len(rows) * 0.6)
    old = stats_pnl([r[1] for r in rows[:cut]])
    new = stats_pnl([r[1] for r in rows[cut:]])
    print("=" * 100)
    print("  RUNNERS (<= 25 min) - PISTAS DE ENTRADA - costes x2")
    print("=" * 100)
    print(f"  monedas con desenlace: {len(ind)}   runners medidos: {len(rows)}")
    print(f"  fuera: no runner={descartadas['no_runner']}  edad desconocida={descartadas['edad_desconocida']}"
          f"  sin serie={descartadas['sin_serie']}  glitch={descartadas['glitch']}")
    print(f"  cada trade arriesga {SIZE:.0f}$\n")
    print("--- BASE (todos los runners) ---")
    print(row("x1", stats_pnl([r[0] for r in rows])))
    print(row("x2 (real)", base))
    print(row("mitad antigua", old))
    print(row("mitad reciente", new))

    ranking: list[tuple[float, str, str, dict]] = []
    for titulo, col, groups in CLUES:
        vals = [get(f, col) for _, _, f in rows]
        con_dato = [v for v in vals if v is not None]
        nz = sum(1 for v in con_dato if v != 0)
        pct_nz = (nz / len(con_dato) * 100.0) if con_dato else 0.0
        print(f"\n--- {titulo} ({col}) --- dato en {len(con_dato)}/{len(rows)}"
              f"  distinto de 0: {pct_nz:.0f}%")
        for nombre, fn in groups:
            sel = [r[1] for r in rows if get(r[2], col) is not None and fn(get(r[2], col))]
            if not sel:
                continue
            st = stats_pnl(sel)
            lift = round(st["mean"] - base["mean"], 2)
            print(row(nombre, st) + f"  lift={lift:+.2f}$")
            if st["n"] >= MIN_GROUP:
                ranking.append((lift, titulo, nombre, st))

    print("\n" + "=" * 100)
    print("  RANKING DE PISTAS (solo N>=%d, ordenado por lift sobre la base)" % MIN_GROUP)
    print("=" * 100)
    for lift, titulo, nombre, st in sorted(ranking, key=lambda x: -x[0])[:15]:
        flag = "PISTA FUERTE" if st["ic95_lo"] > 0 and st["mean"] > base["mean"] else ""
        print(f"  {lift:+8.2f}$  {titulo:<26} {nombre:<20} N={st['n']:>4} "
              f"win={st['win_pct']:>5}% PF={st['pf']:>5} PF3={st['pf_sin_top3']:>5} "
              f"IC95_lo={st['ic95_lo']:>8}  {flag}")

    print("\n" + "=" * 100)
    print("  COMBINACIONES CANDIDATAS (runner + pistas)")
    print("=" * 100)
    combos = [
        (
            "A: <=5m + holders suben + net vol >0",
            lambda f: (get(f, "age_min_0") or 99) <= 5
            and ((get(f, "holders_vel_5s") or 0) >= 2 or (get(f, "holders_vel_30s") or 0) >= 5)
            and (get(f, "net_vol_0") or 0) > 0,
        ),
        (
            "B: A + vol/MC >= 0.5",
            lambda f: (get(f, "age_min_0") or 99) <= 5
            and ((get(f, "holders_vel_5s") or 0) >= 2 or (get(f, "holders_vel_30s") or 0) >= 5)
            and (get(f, "net_vol_0") or 0) > 0
            and (get(f, "vol_mc_ratio_0") or 0) >= 0.5,
        ),
        (
            "C: B + tarde 14-20 Madrid",
            lambda f: (get(f, "age_min_0") or 99) <= 5
            and ((get(f, "holders_vel_5s") or 0) >= 2 or (get(f, "holders_vel_30s") or 0) >= 5)
            and (get(f, "net_vol_0") or 0) > 0
            and (get(f, "vol_mc_ratio_0") or 0) >= 0.5
            and session_of(f) == "TARDE_PRE_USA",
        ),
    ]
    for nombre, fn in combos:
        sel = [r[1] for r in rows if fn(r[2])]
        st = stats_pnl(sel)
        print(row(nombre, st))
        if st.get("n", 0) >= 20:
            sel_x1 = [r[0] for r in rows if fn(r[2])]
            o = stats_pnl(sel[: max(1, int(len(sel) * 0.6))])
            n = stats_pnl(sel[max(1, int(len(sel) * 0.6)):])
            print(f"      veredicto: {verdict(stats_pnl(sel_x1), st, o, n)}")

    print("\n--- Por franja horaria Madrid (runners, x2) ---")
    for franja in ("PRIME_USA_20_05", "TARDE_PRE_USA", "MANANA_EU", "SIN_HORA"):
        sel = [r[1] for r in rows if session_of(r[2]) == franja]
        if sel:
            print(row(franja, stats_pnl(sel)))
    print("\n--- Por hora Madrid (runners, x2) ---")
    for h in range(24):
        sel = [r[1] for r in rows if hour_of(r[2]) == h]
        if len(sel) >= 10:
            st = stats_pnl(sel)
            print(f"  {h:02d}:00  N={st['n']:>4} win={st['win_pct']:>5}% media={st['mean']:>8}$ PF={st['pf']:>5}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
