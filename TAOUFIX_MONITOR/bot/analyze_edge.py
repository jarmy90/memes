"""Analisis offline con costes reales + walk-forward + bootstrap.

Lee research.db (observaciones Padre) y, si existe,
data/independent_outcomes.db (desenlace DexScreener independiente).

Reglas (no tocar sin evidencia):
- Simula salida sobre cinta real con latencia 1.5-2s, comision 1%,
  slippage entrada 1% / salida 1.5%, tx fee $1.05 por lado,
  stop se ejecuta en el SIGUIENTE tick (hueco), no en el nivel.
- Repite con costes x2.
- Walk-forward: elige en 60% antiguo, mide en 40% reciente.
- Reporta N, win%, media, mediana, PF, PF sin top3, IC95% bootstrap,
  split por dia y hora.
- Veredicto solo si N>=100, IC95%>0, PF>=1.3, positivo en ambas
  mitades y con costes x2. Si no: SIN EDGE o MUESTRA INSUFICIENTE.
- Prueba mercado sintetico SIN edge (no debe inventar) y CON edge
  plantado (debe detectar).

Uso:
  python -m bot.analyze_edge --db data/research.db
  python -m bot.analyze_edge --self-test
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
import statistics
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DEFAULT_DB = HERE / "data" / "research.db"

SIZE = 250.0
FEE_PCT = 0.01
TX_FEE = 1.05
SLIP_IN = 0.01
SLIP_OUT = 0.015
LAT_SEC = 1.5


def load_rows(db: Path) -> list[dict]:
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM observations ORDER BY t0 ASC").fetchall()]
    finally:
        con.close()


def coverage(rows: list[dict]) -> dict[str, float]:
    out = {}
    for c in ("mc_30s", "mc_1m", "mc_2m", "mc_5m", "mc_10m", "mc_15m", "mc_30m"):
        n = sum(1 for r in rows if r.get(c) is not None)
        out[c] = round(n / max(len(rows), 1) * 100.0, 1)
    return out


def simulate_pnl(pts: list, cost_mult: float = 1.0) -> float | None:
    """pts = [[t, mc, h, liq, vol], ...] desde t0.
    Entrada con latencia: fill = primer tick con t >= t0+LAT_SEC.
    TP 25% en +30/+60/+100, SL -35% hard, trailing -18% si pico>=+35%,
    BE +5% tras TP1. Stop ejecuta en SIGUIENTE tick (hueco)."""
    if not pts or len(pts) < 2:
        return None
    t0 = float(pts[0][0])
    fill = None
    for p in pts:
        if float(p[0]) >= LAT_SEC:
            fill = float(p[1])
            break
    if not fill or fill <= 0:
        return None
    # filtro glitch >40x
    prev = fill
    for p in pts:
        mc = float(p[1] or 0)
        if mc > 0 and (mc / max(prev, 1) > 10 or mc / fill > 40):
            return None
        if mc > 0:
            prev = mc
    fee_pct = FEE_PCT * cost_mult
    tx = TX_FEE * cost_mult
    slip_in = min(0.08, SLIP_IN * cost_mult)
    slip_out = min(0.10, SLIP_OUT * cost_mult)

    buy_fee = min(SIZE * fee_pct + tx, SIZE * 0.5)
    eff = (SIZE - buy_fee) * (1.0 - slip_in)
    rem = 1.0
    real = 0.0
    taken: set[str] = set()
    peak = fill

    def sell(frac: float, mc_now: float, tag: str) -> None:
        nonlocal rem, real
        sf = min(rem, max(0.0, frac))
        if sf <= 1e-6:
            return
        gross = eff * sf * (mc_now / fill) * (1.0 - slip_out)
        fee = gross * fee_pct + tx
        real += max(0.0, gross - fee) - SIZE * sf
        rem = round(max(0.0, rem - sf), 4)
        taken.add(tag)

    # itera con ejecucion en siguiente tick tras senal (hueco)
    pending: tuple[float, str] | None = None
    for i, p in enumerate(pts):
        mc = float(p[1] or 0)
        if mc <= 0:
            continue
        if mc > peak:
            peak = mc
        # ejecuta pendiente del tick anterior al precio actual (hueco real)
        if pending is not None:
            frac, tag = pending
            sell(frac, mc, tag)
            pending = None
            if rem <= 0.001:
                break
            continue
        roi = (mc / fill - 1.0) * 100.0
        peak_roi = (peak / fill - 1.0) * 100.0
        if roi <= -35.0:
            pending = (rem, "SL")
            continue
        for tr, tf, tk in ((30.0, 0.25, "TP1"), (60.0, 0.25, "TP2"), (100.0, 0.25, "TP3")):
            if rem > 0.001 and roi >= tr and tk not in taken:
                pending = (tf, tk)
                break
        if pending is not None:
            continue
        if rem > 0.001 and peak_roi >= 35.0 and mc <= peak * 0.82:
            pending = (rem, "TRAIL")
        elif rem > 0.001 and "TP1" in taken and roi <= 5.0:
            pending = (rem, "BE")
    if rem > 0.001:
        last = float(pts[-1][1] or fill)
        mult = last / fill
        gross = eff * rem * mult * (1.0 - slip_out)
        real += max(0.0, gross - (gross * fee_pct + tx)) - SIZE * rem
    return round(real, 2)


def stats_pnl(pnls: list[float]) -> dict:
    n = len(pnls)
    if n == 0:
        return {"n": 0}
    wins = [x for x in pnls if x > 0]
    gross_w = sum(wins)
    gross_l = -sum(x for x in pnls if x < 0)
    pf = round(gross_w / gross_l, 2) if gross_l > 0 else (round(gross_w, 2) if gross_w > 0 else 0.0)
    s = sorted(pnls, reverse=True)
    no_top3 = s[3:] if n > 3 else []
    w2 = sum(x for x in no_top3 if x > 0)
    l2 = -sum(x for x in no_top3 if x < 0)
    pf_no3 = round(w2 / l2, 2) if l2 > 0 else (round(w2, 2) if w2 > 0 else 0.0)
    # bootstrap IC95% media
    rng = random.Random(7)
    means = []
    for _ in range(1000):
        sample = [rng.choice(pnls) for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    lo = means[int(0.025 * len(means))]
    hi = means[int(0.975 * len(means))]
    return {
        "n": n,
        "win_pct": round(len(wins) / n * 100.0, 1),
        "mean": round(sum(pnls) / n, 2),
        "median": round(statistics.median(pnls), 2),
        "total": round(sum(pnls), 2),
        "pf": pf,
        "pf_sin_top3": pf_no3,
        "ic95_lo": round(lo, 2),
        "ic95_hi": round(hi, 2),
    }


def verdict(st: dict, st_x2: dict, st_old: dict, st_new: dict) -> str:
    if st.get("n", 0) < 100:
        return "MUESTRA INSUFICIENTE (N<100)"
    if not (st["ic95_lo"] > 0):
        return "SIN EDGE (IC95% no > 0)"
    if not (st["pf"] >= 1.3):
        return "SIN EDGE (PF<1.3)"
    if not (st_old.get("mean", 0) > 0 and st_new.get("mean", 0) > 0):
        return "SIN EDGE (no positivo en ambas mitades walk-forward)"
    if not (st_x2.get("mean", 0) > 0 and st_x2.get("ic95_lo", 0) > 0):
        return "SIN EDGE (no aguanta costes x2)"
    return "EDGE CANDIDATO (pasa todos los filtros — seguir a Fase 3 solo con 1-2 sem mas)"


DEFAULT_IND = HERE / "data" / "independent_outcomes.db"


def load_independent(db: Path) -> dict[str, list[tuple[float, float]]]:
    """Serie independiente por moneda: [(ts, mc), ...] de DexScreener."""
    if not db.exists():
        return {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    out: dict[str, list[tuple[float, float]]] = {}
    try:
        for mint, ts, mc in con.execute("SELECT mint, ts, mc_usd FROM ticks ORDER BY mint, ts"):
            if mc and float(mc) > 0:
                out.setdefault(mint, []).append((float(ts), float(mc)))
    finally:
        con.close()
    return out


def load_features(db: Path) -> dict[str, dict]:
    """Primera observacion de cada moneda en Padre (los 4 bloques en t0)."""
    if not db.exists():
        return {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    best: dict[str, dict] = {}
    try:
        for r in con.execute("SELECT * FROM observations ORDER BY t0 ASC"):
            addr = r["address"]
            if addr not in best:
                best[addr] = dict(r)
    finally:
        con.close()
    return best


def series_to_pts(series: list[tuple[float, float]]) -> list:
    t0 = series[0][0]
    return [[t - t0, mc, 0, 0, 0] for t, mc in series]


def run_independent(db_ind: Path, db_res: Path, min_span: float = 240.0) -> int:
    """Edge con seguimiento COMPLETO (DexScreener 60 min), sin cortar en Padre."""
    ind = load_independent(db_ind)
    feats = load_features(db_res)
    if not ind:
        print(f"Sin datos en {db_ind}. Arranca el monitor y deja pasar 1-2 horas.")
        return 1

    items = []
    for mint, series in ind.items():
        if len(series) < 4:
            continue
        span = series[-1][0] - series[0][0]
        if span < min_span:
            continue
        items.append((mint, series))
    items.sort(key=lambda x: x[1][0][0])

    print(f"Monedas con seguimiento util (>=4 ticks y >= {min_span:.0f}s): {len(items)}")
    if not items:
        print("Muestra insuficiente: deja el monitor mas tiempo.")
        return 1

    pnls = [p for _, s in items for p in [simulate_pnl(series_to_pts(s), 1.0)] if p is not None]
    pnls_x2 = [p for _, s in items for p in [simulate_pnl(series_to_pts(s), 2.0)] if p is not None]
    st = stats_pnl(pnls)
    st_x2 = stats_pnl(pnls_x2)

    cut = int(len(items) * 0.6)
    old = [p for _, s in items[:cut] for p in [simulate_pnl(series_to_pts(s), 1.0)] if p is not None]
    new = [p for _, s in items[cut:] for p in [simulate_pnl(series_to_pts(s), 1.0)] if p is not None]
    st_old, st_new = stats_pnl(old), stats_pnl(new)

    print(f"costes x1: {json.dumps(st, ensure_ascii=False)}")
    print(f"costes x2: {json.dumps(st_x2, ensure_ascii=False)}")
    print(f"walk-forward 60% antiguo: {json.dumps(st_old, ensure_ascii=False)}")
    print(f"walk-forward 40% reciente: {json.dumps(st_new, ensure_ascii=False)}")

    joined = sum(1 for m, _ in items if m in feats)
    print(f"Cruce con los 4 bloques de Padre: {joined}/{len(items)} monedas")

    from bot.research import madrid_hour_and_session

    by_day: dict[str, list[float]] = {}
    by_hour: dict[str, list[float]] = {}
    by_session: dict[str, list[float]] = {}
    by_decision: dict[str, list[float]] = {}
    by_age: dict[str, list[float]] = {}
    for (mint, series), p in zip(items, pnls):
        ts0 = series[0][0]
        d = datetime.fromtimestamp(ts0, tz=timezone.utc).strftime("%Y-%m-%d")
        h = datetime.fromtimestamp(ts0, tz=timezone.utc).strftime("%H")
        by_day.setdefault(d, []).append(p)
        by_hour.setdefault(h, []).append(p)
        by_session.setdefault(madrid_hour_and_session(ts0)[1], []).append(p)
        f = feats.get(mint) or {}
        # decision_0 es el veredicto real de los 4 bloques.
        # display_decision_0 lleva el filtro de horario encima; no sirve para investigar.
        dec = str(f.get("decision_0") or f.get("display_decision_0") or "SIN_DATOS_PADRE")
        by_decision.setdefault(dec, []).append(p)
        age = float(f.get("age_min_0") or -1.0)
        if age < 0:
            bucket = "EDAD_DESCONOCIDA"
        elif age <= 5:
            bucket = "RUNNER <= 5m"
        elif age <= 25:
            bucket = "ACTIVA 5-25m"
        elif age <= 360:
            bucket = "MEDIA 25m-6h"
        else:
            bucket = "VIEJA > 6h"
        by_age.setdefault(bucket, []).append(p)

    for d in sorted(by_day):
        s = stats_pnl(by_day[d])
        print(f" dia {d}: N={s['n']} mean={s.get('mean')} PF={s.get('pf')}")

    for h in sorted(by_hour):
        s = stats_pnl(by_hour[h])
        print(f" horaUTC {h}: N={s['n']} mean={s.get('mean')} PF={s.get('pf')}")

    print("\n--- Por FRANJA HORARIA (se capturan todas, se miden por separado) ---")
    order = ("PRIME_USA_20_05", "TARDE_PRE_USA", "MANANA_EU")
    for bucket in order + tuple(b for b in by_session if b not in order):
        vals = by_session.get(bucket)
        if not vals:
            continue
        s = stats_pnl(vals)
        note = "  <- hora buena USA" if bucket == "PRIME_USA_20_05" else ""
        print(
            f" {bucket:<18} N={s['n']:>4} win={s.get('win_pct')}% mean={s.get('mean')} "
            f"PF={s.get('pf')} IC95=[{s.get('ic95_lo')},{s.get('ic95_hi')}]{note}"
        )

    print("\n--- Por decision de los 4 filtros (en t0 de Padre) ---")
    for dec, vals in sorted(by_decision.items(), key=lambda kv: -len(kv[1])):
        s = stats_pnl(vals)
        print(f" {dec:<26} N={s['n']:>4} win={s.get('win_pct')}% mean={s.get('mean')} PF={s.get('pf')}")

    print("\n--- Por edad de la moneda cuando Padre la vio ---")
    for bucket, vals in sorted(by_age.items(), key=lambda kv: -len(kv[1])):
        s = stats_pnl(vals)
        print(f" {bucket:<22} N={s['n']:>4} win={s.get('win_pct')}% mean={s.get('mean')} PF={s.get('pf')}")

    print("\nVEREDICTO (seguimiento independiente):", verdict(st, st_x2, st_old, st_new))
    return 0


def self_test_independent() -> str:
    """Comprueba que el simulador no inventa edge ni pierde el plantado."""
    rng = random.Random(11)

    def series(drift: float) -> list:
        mc = 10000.0
        pts = [(0.0, mc)]
        for i in range(24):
            mc = max(50.0, mc * (1.0 + drift + rng.gauss(0.0, 0.08)))
            pts.append(((i + 1) * 25.0, mc))
        return pts

    sin = [series(-0.012) for _ in range(60)]
    con = [series(0.030) for _ in range(60)]
    p_sin = [p for s in sin for p in [simulate_pnl(series_to_pts(s), 1.0)] if p is not None]
    p_con = [p for s in con for p in [simulate_pnl(series_to_pts(s), 1.0)] if p is not None]
    s1, s2 = stats_pnl(p_sin), stats_pnl(p_con)
    ok1 = s1.get("mean", 0) <= 0 or s1.get("ic95_hi", 0) <= 0
    ok2 = s2.get("mean", 0) > 0 and s2.get("ic95_lo", 0) > 0
    return (
        f"indep sin-edge: mean={s1.get('mean')} PF={s1.get('pf')} -> {'OK no inventa' if ok1 else 'FALLO'}"
        f" | indep con-edge: mean={s2.get('mean')} PF={s2.get('pf')} -> {'OK detecta' if ok2 else 'FALLO'}"
    )


def self_test() -> str:
    rng = random.Random(1)
    # sin edge: media 0 menos costes -> debe dar SIN EDGE
    no_edge = [rng.gauss(-2.0, 25.0) for _ in range(400)]
    st = stats_pnl(no_edge)
    ok_no = verdict(st, stats_pnl([x * 1.0 - 1.5 for x in no_edge]), stats_pnl(no_edge[:240]), stats_pnl(no_edge[240:])).startswith("SIN EDGE") or st["n"] < 100 or st["pf"] < 1.3
    # con edge plantado: media +12 -> debe dar EDGE
    edge = [rng.gauss(12.0, 25.0) for _ in range(400)]
    st2 = stats_pnl(edge)
    v2 = verdict(st2, stats_pnl([x - 4.0 for x in edge]), stats_pnl(edge[:240]), stats_pnl(edge[240:]))
    return f"self-test sin-edge: PF={st['pf']} IC=[{st['ic95_lo']},{st['ic95_hi']}] -> {'OK no inventa' if ok_no else 'FALLO'} | con-edge: PF={st2['pf']} IC=[{st2['ic95_lo']},{st2['ic95_hi']}] veredicto={v2}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Analisis edge con costes reales.")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--independent-db", type=Path, default=DEFAULT_IND)
    ap.add_argument("--independent", action="store_true", help="Edge con seguimiento DexScreener completo.")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        print(self_test())
        print(self_test_independent())
        return 0
    if args.independent:
        return run_independent(args.independent_db, args.db)
    rows = load_rows(args.db)
    if not rows:
        print("DB vacia.")
        return 0
    cov = coverage(rows)
    print(f"N obs={len(rows)} monedas={len({r['address'] for r in rows})}")
    print(f"cobertura Padre: {json.dumps(cov)}")
    biased = cov.get("mc_15m", 0) < 50.0 or cov.get("mc_30m", 0) < 20.0
    if biased:
        print("AVISO SESGO SUPERVIVENCIA: mc_15m<50% o mc_30m<20% -> el PF con estos datos es FALSO.")
        print("Usa data/independent_outcomes.db (DexScreener 60 min) y vuelve a correr tras 3+ dias.")
    # trayectorias con >=60 s
    items = []
    for r in rows:
        try:
            pts = json.loads(str(r.get("trajectory_json") or ""))
        except Exception:
            continue
        if isinstance(pts, list) and len(pts) >= 2 and float(r.get("tracked_sec") or 0) >= 60:
            items.append((r, pts))
    print(f"trayectorias >=60s: {len(items)}")
    pnls = [p for _, pts in items for p in [simulate_pnl(pts, 1.0)] if p is not None]
    pnls_x2 = [p for _, pts in items for p in [simulate_pnl(pts, 2.0)] if p is not None]
    st = stats_pnl(pnls)
    st_x2 = stats_pnl(pnls_x2)
    # walk-forward por tiempo
    items_sorted = sorted(items, key=lambda x: float(x[0].get("t0") or 0))
    cut = int(len(items_sorted) * 0.6)
    old = [simulate_pnl(pts, 1.0) for _, pts in items_sorted[:cut]]
    new = [simulate_pnl(pts, 1.0) for _, pts in items_sorted[cut:]]
    old = [x for x in old if x is not None]
    new = [x for x in new if x is not None]
    st_old, st_new = stats_pnl(old), stats_pnl(new)
    print(f"costes x1: {json.dumps(st, ensure_ascii=False)}")
    print(f"costes x2: {json.dumps(st_x2, ensure_ascii=False)}")
    print(f"walk-forward 60% antiguo: {json.dumps(st_old, ensure_ascii=False)}")
    print(f"walk-forward 40% reciente: {json.dumps(st_new, ensure_ascii=False)}")
    # split dia/hora Madrid
    by_day: dict[str, list[float]] = {}
    by_hour: dict[str, list[float]] = {}
    for (r, pts), p in zip(items, pnls):
        d = datetime.fromtimestamp(float(r.get("t0") or 0), tz=timezone.utc).strftime("%Y-%m-%d")
        h = datetime.fromtimestamp(float(r.get("t0") or 0), tz=timezone.utc).strftime("%H")
        by_day.setdefault(d, []).append(p)
        by_hour.setdefault(h, []).append(p)
    for d in sorted(by_day):
        s = stats_pnl(by_day[d])
        print(f" dia {d}: N={s['n']} mean={s.get('mean')} PF={s.get('pf')}")
    for h in sorted(by_hour):
        s = stats_pnl(by_hour[h])
        print(f" horaUTC {h}: N={s['n']} mean={s.get('mean')} PF={s.get('pf')}")
    print("VEREDICTO:", verdict(st, st_x2, st_old, st_new))
    if biased:
        print("VEREDICTO FINAL: NO VALIDO — corrige captura independiente antes de decidir.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
