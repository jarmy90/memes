from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

from bot.research import DEFAULT_RESEARCH_DB, WORKSPACE_DIR, madrid_hour_and_session, madrid_session_from_hour

DEFAULT_CSV_PATH = WORKSPACE_DIR / "data" / "research_export.csv"


def _row_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "n": 0,
            "p30": 0.0,
            "p50": 0.0,
            "p100": 0.0,
            "p_first30": 0.0,
            "avg_pnl": 0.0,
            "tot_pnl": 0.0,
            "avg_mfe": 0.0,
        }
    p30 = sum(1 for r in rows if (r.get("mfe_pct") or 0.0) >= 30.0) / n * 100.0
    p50 = sum(1 for r in rows if (r.get("mfe_pct") or 0.0) >= 50.0) / n * 100.0
    p100 = sum(1 for r in rows if (r.get("mfe_pct") or 0.0) >= 100.0) / n * 100.0
    p_first30 = sum(1 for r in rows if int(r.get("hit_p30_vs_m35") or 0) == 1) / n * 100.0
    pnls = [float(r.get("shadow_pnl_usd") or 0.0) for r in rows]
    mfes = [float(r.get("mfe_pct") or 0.0) for r in rows]
    tot_pnl = sum(pnls)
    return {
        "n": n,
        "p30": round(p30, 1),
        "p50": round(p50, 1),
        "p100": round(p100, 1),
        "p_first30": round(p_first30, 1),
        "avg_pnl": round(tot_pnl / n, 2),
        "tot_pnl": round(tot_pnl, 2),
        "avg_mfe": round(sum(mfes) / n, 1),
    }


def _fmt_bucket_table(title: str, buckets: list[tuple[str, list[dict[str, Any]]]], min_n: int) -> list[str]:
    lines = [f"\n--- {title} ---"]
    lines.append(
        f"{'Rango / Condición':<30} | {'N':>4} | {'MFE>=30%':>8} | {'MFE>=50%':>8} | {'+30/-35':>8} | {'Exp P1 ($)':>10} | {'PnL Tot':>10} | Nota"
    )
    lines.append("-" * 105)
    for label, subset in buckets:
        st = _row_stats(subset)
        note = ""
        if st["n"] == 0:
            note = "SIN DATOS"
        elif st["n"] < min_n:
            note = f"N<{min_n}"
        elif st["n"] < 15:
            note = "MUESTRA BAJA"
        lines.append(
            f"{label:<30} | {st['n']:>4} | {st['p30']:>7.1f}% | {st['p50']:>7.1f}% | {st['p_first30']:>7.1f}% | "
            f"{st['avg_pnl']:>+9.2f}$ | {st['tot_pnl']:>+9.2f}$ | {note}"
        )
    return lines


