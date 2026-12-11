from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from bot.models import EvaluationResult, TokenSnapshot
from bot.research import madrid_hour_and_session


@dataclass
class V2Decision:
    """Research-validated causal entry decision for Bot Decisor v2."""

    should_enter: bool
    profile: str
    reason: str
    session_bucket: str


def evaluate_v2_entry(
    snapshot: TokenSnapshot,
    result: EvaluationResult,
    now_ts: Optional[float] = None,
    prime_hours_only: bool = False,
) -> V2Decision:
    """Evaluate TokenSnapshot + EvaluationResult against the 3 OOS-validated v2 setups."""
    ts = now_ts if now_ts is not None else (snapshot.timestamp or time.time())
    _, session_bucket = madrid_hour_and_session(ts)

    if result.hard_vetoes:
        return V2Decision(False, "VETO_FISICO", "; ".join(result.hard_vetoes[:2]), session_bucket)

    card = snapshot.card
    sec = snapshot.security
    mc = float(card.market_cap_usd)
    if mc <= 0.0:
        return V2Decision(False, "DESCARTAR", "MC no verificada", session_bucket)
    if not card.age_verified and card.age_minutes < 1.0:
        # Normal en monedas recien vistas: la fecha llega en el siguiente dato.
        return V2Decision(
            False, "DESCARTAR", "Edad aun no verificada (se resuelve en ~1 min)", session_bucket
        )
    # Si la fecha no llega, `age_minutes` es el tiempo desde que la vimos nacer.
    # Es un minimo, no una edad exacta: sirve para la Formula A (no usa edad) y
    # no sirve para la Formula B (exige <=5 min de verdad). Antes una moneda con
    # 47 wallets y 3 minutos se quedaba parada para siempre en este aviso.
    age_exact = bool(card.age_verified)

    wa = result.wallet_audit or {}
    total_audited = int(wa.get("total_audited", 0) or 0)
    clusters = int(wa.get("cluster_wallets", 0) or 0)
    fresh_wallets = int(wa.get("fresh_wallets", 0) or 0)
    fresh_ratio = (fresh_wallets / total_audited) if total_audited > 0 else 0.0
    trapped_ratio = float(wa.get("trapped_ratio", 0.0) or 0.0)
    suspicious_ratio = float(wa.get("suspicious_ratio", 0.0) or 0.0)

    if total_audited >= 5 and trapped_ratio >= 0.40:
        return V2Decision(
            False,
            "VETO_TRAPPED_40",
            f"Trapped {trapped_ratio * 100:.0f}% >= 40%",
            session_bucket,
        )

    if prime_hours_only and session_bucket != "PRIME_USA_20_05":
        return V2Decision(
            False,
            "FUERA_HORARIO_PRIME",
            f"Franja {session_bucket} (esperando 20:00-05:00)",
            session_bucket,
        )

    liq = float(sec.liquidity_usd)
    holders = int(card.holders)
    snipers_count = int(card.snipers_count)
    fresh_buys = int(sec.fresh_buys)
    fresh_buys_ratio = (fresh_buys / holders) if holders > 0 else 0.0
    # Regla del dossier F2: se rechaza por Fresh Holding, no por compras sueltas.
    # Antes se comparaba "fresh buys" con "holders": con monedas viejas daba
    # 400% y vetaba siempre. Las compras no se cuentan igual que los holders.
    fresh_holding_pct = float(getattr(sec, "fresh_holding_pct", 0.0) or 0.0)

    if liq < 4500.0:
        return V2Decision(False, "VETO_LIQUIDEZ", f"Liquidez baja ${liq:.0f} < $4.5K", session_bucket)
    if holders < 35:
        return V2Decision(False, "DESCARTAR", f"Pocos holders ({holders} < 35)", session_bucket)
    if snipers_count > 20:
        return V2Decision(False, "VETO_SNIPERS", f"Demasiados snipers ({snipers_count} > 20)", session_bucket)
    # F2 del dossier: rechazar si Fresh Holding > 15-20%. Se usa 20% (el limite
    # alto) para no vetar de mas. La compra suelta de wallets fresh no veta:
    # el dossier la trata como aviso suave que pesa en el Bloque 3.
    if fresh_holding_pct > 20.0:
        return V2Decision(
            False,
            "VETO_FRESH_HOLDING",
            f"Fresh holding {fresh_holding_pct:.0f}% > 20%",
            session_bucket,
        )

    vol_5m = float(sec.vol_5m_usd or (card.volume_usd if card.age_minutes <= 2.0 else 0.0))
    vol_ratio = (vol_5m / mc) if mc > 0 else 0.0
    net_vol = float(sec.net_vol_usd)
    snipers_pct = float(sec.snipers_pct or card.snipers_pct)
    bundles_pct = float(sec.bundles_pct or card.bundlers_or_fresh_pct)
    insiders_pct = float(sec.insiders_pct or card.insiders_pct)
    dev_ok = bool(card.dev_sold) or float(sec.dev_holding_pct) <= 0.1
    in_lz = bool(
        result.liquidity_zone is not None
        and (result.liquidity_zone.mc_low * 0.90) <= mc <= (result.liquidity_zone.mc_high * 1.05)
    )

    # Formula A: 50W Limpias blindada (Prime PF 4.86, sin Top3 PF 2.38, Todas horas PF 1.84)
    if (
        total_audited >= 5
        and clusters <= 2
        and trapped_ratio < 0.25
        and fresh_ratio < 0.25
        and suspicious_ratio < 0.30
        and vol_5m >= 5000.0
        and vol_ratio >= 1.2
        and net_vol > 0.0
        and snipers_pct <= bundles_pct + 0.01
    ):
        return V2Decision(
            True,
            "V2_50W_LIMPIAS",
            f"50W limpias (Cl={clusters}, Tr={trapped_ratio * 100:.0f}%, Fr={fresh_ratio * 100:.0f}%, Susp={suspicious_ratio * 100:.0f}%, Vol/MC={vol_ratio:.2f}x)",
            session_bucket,
        )

    # Formula C (V2_ESTABLECIDA_SOPORTE) desactivada: entraba a ciegas con 50W=0.
    # Solo operan Formula A (V2_50W_LIMPIAS) y Formula B (V2_RUNNER_5S), ambas con 50W obligatorias.

    # Formula B: Runner Ráfaga 5s bajo zona muerta $8K (prohibido entrar a ciegas sin 50W limpias)
    if (
        total_audited >= 5
        and clusters <= 2
        and fresh_ratio < 0.25
        and trapped_ratio < 0.25
        and suspicious_ratio < 0.30
        and vol_5m >= 5000.0
        and age_exact
        and card.age_minutes <= 5.0
        and mc < 8000.0
        and snapshot.holders_vel_5s >= 2
        and net_vol >= 1000.0
        and insiders_pct <= 8.0
        and dev_ok
    ):
        return V2Decision(
            True,
            "V2_RUNNER_5S",
            f"Runner {card.age_minutes:.1f}m MC=${mc:.0f} H+={snapshot.holders_vel_5s}/5s Net=${net_vol:.0f} Susp={suspicious_ratio * 100:.0f}%",
            session_bucket,
        )

    return V2Decision(
        False,
        "DESCARTAR",
        _describe_v2_reject_reason(
            age_minutes=float(card.age_minutes),
            mc=mc,
            vol_5m=vol_5m,
            vol_ratio=vol_ratio,
            net_vol=net_vol,
            snipers_pct=snipers_pct,
            bundles_pct=bundles_pct,
            insiders_pct=insiders_pct,
            dev_ok=dev_ok,
            total_audited=total_audited,
            clusters=clusters,
            trapped_ratio=trapped_ratio,
            fresh_ratio=fresh_ratio,
            suspicious_ratio=suspicious_ratio,
            holders_vel_5s=int(snapshot.holders_vel_5s),
            drawdown_from_peak_pct=float(snapshot.drawdown_from_peak_pct),
            in_lz=in_lz,
            session_bucket=session_bucket,
        ),
        session_bucket,
    )


def _describe_v2_reject_reason(
    *,
    age_minutes: float,
    mc: float,
    vol_5m: float,
    vol_ratio: float,
    net_vol: float,
    snipers_pct: float,
    bundles_pct: float,
    insiders_pct: float,
    dev_ok: bool,
    total_audited: int,
    clusters: int,
    trapped_ratio: float,
    fresh_ratio: float,
    suspicious_ratio: float,
    holders_vel_5s: int,
    drawdown_from_peak_pct: float,
    in_lz: bool,
    session_bucket: str,
) -> str:
    """Explain concisely in Spanish why none of the 3 V2 entry rules fired."""
    w50_fails: list[str] = []
    if total_audited >= 5:
        if clusters > 2:
            w50_fails.append(f"Cl={clusters}>2")
        if trapped_ratio >= 0.25:
            w50_fails.append(f"Tr={trapped_ratio * 100:.0f}%>=25%")
        if fresh_ratio >= 0.25:
            w50_fails.append(f"Fr={fresh_ratio * 100:.0f}%>=25%")
        if suspicious_ratio >= 0.30:
            w50_fails.append(f"Susp={suspicious_ratio * 100:.0f}%>=30%")
        if vol_5m < 5000.0:
            w50_fails.append(f"Vol5m ${vol_5m:.0f}<$5K")
        if vol_ratio < 1.2:
            w50_fails.append(f"Vol/MC {vol_ratio:.2f}x<1.2x")
        if net_vol <= 0.0:
            w50_fails.append(f"NetVol ${net_vol:.0f}<=0")
        if snipers_pct > bundles_pct + 0.01:
            w50_fails.append(f"Sn {snipers_pct:.0f}%>Bu {bundles_pct:.0f}%")

    if age_minutes <= 5.0:
        if total_audited < 5:
            return f"Esperando 50W (auditadas: {total_audited})"
        r_fails: list[str] = []
        if mc >= 8000.0:
            r_fails.append(f"MC ${mc / 1000.0:.1f}K>=$8K (zona muerta)")
        elif holders_vel_5s < 2:
            r_fails.append(f"Falta ráfaga H+2/5s (actual {holders_vel_5s:+d})")
        if net_vol < 1000.0:
            r_fails.append(f"NetVol ${net_vol:.0f}<$1K")
        if insiders_pct > 8.0:
            r_fails.append(f"Insiders {insiders_pct:.1f}%>8%")
        if not dev_ok:
            r_fails.append("Dev aún tiene supply")
        if w50_fails:
            return "50W: " + ", ".join(w50_fails[:3]) + (f" | {r_fails[0]}" if r_fails else "")
        return "Runner: " + ", ".join(r_fails[:2]) if r_fails else "Sin señal V2"

    if age_minutes > 25.0:
        if total_audited < 5:
            return f"Establecida {age_minutes:.0f}m: esperando auditoría 50W (auditadas: {total_audited})"
        if w50_fails:
            return "50W: " + ", ".join(w50_fails[:3])
        return "Establecida >25m desactivada (solo 50W limpias + Vol/MC>=1.2x)"

    if total_audited < 5:
        return f"Media {age_minutes:.0f}m: esperando auditoría 50W (auditadas: {total_audited})"
    return "50W: " + ", ".join(w50_fails[:3]) if w50_fails else "Sin señal V2"