def export_observations_csv(rows: list[dict[str, Any]], csv_path: Path) -> int:
    """Export SQLite observation rows to CSV."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        csv_path.write_text("", encoding="utf-8")
        return 0
    fieldnames = list(rows[0].keys())
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def _obs_madrid_hour_and_session(r: dict[str, Any]) -> tuple[int, str]:
    hm = r.get("hour_madrid_0")
    if hm is not None and int(hm) >= 0:
        hour = int(hm)
        return hour, madrid_session_from_hour(hour)
    return madrid_hour_and_session(float(r.get("t0") or 0.0))


def _normalize_session_filter(session_filter: str) -> str:
    sf = str(session_filter or "ALL").strip().upper()
    if sf == "PRIME_USA_19H":
        return "PRIME_USA_20_05"
    return sf


def _coin_lifecycle_type(r: dict[str, Any]) -> str:
    age = float(r.get("age_min_0") or 0.0)
    if age <= 5.0:
        return "RUNNER_TEMPRANA"
    if age <= 25.0:
        return "RUNNER_ACTIVA"
    if age <= 360.0:
        return "MEDIA"
    if age <= 1440.0:
        return "COMUNIDAD_HORAS"
    return "ESTABLECIDA_DIAS"


def _is_healthy_50w(r: dict[str, Any]) -> bool:
    return (
        int(r.get("wallets_audited_0") or 0) >= 5
        and float(r.get("organic_ratio_0") or 0.0) >= 0.45
        and float(r.get("fresh_wallet_ratio_0") or 0.0) < 0.35
        and int(r.get("cluster_0") or 0) <= 2
        and int(r.get("zero_buy_0") or 0) <= 1
    )


def _is_unhealthy_50w(r: dict[str, Any]) -> bool:
    return int(r.get("wallets_audited_0") or 0) >= 5 and not _is_healthy_50w(r)


def _analyze_dip_recovery(r: dict[str, Any], pts: list[list[Any]]) -> Optional[dict[str, Any]]:
    """Measure post-dip recovery once a token drops <= -30% from entry MC."""
    if not pts or len(pts) < 3:
        return None
    fill_mc = float(pts[0][1] or 0.0)
    if fill_mc <= 0.0:
        return None
    prev_mc = fill_mc
    for pt in pts[1:]:
        mc_chk = float(pt[1] or 0.0)
        if mc_chk > 0.0:
            if (mc_chk / prev_mc) > 10.0 or (mc_chk / fill_mc) > 40.0:
                return None
            prev_mc = mc_chk
    h0 = int(pts[0][2] or r.get("holders_0") or 0)
    liq0 = float(pts[0][3] or r.get("liq_0") or 0.0)

    dip_idx: Optional[int] = None
    dip_roi = 0.0
    for idx in range(1, len(pts)):
        mc = float(pts[idx][1] or 0.0)
        if mc <= 0.0:
            continue
        roi = (mc / fill_mc - 1.0) * 100.0
        if roi <= -30.0:
            dip_idx = idx
            dip_roi = roi
            break

    if dip_idx is None or dip_idx >= len(pts) - 1:
        return None

    dip_t = float(pts[dip_idx][0] or 0.0)
    h_dip = int(pts[dip_idx][2] or 0)
    liq_dip = float(pts[dip_idx][3] or 0.0)
    holders_held = h0 <= 0 or h_dip <= 0 or h_dip >= h0 * 0.90
    holders_grew = h0 > 0 and h_dip > h0
    liq_held = liq0 <= 0 or liq_dip <= 0 or liq_dip >= liq0 * 0.80
    structure_held = holders_held and liq_held

    post_max_roi = dip_roi
    min_roi_overall = dip_roi
    rec_sec: Optional[float] = None
    for pt in pts[dip_idx + 1:]:
        mc = float(pt[1] or 0.0)
        if mc <= 0.0:
            continue
        roi = (mc / fill_mc - 1.0) * 100.0
        if roi > post_max_roi:
            post_max_roi = roi
        if roi < min_roi_overall:
            min_roi_overall = roi
        if rec_sec is None and roi >= 0.0:
            rec_sec = max(0.0, float(pt[0] or 0.0) - dip_t)

    return {
        "healthy_50w": _is_healthy_50w(r),
        "unhealthy_50w": _is_unhealthy_50w(r),
        "dip_roi": dip_roi,
        "dip_in_30_50": -50.0 <= dip_roi <= -30.0,
        "holders_grew": holders_grew,
        "structure_held": structure_held,
        "post_max_roi": post_max_roi,
        "min_roi_overall": min_roi_overall,
        "recovered_be": post_max_roi >= 0.0,
        "recovered_p30": post_max_roi >= 30.0,
        "recovered_p50": post_max_roi >= 50.0,
        "rec_sec": rec_sec,
    }


def _simulate_trajectory_exit(pts: list[list[Any]], strategy: str) -> Optional[float]:
    """Replay compact 10s (t, mc, h, liq, vol5m) path under different P1 TP/SL rules."""
    if not pts or len(pts) < 2:
        return None
    fill_mc = float(pts[0][1] or 0.0)
    if fill_mc <= 0.0:
        return None
    prev_mc = fill_mc
    for pt in pts[1:]:
        mc_chk = float(pt[1] or 0.0)
        if mc_chk > 0.0:
            if (mc_chk / prev_mc) > 10.0 or (mc_chk / fill_mc) > 40.0:
                return None
            prev_mc = mc_chk

    size = 250.0
    plat_fee = 0.01
    fixed_fee = 1.05
    buy_fee = min(size * plat_fee + fixed_fee, size * 0.5)
    eff_entry = (size - buy_fee) * (1.0 - 0.01)

    rem = 1.0
    realized = 0.0
    taken: set[str] = set()
    h0 = int(pts[0][2] or 0)
    l0 = float(pts[0][3] or 0.0)
    peak_mc = fill_mc
    peak_h = h0
    peak_liq = l0

    def _sell(frac: float, mc_now: float, tag: str) -> None:
        nonlocal rem, realized
        sf = min(rem, max(0.0, frac))
        if sf <= 1e-6:
            return
        mult = mc_now / fill_mc
        gross = eff_entry * sf * mult * (1.0 - 0.015)
        fee = max(0.0, gross * plat_fee + fixed_fee)
        realized += max(0.0, gross - fee) - (size * sf)
        rem = round(max(0.0, rem - sf), 4)
        taken.add(tag)

    profiles: dict[str, dict[str, Any]] = {
        "scalp": {"tps": ((20.0, 0.50, "TP1"), (40.0, 0.50, "TP2")), "trail_arm": 25.0, "trail_drop": 0.12, "sl": -20.0, "be": None, "struct": False, "cond_hold": False},
        "coach25": {"tps": ((35.0, 0.25, "TP1"), (70.0, 0.25, "TP2"), (120.0, 0.25, "TP3")), "trail_arm": 40.0, "trail_drop": 0.18, "sl": -25.0, "be": 5.0, "struct": False, "cond_hold": False},
        "runner": {"tps": ((50.0, 0.25, "TP1"), (100.0, 0.25, "TP2"), (200.0, 0.25, "TP3")), "trail_arm": 60.0, "trail_drop": 0.22, "sl": -25.0, "be": 8.0, "struct": False, "cond_hold": False},
        "coach25_struct": {"tps": ((35.0, 0.25, "TP1"), (70.0, 0.25, "TP2"), (120.0, 0.25, "TP3")), "trail_arm": 40.0, "trail_drop": 0.18, "sl": -25.0, "be": 5.0, "struct": True, "cond_hold": False},
        "hold_sana_50": {"tps": ((35.0, 0.25, "TP1"), (70.0, 0.25, "TP2"), (120.0, 0.25, "TP3")), "trail_arm": 45.0, "trail_drop": 0.20, "sl": -50.0, "be": 5.0, "struct": False, "cond_hold": False},
        "hold_cond_h_liq": {"tps": ((35.0, 0.25, "TP1"), (70.0, 0.25, "TP2"), (120.0, 0.25, "TP3")), "trail_arm": 45.0, "trail_drop": 0.20, "sl": -50.0, "be": 5.0, "struct": False, "cond_hold": True},
        "fixed40": {"tps": ((40.0, 1.00, "TP1"),), "trail_arm": 999.0, "trail_drop": 0.50, "sl": -20.0, "be": None, "struct": False, "cond_hold": False},
    }
    p = profiles[strategy]

    for pt in pts[1:]:
        if rem <= 0.001:
            break
        mc_now = float(pt[1] or 0.0)
        h_now = int(pt[2] or 0)
        l_now = float(pt[3] or 0.0)
        if mc_now <= 0.0:
            continue
        if mc_now > peak_mc:
            peak_mc = mc_now
        if h_now > peak_h:
            peak_h = h_now
        if l_now > peak_liq:
            peak_liq = l_now

        roi = (mc_now / fill_mc - 1.0) * 100.0
        peak_roi = (peak_mc / fill_mc - 1.0) * 100.0

        if p["cond_hold"] and roi <= -22.0:
            h_broken = (h0 > 0 and h_now > 0 and h_now < h0 * 0.90) or (
                peak_h > 0 and h_now > 0 and (peak_h - h_now) / peak_h >= 0.12
            )
            l_broken = (l0 > 0 and l_now > 0 and l_now < l0 * 0.80) or (
                peak_liq > 0 and l_now > 0 and (peak_liq - l_now) / peak_liq >= 0.18
            )
            if h_broken or l_broken:
                _sell(rem, mc_now, "STRUCT_DRAIN")
                break
        if p["struct"] and roi <= -10.0 and peak_h > 0 and peak_liq > 0 and h_now > 0 and l_now > 0:
            hd = (peak_h - h_now) / peak_h
            ld = (peak_liq - l_now) / peak_liq
            if (hd >= 0.08 and ld >= 0.08) or ld >= 0.14:
                _sell(rem, mc_now, "STRUCT")
                break
        if roi <= p["sl"]:
            _sell(rem, mc_now, "SL")
            break
        for tp_r, tp_f, tp_k in p["tps"]:
            if rem > 0.001 and roi >= tp_r and tp_k not in taken:
                _sell(tp_f, mc_now, tp_k)
        if rem > 0.001 and peak_roi >= p["trail_arm"] and mc_now <= peak_mc * (1.0 - p["trail_drop"]):
            _sell(rem, mc_now, "TRAIL")
            break
        if rem > 0.001 and p["be"] is not None and "TP1" in taken and roi <= p["be"]:
            _sell(rem, mc_now, "BE")
            break

    if rem > 0.001:
        last_mc = float(pts[-1][1] or fill_mc)
        mult = last_mc / fill_mc
        gross_m = eff_entry * rem * mult * (1.0 - 0.015)
        fee_m = max(0.0, gross_m * plat_fee + fixed_fee)
        realized += max(0.0, gross_m - fee_m) - (size * rem)
    return round(realized, 2)


def generate_report(
    db_path: Path = DEFAULT_RESEARCH_DB,
    min_sec: float = 60.0,
    min_n: int = 5,
    export_csv: bool = False,
    csv_path: Optional[Path] = None,
    session_filter: str = "ALL",
) -> str:
    """Analyze shadow observations SQLite database and build statistical edge report."""
    if not db_path.exists():
        return f"No existe base de datos en {db_path}. Ejecuta `python -m bot.dashboard --live` para recoger observaciones."

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        all_rows = [dict(r) for r in conn.execute("SELECT * FROM observations ORDER BY t0 DESC").fetchall()]
    finally:
        conn.close()

    if export_csv:
        target_csv = csv_path or DEFAULT_CSV_PATH
        export_observations_csv(all_rows, target_csv)

    if not all_rows:
        return "Base de datos vacía (0 observaciones registradas todavía)."

    norm_session = _normalize_session_filter(session_filter)
    if norm_session and norm_session != "ALL":
        all_rows = [r for r in all_rows if _obs_madrid_hour_and_session(r)[1] == norm_session]
        if not all_rows:
            return f"Sin observaciones registradas para la franja `{norm_session}`."

    unique_coins = len({r["address"] for r in all_rows})
    mature = [r for r in all_rows if (r.get("tracked_sec") or 0.0) >= min_sec and (r.get("ticks_after") or 0) >= 2]
    mature_3m = [r for r in all_rows if (r.get("tracked_sec") or 0.0) >= 180.0 and (r.get("ticks_after") or 0) >= 2]

    out: list[str] = []
    out.append("=" * 105)
    out.append("INFORME DE INVESTIGACIÓN ESTADÍSTICA — MÉTODO TAOUFIK (SHADOW P1)")
    out.append("=" * 105)
    out.append("\n1. RESUMEN DEL DATASET")
    out.append(f"  - DB: {db_path} (Franja: {norm_session})")
    out.append(f"  - Monedas únicas observadas: {unique_coins}")
    out.append(f"  - Observaciones totales (incluye re-testeos/pullbacks): {len(all_rows)}")
    out.append(f"  - Observaciones maduras (>= {min_sec:.0f}s seguimiento): {len(mature)}")
    out.append(f"  - Observaciones >= 3 min (180s): {len(mature_3m)}")

    if not mature:
        out.append(f"\nAún no hay observaciones con >= {min_sec:.0f}s de seguimiento. Deja correr `--live` unos minutos más.")
        return "\n".join(out)

    # 2. Auditoría del Modelo Actual por display_decision_0
    by_dec: dict[str, list[dict[str, Any]]] = {}
    for r in mature:
        dec = str(r.get("display_decision_0") or "DESCONOCIDO")
        by_dec.setdefault(dec, []).append(r)
    dec_buckets = sorted(by_dec.items(), key=lambda kv: len(kv[1]), reverse=True)
    out.extend(_fmt_bucket_table("2. AUDITORÍA DEL MODELO ACTUAL (POR DECISIÓN EN t0)", dec_buckets, min_n))

    # 3. Top Falsos Negativos y Falsos Positivos
    false_negs = [
        r
        for r in mature
        if not str(r.get("display_decision_0") or "").startswith("ENTRAR")
        and (r.get("mfe_pct") or 0.0) >= 50.0
        and (r.get("shadow_pnl_usd") or 0.0) > 0.0
    ]
    false_negs.sort(key=lambda r: float(r.get("mfe_pct") or 0.0), reverse=True)
    out.append(f"\n--- 3A. TOP FALSOS NEGATIVOS (Descartadas/Bloqueadas que hicieron >=+50% | Total: {len(false_negs)}) ---")
    if not false_negs:
        out.append("  (Ninguno registrado con los criterios actuales)")
    for r in false_negs[:8]:
        out.append(
            f"  * {r['symbol']:<10} ({r['display_decision_0']}) | Prob={r['prob_0']:.1f}% B={r['b1_0']:.0f}/{r['b2_0']:.0f}/{r['b3_0']:.0f}/{r['b4_0']:.0f} | "
            f"MC=${r['mc_0']:.0f} Vol/MC={r['vol_mc_ratio_0']:.2f}x Liq=${r['liq_0']:.0f} Bu={r['bundles_pct_0']:.1f}% | "
            f"MFE=+{r['mfe_pct']:.1f}% Shadow=${r['shadow_pnl_usd']:+.2f}"
        )

    false_pos = [
        r
        for r in mature
        if str(r.get("display_decision_0") or "").startswith("ENTRAR")
        and (r.get("shadow_pnl_usd") or 0.0) < 0.0
    ]
    false_pos.sort(key=lambda r: float(r.get("shadow_pnl_usd") or 0.0))
    out.append(f"\n--- 3B. TOP FALSOS POSITIVOS (ENTRAR* con PnL Shadow < $0 | Total: {len(false_pos)}) ---")
    if not false_pos:
        out.append("  (Ninguno registrado con los criterios actuales)")
    for r in false_pos[:8]:
        out.append(
            f"  * {r['symbol']:<10} ({r['display_decision_0']}) | Prob={r['prob_0']:.1f}% B={r['b1_0']:.0f}/{r['b2_0']:.0f}/{r['b3_0']:.0f}/{r['b4_0']:.0f} | "
            f"MC=${r['mc_0']:.0f} Vol/MC={r['vol_mc_ratio_0']:.2f}x Liq=${r['liq_0']:.0f} Sn={r['snipers_pct_0']:.1f}% Bu={r['bundles_pct_0']:.1f}% | "
            f"MAE={r['mae_pct']:.1f}% MFE=+{r['mfe_pct']:.1f}% Shadow=${r['shadow_pnl_usd']:+.2f}"
        )

    # 4. Probabilidad Condicionada por Filtro Individual
    out.append("\n4. PROBABILIDAD CONDICIONADA POR FILTRO INDIVIDUAL (BLOQUES 1, 2 Y 4)")

    def _bucket(title: str, specs: list[tuple[str, Callable[[dict[str, Any]], bool]]]) -> None:
        b = [(lbl, [r for r in mature if pred(r)]) for lbl, pred in specs]
        out.extend(_fmt_bucket_table(title, b, min_n))

    _bucket("B1: Vol5m / MC", [
        ("< 0.5x", lambda r: (r["vol_mc_ratio_0"] or 0.0) < 0.5),
        ("0.5x - 1.2x", lambda r: 0.5 <= (r["vol_mc_ratio_0"] or 0.0) < 1.2),
        ("1.2x - 2.5x", lambda r: 1.2 <= (r["vol_mc_ratio_0"] or 0.0) < 2.5),
        (">= 2.5x", lambda r: (r["vol_mc_ratio_0"] or 0.0) >= 2.5),
    ])
    _bucket("B1: Liquidez ($)", [
        ("< $3,500", lambda r: (r["liq_0"] or 0.0) < 3500.0),
        ("$3,500 - $7,500", lambda r: 3500.0 <= (r["liq_0"] or 0.0) < 7500.0),
        (">= $7,500", lambda r: (r["liq_0"] or 0.0) >= 7500.0),
    ])
    _bucket("B1: Net Vol 5m", [
        ("Negativo (< $0)", lambda r: (r["net_vol_0"] or 0.0) < 0.0),
        ("Positivo (>= $0)", lambda r: (r["net_vol_0"] or 0.0) >= 0.0),
        ("Fuerte (>= +$1,000)", lambda r: (r["net_vol_0"] or 0.0) >= 1000.0),
    ])
    _bucket("B1/B4: MC Entrada", [
        ("< $8K", lambda r: (r["mc_0"] or 0.0) < 8000.0),
        ("$8K - $18K", lambda r: 8000.0 <= (r["mc_0"] or 0.0) < 18000.0),
        ("$18K - $45K", lambda r: 18000.0 <= (r["mc_0"] or 0.0) < 45000.0),
        (">= $45K", lambda r: (r["mc_0"] or 0.0) >= 45000.0),
    ])
    _bucket("Edad / Régimen", [
        ("NEW_RUNNER (<= 5m)", lambda r: r.get("regime_0") == "NEW_RUNNER"),
        ("ACTIVA_MEDIA (5-45m)", lambda r: r.get("regime_0") == "ACTIVA_MEDIA"),
        ("ESTABLECIDA (> 45m)", lambda r: r.get("regime_0") == "ESTABLECIDA"),
    ])
    _bucket("B2/B3: Holders & Pro Ratio", [
        ("Holders < 40", lambda r: (r["holders_0"] or 0) < 40),
        ("Holders 40 - 150", lambda r: 40 <= (r["holders_0"] or 0) < 150),
        ("Holders >= 150", lambda r: (r["holders_0"] or 0) >= 150),
        ("Pro Ratio >= 25%", lambda r: (r["pro_ratio_0"] or 0.0) >= 0.25),
    ])
    _bucket("B2: Top10 / Bundlers / Insiders / Snipers", [
        ("Top10 <= 25%", lambda r: 0.0 < (r["top10_pct_0"] or 0.0) <= 25.0),
        ("Top10 > 30%", lambda r: (r["top10_pct_0"] or 0.0) > 30.0),
        ("Bundlers <= 5%", lambda r: (r["bundles_pct_0"] or 0.0) <= 5.0),
        ("Bundlers > 15%", lambda r: (r["bundles_pct_0"] or 0.0) > 15.0),
        ("Insiders <= 5%", lambda r: (r["insiders_pct_0"] or 0.0) <= 5.0),
        ("Insiders > 12%", lambda r: (r["insiders_pct_0"] or 0.0) > 12.0),
        ("Snipers > Bundlers", lambda r: (r["snipers_pct_0"] or 0.0) > (r["bundles_pct_0"] or 0.0)),
        ("Snipers <= Bundlers", lambda r: (r["snipers_pct_0"] or 0.0) <= (r["bundles_pct_0"] or 0.0)),
    ])
    _bucket("B4: Timing y Drawdown desde Pico", [
        ("En Máximo (dd > -5%)", lambda r: (r["drawdown_from_peak_0"] or 0.0) > -5.0),
        ("Pullback sano (-5% a -20%)", lambda r: -20.0 <= (r["drawdown_from_peak_0"] or 0.0) <= -5.0),
        ("Retroceso profundo (< -20%)", lambda r: (r["drawdown_from_peak_0"] or 0.0) < -20.0),
        ("Tocando Zona Morada (in_lz=1)", lambda r: int(r.get("in_lz_0") or 0) == 1),
    ])

    # 4B. Bloque 3 — 50 Wallets Auditadas
    audited_mature = [r for r in mature if int(r.get("wallets_audited_0") or 0) >= 5]
    out.append(f"\n4B. BLOQUE 3 — 50 WALLETS AUDITADAS (Muestra con >=5 wallets: N={len(audited_mature)})")
    if audited_mature:
        def _bucket_b3(title: str, specs: list[tuple[str, Callable[[dict[str, Any]], bool]]]) -> None:
            b = [(lbl, [r for r in audited_mature if pred(r)]) for lbl, pred in specs]
            out.extend(_fmt_bucket_table(title, b, min_n))

        _bucket_b3("B3: Fresh Wallets % (sobre auditadas)", [
            ("Fresh < 15%", lambda r: (r.get("fresh_wallet_ratio_0") or 0.0) < 0.15),
            ("Fresh 15% - 35%", lambda r: 0.15 <= (r.get("fresh_wallet_ratio_0") or 0.0) < 0.35),
            ("Fresh 35% - 55%", lambda r: 0.35 <= (r.get("fresh_wallet_ratio_0") or 0.0) < 0.55),
            ("Fresh >= 55%", lambda r: (r.get("fresh_wallet_ratio_0") or 0.0) >= 0.55),
        ])
        _bucket_b3("B3: Organic Ratio / CEX / Clusters / Trapped", [
            ("Organic < 20%", lambda r: (r.get("organic_ratio_0") or 0.0) < 0.20),
            ("Organic 20% - 45%", lambda r: 0.20 <= (r.get("organic_ratio_0") or 0.0) < 0.45),
            ("Organic >= 45%", lambda r: (r.get("organic_ratio_0") or 0.0) >= 0.45),
            ("Real CEX = 0", lambda r: int(r.get("real_cex_wallets_0") or 0) == 0),
            ("Real CEX 1 - 2", lambda r: 1 <= int(r.get("real_cex_wallets_0") or 0) <= 2),
            ("Real CEX >= 3", lambda r: int(r.get("real_cex_wallets_0") or 0) >= 3),
            ("Sin clusters ni Bought=$0", lambda r: int(r.get("cluster_0") or 0) == 0 and int(r.get("zero_buy_0") or 0) == 0),
            ("Con clusters o Bought=$0", lambda r: int(r.get("cluster_0") or 0) >= 1 or int(r.get("zero_buy_0") or 0) >= 1),
            ("Trapped < 40%", lambda r: (r.get("trapped_ratio_0") or 0.0) < 0.40),
            ("Trapped 40% - 65%", lambda r: 0.40 <= (r.get("trapped_ratio_0") or 0.0) < 0.65),
            ("Trapped >= 65%", lambda r: (r.get("trapped_ratio_0") or 0.0) >= 0.65),
        ])
    else:
        out.append("  (Aún sin observaciones maduras con 50 wallets auditadas)")

    # 4C. Matriz Timing x Edad (¿Cuándo entrar / Zona de Liquidez?)
    out.append("\n4C. MATRIZ TIMING x EDAD (¿CUÁNDO ENTRAR / ZONA DE LIQUIDEZ?)")
    _bucket("Momento de Entrada x Edad", [
        ("Ultra-temprana (<1m) en máximo", lambda r: (r.get("age_min_0") or 99.0) < 1.0 and (r.get("drawdown_from_peak_0") or 0.0) > -15.0),
        ("Temprana (1-5m) en máximo", lambda r: 1.0 <= (r.get("age_min_0") or 99.0) <= 5.0 and (r.get("drawdown_from_peak_0") or 0.0) > -15.0),
        ("Temprana (1-5m) pullback <=-15%", lambda r: 1.0 <= (r.get("age_min_0") or 99.0) <= 5.0 and (r.get("drawdown_from_peak_0") or 0.0) <= -15.0),
        ("Activa Media (5-45m) en máximo", lambda r: 5.0 < (r.get("age_min_0") or 99.0) <= 45.0 and (r.get("drawdown_from_peak_0") or 0.0) > -15.0),
        ("Media (5-45m) pullback/zona", lambda r: 5.0 < (r.get("age_min_0") or 99.0) <= 45.0 and ((r.get("drawdown_from_peak_0") or 0.0) <= -15.0 or int(r.get("in_lz_0") or 0) == 1)),
        ("Establecida (>45m) pullback/zona", lambda r: (r.get("age_min_0") or 0.0) > 45.0 and ((r.get("drawdown_from_peak_0") or 0.0) <= -15.0 or int(r.get("in_lz_0") or 0) == 1)),
    ])

    # 4D. Velocidad en ráfaga 5s y 30s (Holders / Volumen / Liquidez)
    out.append("\n4D. VELOCIDAD EN RÁFAGA 5s Y 30s (ACELERACIÓN DE HOLDERS Y VOLUMEN)")
    _bucket("Ráfaga 5s (y referencia 30s)", [
        ("Holders +0 / 5s", lambda r: int(r.get("holders_vel_5s") or 0) <= 0),
        ("Holders +1 a +3 / 5s", lambda r: 1 <= int(r.get("holders_vel_5s") or 0) <= 3),
        ("Holders >= +4 / 5s", lambda r: int(r.get("holders_vel_5s") or 0) >= 4),
        ("Vol 5m sube >= +$500 / 5s", lambda r: float(r.get("vol_vel_5s") or 0.0) >= 500.0),
        ("Vol 5m sube >= +$1,500 / 5s", lambda r: float(r.get("vol_vel_5s") or 0.0) >= 1500.0),
        ("Liq sube >= +3% / 5s", lambda r: float(r.get("liq_vel_5s_pct") or 0.0) >= 3.0),
        ("Liq cae <= -3% / 5s", lambda r: float(r.get("liq_vel_5s_pct") or 0.0) <= -3.0),
        ("Holders >= +5 / 30s", lambda r: int(r.get("holders_vel_30s") or 0) >= 5),
    ])

    # 4E. Rendimiento por Franja Horaria (Hora Madrid UTC+1 — 20:00-05:00 Prioritario)
    out.append("\n4E. RENDIMIENTO POR FRANJA HORARIA (HORA MADRID UTC+1 — 20:00-05:00 PRIORITARIO)")
    _bucket("Sesión horaria Madrid", [
        ("Prime CA/USA 20:00-05:00 [PRIOR.]", lambda r: _obs_madrid_hour_and_session(r)[1] == "PRIME_USA_20_05"),
        ("Tarde Pre-USA 14:00-19:59 [Sec.]", lambda r: _obs_madrid_hour_and_session(r)[1] == "TARDE_PRE_USA"),
        ("Mañana EU 05:00-13:59 [Sec.]", lambda r: _obs_madrid_hour_and_session(r)[1] == "MANANA_EU"),
    ])
    hour_order = [20, 21, 22, 23, 0, 1, 2, 3, 4] + list(range(5, 20))
    hour_buckets: list[tuple[str, list[dict[str, Any]]]] = []
    for hr in hour_order:
        sub_h = [r for r in mature if _obs_madrid_hour_and_session(r)[0] == hr]
        if sub_h:
            tag = " [PRIME]" if (hr >= 20 or hr < 5) else ""
            hour_buckets.append((f"{hr:02d}:00-{hr:02d}:59{tag}", sub_h))
    if hour_buckets:
        out.extend(_fmt_bucket_table("Desglose por hora exacta (Madrid)", hour_buckets, min_n))

    # 4F. Perfil por Tipo de Coin (Runner <=25m vs Media 25m-6h vs Comunidad >=6h)
    out.append("\n4F. PERFIL POR TIPO DE COIN (RUNNER <=25m vs MEDIA 25m-6h vs COMUNIDAD >=6h)")
    _bucket("Ciclo de vida de la coin", [
        ("Runner Temprana (<= 5m)", lambda r: _coin_lifecycle_type(r) == "RUNNER_TEMPRANA"),
        ("Runner Activa (5m - 25m)", lambda r: _coin_lifecycle_type(r) == "RUNNER_ACTIVA"),
        ("Media (25m - 6h)", lambda r: _coin_lifecycle_type(r) == "MEDIA"),
        ("Comunidad Horas (6h - 24h)", lambda r: _coin_lifecycle_type(r) == "COMUNIDAD_HORAS"),
        ("Establecida Días (> 24h)", lambda r: _coin_lifecycle_type(r) == "ESTABLECIDA_DIAS"),
    ])

    runners = [r for r in mature if float(r.get("age_min_0") or 999.0) <= 25.0]
    if runners:
        b_run = [(lbl, [r for r in runners if pred(r)]) for lbl, pred in [
            ("Holders suben (+2/5s o +5/30s) + Vol5m>=$5K", lambda r: (int(r.get("holders_vel_5s") or 0) >= 2 or int(r.get("holders_vel_30s") or 0) >= 5) and float(r.get("vol_5m_0") or 0.0) >= 5000.0),
            ("Ráfaga fuerte (H>=+4/5s) + Vol5m>=$8K + Net>0", lambda r: int(r.get("holders_vel_5s") or 0) >= 4 and float(r.get("vol_5m_0") or 0.0) >= 8000.0 and float(r.get("net_vol_0") or 0.0) > 0.0),
            ("Vol5m>=$8K SIN subida de holders", lambda r: float(r.get("vol_5m_0") or 0.0) >= 8000.0 and int(r.get("holders_vel_5s") or 0) <= 0 and int(r.get("holders_vel_30s") or 0) <= 0),
            ("Vol5m<$5K SIN subida de holders", lambda r: float(r.get("vol_5m_0") or 0.0) < 5000.0 and int(r.get("holders_vel_5s") or 0) <= 0 and int(r.get("holders_vel_30s") or 0) <= 0),
            ("Runner SANA (50W) + Holders/Vol activos", lambda r: _is_healthy_50w(r) and (int(r.get("holders_vel_5s") or 0) >= 1 or int(r.get("holders_vel_30s") or 0) >= 3 or float(r.get("vol_5m_0") or 0.0) >= 5000.0)),
            ("Runner en Máximo (dd > -10%)", lambda r: float(r.get("drawdown_from_peak_0") or 0.0) > -10.0),
            ("Runner en Pullback (dd <= -10%)", lambda r: float(r.get("drawdown_from_peak_0") or 0.0) <= -10.0),
        ]]
        out.extend(_fmt_bucket_table("4F.1 RUNNERS (<= 25m) — Aceleración de Holders + Vol 5m", b_run, min_n))

    older = [r for r in mature if float(r.get("age_min_0") or 0.0) > 25.0]
    if older:
        b_old = [(lbl, [r for r in older if pred(r)]) for lbl, pred in [
            ("Comprando arriba (dd > -5% desde pico)", lambda r: float(r.get("drawdown_from_peak_0") or 0.0) > -5.0),
            ("En Soporte / Pullback (dd<=-10% o Zona)", lambda r: float(r.get("drawdown_from_peak_0") or 0.0) <= -10.0 or int(r.get("in_lz_0") or 0) == 1),
            ("Soporte/Pullback + Liq>=$8K + Vol5m>=$1K", lambda r: (float(r.get("drawdown_from_peak_0") or 0.0) <= -10.0 or int(r.get("in_lz_0") or 0) == 1) and float(r.get("liq_0") or 0.0) >= 8000.0 and float(r.get("vol_5m_0") or 0.0) >= 1000.0),
            ("Vol 5m muerto (< $500, riesgo tipo GHOST)", lambda r: float(r.get("vol_5m_0") or 0.0) < 500.0),
            ("Vol 5m vivo (>= $1K) + Net >= $0", lambda r: float(r.get("vol_5m_0") or 0.0) >= 1000.0 and float(r.get("net_vol_0") or 0.0) >= 0.0),
            ("Establecida SANA (50W limpias)", lambda r: _is_healthy_50w(r)),
            ("Establecida NO SANA (clusters/farm tipo GHOST)", lambda r: _is_unhealthy_50w(r)),
            ("Comunidad >=6h + Holders>=500 + Soporte", lambda r: float(r.get("age_min_0") or 0.0) >= 360.0 and int(r.get("holders_0") or 0) >= 500 and (float(r.get("drawdown_from_peak_0") or 0.0) <= -10.0 or int(r.get("in_lz_0") or 0) == 1)),
        ]]
        out.extend(_fmt_bucket_table("4F.2 MEDIAS Y ESTABLECIDAS (> 25m) — Soporte vs Comprar Arriba (tipo LAURA vs GHOST)", b_old, min_n))

    # 5. Hipótesis Combinadas de Taoufik (B1+B2+B4)
    hypotheses: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
        ("H1: Runner joven <=5m + Vol/MC>=1.5 + Dev=0", lambda r: (r["age_min_0"] or 99) <= 5.0 and (r["vol_mc_ratio_0"] or 0) >= 1.5 and (r["dev_pct_0"] or 0) <= 0.1),
        ("H2: H1 + Liq>=$4K + T10<=30% + Bu<=12%", lambda r: (r["age_min_0"] or 99) <= 5.0 and (r["vol_mc_ratio_0"] or 0) >= 1.5 and (r["dev_pct_0"] or 0) <= 0.1 and (r["liq_0"] or 0) >= 4000 and (r["top10_pct_0"] or 0) <= 30.0 and (r["bundles_pct_0"] or 0) <= 12.0),
        ("H3: Entrada temprana MC<$15K + Vol/MC>=1.2 + Net>0", lambda r: (r["mc_0"] or 0) < 15000 and (r["vol_mc_ratio_0"] or 0) >= 1.2 and (r["net_vol_0"] or 0) > 0),
        ("H4: Snipers<=Bundlers + Dev=0 + Vol5m>=$8K", lambda r: (r["snipers_pct_0"] or 0) <= (r["bundles_pct_0"] or 0) and (r["dev_pct_0"] or 0) <= 0.1 and (r["vol_5m_0"] or 0) >= 8000),
        ("H5: Bundlers<=5% + Insiders<=5% + Holders>=50", lambda r: (r["bundles_pct_0"] or 0) <= 5.0 and (r["insiders_pct_0"] or 0) <= 5.0 and (r["holders_0"] or 0) >= 50),
        ("H6: Pro Ratio>=30% + Vol/MC>=1.0 + T10<=28%", lambda r: (r["pro_ratio_0"] or 0) >= 0.30 and (r["vol_mc_ratio_0"] or 0) >= 1.0 and (r["top10_pct_0"] or 0) <= 28.0),
        ("H7: Pullback Zona Morada + Liq>=$6K + Vol5m>=$10K", lambda r: (int(r.get("in_lz_0") or 0) == 1 or (r["drawdown_from_peak_0"] or 0) <= -15.0) and (r["liq_0"] or 0) >= 6000 and (r["vol_5m_0"] or 0) >= 10000),
        ("H8: Multi-app>=3 + Net>0 + T10<=28%", lambda r: (r["app_vol_count_0"] or 0) >= 3 and (r["net_vol_0"] or 0) > 0 and (r["top10_pct_0"] or 0) <= 28.0),
        ("H9: Activa Media (5-45m) + Vol5m>=$15K + Net>0", lambda r: r.get("regime_0") == "ACTIVA_MEDIA" and (r["vol_5m_0"] or 0) >= 15000 and (r["net_vol_0"] or 0) > 0),
        ("H10: Establecida (>45m) + Reactivación Vol5m>=$10K", lambda r: r.get("regime_0") == "ESTABLECIDA" and (r["vol_5m_0"] or 0) >= 10000),
        ("H11: B1>=70 + B2>=65 (sin exigir B3 wallets)", lambda r: (r["b1_0"] or 0) >= 70.0 and (r["b2_0"] or 0) >= 65.0),
        ("H12: Probabilidad Modelo >= 65%", lambda r: (r["prob_0"] or 0) >= 65.0),
    ]
    hyp_scored: list[tuple[float, str, list[dict[str, Any]]]] = []
    for name, pred in hypotheses:
        sub = [r for r in mature if pred(r)]
        st = _row_stats(sub)
        hyp_scored.append((st["avg_pnl"] if st["n"] > 0 else -9999.0, name, sub))
    hyp_scored.sort(key=lambda x: x[0], reverse=True)
    hyp_buckets = [(name, sub) for _, name, sub in hyp_scored]
    out.extend(_fmt_bucket_table("5. EVALUACIÓN DE HIPÓTESIS COMBINADAS (ORDENADAS POR EXPECTATIVA P1)", hyp_buckets, min_n))

    # 6. Backtest Offline de Estrategias de Salida y Stop-Loss (sobre trajectory_json)
    traj_items: list[tuple[dict[str, Any], list[list[Any]]]] = []
    for r in mature:
        tj = str(r.get("trajectory_json") or "").strip()
        if not tj:
            continue
        try:
            pts = json.loads(tj)
            if isinstance(pts, list) and len(pts) >= 2:
                traj_items.append((r, pts))
        except Exception:
            continue

    clean_traj_items = [(r, pts) for r, pts in traj_items if _simulate_trajectory_exit(pts, "coach25") is not None]
    excluded_glitch = len(traj_items) - len(clean_traj_items)
    traj_rows = [pts for _, pts in clean_traj_items]
    healthy_traj_rows = [pts for r, pts in clean_traj_items if _is_healthy_50w(r)]
    runner_traj_rows = [pts for r, pts in clean_traj_items if float(r.get("age_min_0") or 999.0) <= 25.0]
    established_traj_rows = [pts for r, pts in clean_traj_items if float(r.get("age_min_0") or 0.0) > 25.0]
    strat_defs = (
        ("Scalp Rápido (+20% / +40%, SL -20%)", "scalp"),
        ("Coach 25% Parciales (+35/+70/+120, -18%tr)", "coach25"),
        ("Runner Amplio (+50/+100/+200, -22%tr)", "runner"),
        ("Coach 25% + Corte Estructural (H/Liq -8/-14%)", "coach25_struct"),
        ("Aguantar Sana (25% Parciales, SL -50%)", "hold_sana_50"),
        ("Aguantar -50% si H/Liq aguantan (corte -22%)", "hold_cond_h_liq"),
        ("Salida 100% Fija (+40%, SL -20%)", "fixed40"),
    )

    def _fmt_exit_backtest_table(title: str, header_col: str, rows_pts: list[list[list[Any]]]) -> None:
        out.append(f"\n--- {title} ---")
        out.append(f"{header_col:<46} | {'N':>4} | {'WinRate':>7} | {'Exp P1 ($)':>10} | {'PnL Tot ($)':>11}")
        out.append("-" * 92)
        for lbl, key in strat_defs:
            pnls = [p for p in (_simulate_trajectory_exit(pts, key) for pts in rows_pts) if p is not None]
            if not pnls:
                continue
            wr = sum(1 for x in pnls if x > 0) / len(pnls) * 100.0
            tot = sum(pnls)
            out.append(f"{lbl:<46} | {len(pnls):>4} | {wr:>6.1f}% | {tot / len(pnls):>+9.2f}$ | {tot:>+10.2f}$")

    glitch_note = f" | {excluded_glitch} outliers >40x filtrados" if excluded_glitch > 0 else ""
    if traj_rows:
        _fmt_exit_backtest_table(
            f"6. BACKTEST OFFLINE DE SALIDAS Y STOP-LOSS (SOBRE TRAYECTORIAS 10s | N={len(traj_rows)}{glitch_note})",
            "Estrategia de Salida",
            traj_rows,
        )
        if healthy_traj_rows:
            _fmt_exit_backtest_table(
                f"6.1 BACKTEST SOLO EN MONEDAS SANAS (50W LIMPIAS | N={len(healthy_traj_rows)})",
                "Estrategia de Salida (Solo Sanas 50W)",
                healthy_traj_rows,
            )
        if runner_traj_rows:
            _fmt_exit_backtest_table(
                f"6.2 BACKTEST RUNNERS (<= 25m | N={len(runner_traj_rows)})",
                "Estrategia de Salida (Runners <= 25m)",
                runner_traj_rows,
            )
        if established_traj_rows:
            _fmt_exit_backtest_table(
                f"6.3 BACKTEST MEDIAS Y ESTABLECIDAS (> 25m | N={len(established_traj_rows)})",
                "Estrategia de Salida (> 25m)",
                established_traj_rows,
            )
    else:
        out.append(f"\n--- 6. BACKTEST OFFLINE DE SALIDAS Y STOP-LOSS (SOBRE TRAYECTORIAS 10s | N=0{glitch_note}) ---")
        out.append("  (Sin trayectorias 10s acumuladas aún; se graban desde el próximo arranque `--live`)")

    # 6B. El Arte de Aguantar — Recuperación tras caídas -30% a -50%
    dip_analyses = [d for d in (_analyze_dip_recovery(r, pts) for r, pts in traj_items) if d is not None]
    out.append(f"\n--- 6B. EL ARTE DE AGUANTAR — RECUPERACIÓN TRAS CAÍDAS -30% A -50% (N={len(dip_analyses)}) ---")
    if dip_analyses:
        out.append(
            f"{'Escenario de Caída (Dip <= -30%)':<44} | {'N':>4} | {'Recup >=0%':>10} | {'Recup +30%':>10} | {'Recup +50%':>10} | {'Max Post-Dip':>12} | {'T.Recup':>7}"
        )
        out.append("-" * 112)
        dip_groups: tuple[tuple[str, Callable[[dict[str, Any]], bool]], ...] = (
            ("Todos los dips <= -30%", lambda d: True),
            ("Moneda SANA (50W limpias)", lambda d: bool(d["healthy_50w"])),
            ("Moneda NO SANA (50W sucias)", lambda d: bool(d["unhealthy_50w"])),
            ("Dip + Holders/Liq aguantan (H>=-10%, L>=-20%)", lambda d: bool(d["structure_held"])),
            ("Dip + Holders SUBEN durante la caída", lambda d: bool(d["holders_grew"])),
            ("SANA (50W) + Holders/Liq aguantan", lambda d: bool(d["healthy_50w"] and d["structure_held"])),
            ("Dip + Holders/Liq drenan (H<-10% o L<-20%)", lambda d: not bool(d["structure_held"])),
        )
        for lbl, pred in dip_groups:
            sub = [d for d in dip_analyses if pred(d)]
            n_d = len(sub)
            if n_d == 0:
                out.append(f"{lbl:<44} | {0:>4} | {'-':>10} | {'-':>10} | {'-':>10} | {'-':>12} | {'-':>7}")
                continue
            r_be = sum(1 for d in sub if d["recovered_be"]) / n_d * 100.0
            r_p30 = sum(1 for d in sub if d["recovered_p30"]) / n_d * 100.0
            r_p50 = sum(1 for d in sub if d["recovered_p50"]) / n_d * 100.0
            avg_post = sum(float(d["post_max_roi"]) for d in sub) / n_d
            rec_times = [float(d["rec_sec"]) for d in sub if d["rec_sec"] is not None]
            t_rec_str = f"{(sum(rec_times) / len(rec_times)):.0f}s" if rec_times else "-"
            out.append(
                f"{lbl:<44} | {n_d:>4} | {r_be:>9.1f}% | {r_p30:>9.1f}% | {r_p50:>9.1f}% | {avg_post:>+11.1f}% | {t_rec_str:>7}"
            )
    else:
        out.append("  (Sin dips <= -30% con seguimiento posterior todavía en trayectorias)")

    if export_csv:
        target_csv = csv_path or DEFAULT_CSV_PATH
        out.append(f"\nCSV exportado en: {target_csv} ({len(all_rows)} filas)")

    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Statistical Edge & Filter Report from Taoufik Research DB.")
    parser.add_argument("--db", type=Path, default=DEFAULT_RESEARCH_DB, help="Path to SQLite research DB.")
    parser.add_argument("--min-sec", type=float, default=60.0, help="Minimum forward tracking seconds for mature rows.")
    parser.add_argument("--min-n", type=int, default=5, help="Minimum sample size warning threshold.")
    parser.add_argument(
        "--session",
        type=str,
        default="ALL",
        choices=("ALL", "PRIME_USA_20_05", "TARDE_PRE_USA", "MANANA_EU", "PRIME_USA_19H"),
        help="Filter by Madrid session bucket.",
    )
    parser.add_argument("--export-csv", action="store_true", help="Export all observations to data/research_export.csv.")
    args = parser.parse_args()

    print(generate_report(db_path=args.db, min_sec=args.min_sec, min_n=args.min_n, export_csv=args.export_csv, session_filter=args.session))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
