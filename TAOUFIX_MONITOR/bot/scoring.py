from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Optional

from bot.models import (
    BlockScore,
    Candle,
    EvaluationResult,
    HolderRow,
    LiquidityZone,
    TokenSnapshot,
)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


# Ajustes minimos por si falta config.json en la copia. Nunca se usan si el
# archivo existe: el archivo siempre manda.
FALLBACK_CONFIG: dict[str, Any] = {
    "prior_log_odds": -0.35,
    "decision_thresholds": {
        "enter_probability": 0.65,
        "strong_base_probability_for_zone_wait": 0.62,
        "early_max_extension_ratio": 1.75,
        "liquidity_zone_entry_low_factor": 0.95,
        "liquidity_zone_entry_high_factor": 1.08,
        "liquidity_zone_rally_min_factor": 1.3,
    },
    "block_weights": {
        "block_1_flow": 1.0,
        "block_2_structure": 1.0,
        "block_3_wallets": 1.45,
        "block_4_timing": 1.1,
    },
    "hard_vetoes": {
        "min_operable_liquidity_usd": 2500.0,
        "enforce_mint_freeze_veto": True,
        "blacklist_keywords": [],
    },
}


def load_config(path: Optional[Path] = None) -> dict[str, Any]:
    """Load scoring and veto configuration from JSON."""
    cfg_path = path or DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        print(f"[AVISO] Falta {cfg_path.name}; se usan los ajustes por defecto.")
        return json.loads(json.dumps(FALLBACK_CONFIG))
    with cfg_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def classify_token_regime(age_minutes: float) -> str:
    """Classify token age into NEW_RUNNER, ACTIVA_MEDIA, or ESTABLECIDA."""
    if age_minutes <= 5.0:
        return "NEW_RUNNER"
    if age_minutes <= 45.0:
        return "ACTIVA_MEDIA"
    return "ESTABLECIDA"


def _sigmoid(x: float) -> float:
    x_clamped = max(-30.0, min(30.0, x))
    return 1.0 / (1.0 + math.exp(-x_clamped))


def _delta_to_score(delta: float) -> float:
    return round(_sigmoid(delta) * 100.0, 1)


def _weighted_quantile(pairs: list[tuple[float, float]], q: float) -> float:
    """Compute weighted quantile q in [0, 1] for (value, weight) pairs."""
    valid = [(v, max(w, 0.0)) for v, w in pairs if v > 0]
    if not valid:
        return 0.0
    valid.sort(key=lambda item: item[0])
    total_w = sum(w for _, w in valid)
    if total_w <= 0:
        idx = min(len(valid) - 1, max(0, int(q * (len(valid) - 1))))
        return valid[idx][0]
    target = q * total_w
    acc = 0.0
    for v, w in valid:
        acc += w
        if acc >= target:
            return v
    return valid[-1][0]


def _effective_liquidity(snapshot: TokenSnapshot) -> float:
    if snapshot.security.liquidity_usd > 0:
        return snapshot.security.liquidity_usd
    pool_rem = sum(
        h.remaining_usd
        for h in snapshot.holders
        if h.is_pool or "pool" in h.address.lower() or "pool" in h.label.lower()
    )
    return pool_rem


def _non_pool_holders(holders: list[HolderRow]) -> list[HolderRow]:
    return [
        h
        for h in holders
        if not h.is_pool and "pool" not in h.address.lower() and "pool" not in h.label.lower()
    ]


def detect_liquidity_zone(
    candles: list[Candle],
    holders: list[HolderRow],
    config: dict[str, Any],
) -> Optional[LiquidityZone]:
    """Detect horizontal demand / liquidity zone (purple rectangle).

    Combines pre-impulse candle lower-wick consolidation bands with the active
    holders' Avg MC cost-basis cluster.
    """
    lz_cfg = config.get("liquidity_zone", {})
    band_width_pct = float(lz_cfg.get("band_width_pct", 0.16))
    min_touches = int(lz_cfg.get("min_wick_touches", 2))
    min_impulse = float(lz_cfg.get("min_impulse_factor", 1.35))

    non_pool = _non_pool_holders(holders)
    active_mcs = [
        (h.bought_avg_mc_usd, max(h.remaining_usd, 1.0))
        for h in non_pool
        if h.bought_avg_mc_usd > 0 and h.remaining_usd > 0
    ]
    if not active_mcs:
        active_mcs = [
            (h.bought_avg_mc_usd, max(h.bought_usd, 1.0))
            for h in non_pool
            if h.bought_avg_mc_usd > 0
        ]

    def _holder_density_in_band(low: float, high: float) -> float:
        if not active_mcs:
            return 0.0
        inside = sum(1 for mc, _ in active_mcs if low * 0.9 <= mc <= high * 1.1)
        return inside / len(active_mcs)

    best_zone: Optional[LiquidityZone] = None
    best_score = -1.0

    if len(candles) >= 4:
        for idx, anchor in enumerate(candles[:-1]):
            if anchor.low_mc <= 0:
                continue
            cand_low = anchor.low_mc * 0.97
            cand_high = cand_low * (1.0 + band_width_pct)

            touches = 0
            last_touch_idx = idx
            for j, c in enumerate(candles):
                if cand_low <= c.low_mc <= cand_high or (c.low_mc < cand_low <= c.close_mc <= cand_high * 1.05):
                    touches += 1
                    last_touch_idx = j

            if touches < min_touches:
                continue

            subsequent = candles[idx + 1 :]
            if not subsequent:
                continue
            max_after = max(c.high_mc for c in subsequent)
            impulse = max_after / max(cand_high, 1.0)
            if impulse < min_impulse:
                continue

            holder_pct = _holder_density_in_band(cand_low, cand_high)
            # Strength combines wick touches, subsequent impulse, and holder Avg MC overlap.
            raw_strength = (
                0.45 * min(1.0, touches / 4.0)
                + 0.30 * min(1.0, (impulse - 1.0) / 1.5)
                + 0.25 * min(1.0, holder_pct * 2.0)
            )
            # Slightly prefer bases formed earlier before the expansion rather than trailing noise.
            if raw_strength > best_score:
                best_score = raw_strength
                best_zone = LiquidityZone(
                    mc_low=round(cand_low, 2),
                    mc_high=round(cand_high, 2),
                    strength=round(min(1.0, raw_strength), 3),
                    wick_touches=touches,
                    holder_cluster_pct=round(holder_pct * 100.0, 1),
                    source_note=(
                        f"Base de {touches} mechas pre-impulso (x{impulse:.2f}, "
                        f"coincide con {holder_pct*100:.0f}% Avg MC holders)"
                    ),
                )
            _ = last_touch_idx

    if best_zone is not None:
        return best_zone

    if active_mcs:
        p25 = _weighted_quantile(active_mcs, 0.25)
        p60 = _weighted_quantile(active_mcs, 0.60)
        if p25 > 0 and p60 >= p25:
            mc_low = round(p25 * 0.95, 2)
            mc_high = round(max(p60 * 1.05, mc_low * 1.12), 2)
            holder_pct = _holder_density_in_band(mc_low, mc_high)
            return LiquidityZone(
                mc_low=mc_low,
                mc_high=mc_high,
                strength=round(min(0.85, 0.4 + 0.5 * holder_pct), 3),
                wick_touches=0,
                holder_cluster_pct=round(holder_pct * 100.0, 1),
                source_note=f"Zona estimada por cluster Avg MC de holders activos ({holder_pct*100:.0f}%)",
            )

    return None


class ConditionalProbabilityEngine:
    """Four-block conditional probability (Bayesian log-odds) evaluator."""

    def __init__(self, config: Optional[dict[str, Any]] = None) -> None:
        self.config = config or load_config()

    def _check_hard_vetoes(self, snapshot: TokenSnapshot, eff_liq: float) -> list[str]:
        vetoes: list[str] = []
        veto_cfg = self.config.get("hard_vetoes", {})
        if veto_cfg.get("enforce_mint_freeze_veto", True):
            if snapshot.security.mint_auth:
                vetoes.append("Mint Authority activa (puede imprimir supply)")
            if snapshot.security.freeze_auth:
                vetoes.append("Freeze Authority activa (puede congelar wallets)")

        min_liq = float(veto_cfg.get("min_operable_liquidity_usd", 2500.0))
        if eff_liq > 0 and eff_liq < min_liq:
            vetoes.append(f"Liquidez inoperable (${eff_liq:,.0f} < ${min_liq:,.0f})")

        text_target = f"{snapshot.card.symbol} {snapshot.card.name}".lower()
        for kw in veto_cfg.get("blacklist_keywords", []):
            pattern = r"\b" + re.escape(kw.lower()) + r"\b"
            if re.search(pattern, text_target):
                vetoes.append(f"Suplantación de marca/famoso detectada ('{kw}')")
                break
        return vetoes

    def _score_block_1_flow(self, snapshot: TokenSnapshot, eff_liq: float) -> BlockScore:
        signals: list[str] = []
        warnings: list[str] = []
        delta = 0.0

        mc = snapshot.card.market_cap_usd
        age_min = snapshot.card.age_minutes
        regime = classify_token_regime(age_min)
        vol_5m = snapshot.security.vol_5m_usd
        if vol_5m <= 0 and age_min <= 2.0:
            vol_5m = snapshot.card.volume_usd

        # Do not let stale 24h volume inflate old/dead coins with tiny 5m flow
        vol_for_ratio = vol_5m if age_min > 5.0 else max(snapshot.card.volume_usd, vol_5m)

        if vol_for_ratio <= 0 and eff_liq <= 0 and snapshot.card.holders <= 0:
            delta -= 1.60
            warnings.append("Sin datos de volumen, liquidez ni holders")

        if mc > 0 and vol_for_ratio > 0:
            vol_mc_ratio = vol_for_ratio / mc
            d_vmc = 0.85 * math.tanh(math.log(max(vol_mc_ratio, 0.04)) * 0.85)
            delta += d_vmc
            if vol_mc_ratio >= 1.0:
                signals.append(f"Vol/MC favorable ({vol_mc_ratio:.2f}x)")
            elif vol_mc_ratio < 0.5:
                warnings.append(f"MC muy superior al volumen ({vol_mc_ratio:.2f}x)")

        if age_min > 2.0 and vol_5m < 1500.0:
            delta -= 1.45
            warnings.append(f"Sin volumen actual 5m (${vol_5m:,.0f} — coin parada)")
        elif vol_5m > 0:
            d_v5 = 0.35 * math.tanh((vol_5m - 5500.0) / 14000.0)
            delta += d_v5
            if vol_5m >= 10000:
                signals.append(f"Buen flujo 5m (${vol_5m:,.0f})")
            elif vol_5m < 4000:
                warnings.append(f"Volumen 5m débil (${vol_5m:,.0f})")

        if regime == "NEW_RUNNER" and mc > 0 and vol_for_ratio >= mc and snapshot.card.holders >= 35:
            delta += 0.25
            signals.append(f"Runner joven ({age_min:.1f}m) con tracción")
        elif regime == "ESTABLECIDA":
            if vol_5m >= 8000.0:
                delta += 0.20
                signals.append("Reactivación activa en coin establecida")
            else:
                delta -= 0.35
                warnings.append("Sin reactivación fuerte en coin establecida")

        if eff_liq > 0:
            d_liq = 0.65 * math.tanh((eff_liq - 7000.0) / 6000.0)
            delta += d_liq
            if eff_liq >= 9000:
                signals.append(f"Liquidez cómoda (${eff_liq:,.0f})")
            elif eff_liq < 5500:
                warnings.append(f"Liquidez justa (${eff_liq:,.0f})")

        if snapshot.security.vol_5m_usd > 0:
            net = snapshot.security.net_vol_usd
            if net == 0 and (snapshot.security.buys_usd > 0 or snapshot.security.sells_usd > 0):
                net = snapshot.security.buys_usd - snapshot.security.sells_usd
            pressure = net / max(snapshot.security.vol_5m_usd, 1.0)
            delta += 0.55 * math.tanh(pressure * 2.5)
            if net > 0:
                signals.append(f"Net Vol comprador (+${net:,.0f})")
            elif net < 0:
                warnings.append(f"Net Vol vendedor (-${abs(net):,.0f})")

        if snapshot.prev_vol_5m_usd is not None and snapshot.prev_vol_5m_usd > 0 and vol_5m > 0:
            growth = (vol_5m - snapshot.prev_vol_5m_usd) / snapshot.prev_vol_5m_usd
            delta += 0.30 * math.tanh(growth * 1.5)
            if growth > 0.2:
                signals.append(f"Volumen acelerando (+{growth*100:.0f}%)")

        app_cnt = snapshot.card.app_vol_count
        if app_cnt >= 3:
            delta += 0.22
            signals.append(f"Volumen multi-app ({app_cnt} apps)")
        elif app_cnt == 1 and vol_5m > 5000:
            delta -= 0.25
            warnings.append("Volumen concentrado en 1 sola app")

        return BlockScore(
            name="Bloque 1: Flujo y Operabilidad",
            raw_delta_log_odds=round(delta, 4),
            score_0_100=_delta_to_score(delta),
            signals=signals,
            warnings=warnings,
        )

    def _score_block_2_structure(self, snapshot: TokenSnapshot) -> BlockScore:
        signals: list[str] = []
        warnings: list[str] = []
        delta = 0.0

        sec = snapshot.security
        card = snapshot.card

        has_struct_data = (
            card.holders > 0
            or sec.top10_pct > 0
            or card.top10_pct > 0
            or sec.vol_5m_usd > 0
            or card.volume_usd > 0
            or sec.liquidity_usd > 0
        )
        if not has_struct_data:
            return BlockScore(
                name="Bloque 2: Estructura de Riesgo",
                raw_delta_log_odds=-0.80,
                score_0_100=_delta_to_score(-0.80),
                signals=[],
                warnings=["Sin datos de estructura cargados"],
            )

        dev_pct = sec.dev_holding_pct if (sec.dev_holding_pct > 0 or not card.dev_sold) else 0.0
        if card.dev_sold and sec.dev_holding_pct == 0:
            delta += 0.35
            signals.append("Dev fuera (0%)")
        elif dev_pct == 0 and (sec.top10_pct > 0 or sec.burned_liq_pct > 0):
            delta += 0.35
            signals.append("Dev holding 0%")
        elif dev_pct > 0:
            delta -= min(1.5, 0.16 * dev_pct)
            warnings.append(f"Dev retiene {dev_pct:.1f}%")

        snipers_pct = max(sec.snipers_pct, card.snipers_pct)
        bundles_pct = sec.bundles_pct
        snipers_count = max(sec.snipers_count, card.snipers_count)

        # User & coach rule: snipers carry base risk and snipers > bundlers is extra unfavorable
        if snipers_pct > 2.0:
            delta -= 0.65 * math.tanh((snipers_pct - 2.0) / 10.0)
            if snipers_pct >= 10.0:
                warnings.append(f"Snipers elevados ({snipers_pct:.1f}%)")
        if snipers_pct > bundles_pct and snipers_pct > 0:
            delta -= 0.55 * math.tanh((snipers_pct - bundles_pct) / 5.0)
            warnings.append(f"Más Snipers ({snipers_pct:.1f}%) que Bundlers ({bundles_pct:.1f}%)")
        elif snipers_pct == 0 and snipers_count > 0:
            delta -= 0.04
            signals.append(f"Snipers residuales ({snipers_count} • 0%)")

        if bundles_pct <= 5.0:
            delta += 0.20
            signals.append(f"Bundlers en panel bajos ({bundles_pct:.1f}%)")
        else:
            delta -= 0.85 * math.tanh((bundles_pct - 5.0) / 14.0)
            if bundles_pct >= 18.0:
                warnings.append(f"Bundlers elevados en panel ({bundles_pct:.1f}%)")

        if sec.insiders_pct > 0:
            delta -= 0.45 * math.tanh(max(0.0, sec.insiders_pct - 5.0) / 10.0)
            if sec.insiders_pct > 12.0:
                warnings.append(f"Insiders altos ({sec.insiders_pct:.1f}%)")

        fresh_pct = sec.fresh_holding_pct
        fresh_buys_ratio = sec.fresh_buys / max(card.holders, 1) if card.holders > 0 else 0.0
        if fresh_pct > 0 or sec.fresh_buys > 0:
            delta -= 0.65 * math.tanh(max(0.0, fresh_pct - 6.0) / 14.0)
            delta -= 0.35 * math.tanh(max(0.0, fresh_buys_ratio - 0.25) / 0.25)
            if fresh_pct > 15.0 or fresh_buys_ratio > 0.45:
                warnings.append(
                    f"Fresh elevado ({sec.fresh_buys} buys / {fresh_pct:.1f}% holding)"
                )

        top10 = max(sec.top10_pct, card.top10_pct)
        if top10 > 0:
            if top10 <= 25.0:
                delta += 0.25
                signals.append(f"Top 10 distribuido ({top10:.1f}%)")
            elif top10 > 35.0:
                delta -= 0.90 * math.tanh((top10 - 35.0) / 18.0)
                warnings.append(f"Concentración Top 10 alta ({top10:.1f}%)")

        if sec.burned_liq_pct >= 95.0:
            delta += 0.15
            signals.append("Liquidez quemada 100%")

        if sec.pro_vol_1h_pct > 0:
            delta += 0.20 * math.tanh((sec.pro_vol_1h_pct - 15.0) / 25.0)

        if card.is_likely_scam:
            delta -= 1.40
            warnings.append("Padre marca isLikelyScam")

        if card.pro_holders > 0 and card.holders > 0:
            pro_ratio = card.pro_holders / card.holders
            if pro_ratio >= 0.25:
                delta += 0.20
                signals.append(f"Pro holders activos ({card.pro_holders}/{card.holders})")

        return BlockScore(
            name="Bloque 2: Estructura de Riesgo",
            raw_delta_log_odds=round(delta, 4),
            score_0_100=_delta_to_score(delta),
            signals=signals,
            warnings=warnings,
        )

    def _audit_wallets(self, snapshot: TokenSnapshot) -> dict[str, Any]:
        wa_cfg = self.config.get("wallet_audit", {})
        trusted_kw = [k.lower() for k in wa_cfg.get("known_cex_and_trusted_funders", [])]
        sol_thresh = float(wa_cfg.get("real_sol_balance_threshold", 5.0))
        mature_hrs = float(wa_cfg.get("mature_funding_hours", 24.0))
        amt_tol = float(wa_cfg.get("clone_amount_tolerance", 0.015))
        mc_tol = float(wa_cfg.get("clone_mc_tolerance", 0.03))

        non_pool = _non_pool_holders(snapshot.holders)
        total = len(non_pool)

        funder_counts: dict[str, int] = {}
        for h in non_pool:
            fb = h.funded_by.strip().lower()
            if fb and not any(cex in fb for cex in trusted_kw):
                funder_counts[fb] = funder_counts.get(fb, 0) + 1

        zero_buy_wallets: list[str] = []
        cluster_wallets: list[str] = []
        fresh_wallets: list[str] = []
        bundler_wallets: list[str] = []
        real_cex_wallets: list[str] = []
        organic_real_wallets: list[str] = []
        suspicious_addrs: set[str] = set()

        for h in non_pool:
            fb = h.funded_by.strip().lower()
            is_cex = any(cex in fb for cex in trusted_kw)
            is_zero_buy = h.bought_usd <= 0.01 and h.unrealized_pnl_usd > 0.0
            is_cluster = h.funded_cluster_size >= 2 or (fb != "" and funder_counts.get(fb, 0) >= 2)

            if is_zero_buy:
                zero_buy_wallets.append(h.address)
                suspicious_addrs.add(h.address)
            if is_cluster:
                cluster_wallets.append(h.address)
                suspicious_addrs.add(h.address)
            if h.is_fresh:
                fresh_wallets.append(h.address)
                suspicious_addrs.add(h.address)
            if h.is_bundler:
                bundler_wallets.append(h.address)
                suspicious_addrs.add(h.address)

            has_mature_age = h.funded_age_hours is not None and h.funded_age_hours >= mature_hrs
            has_real_sol = h.sol_balance >= sol_thresh
            has_clean_label = bool(h.label) and not (h.is_fresh or h.is_bundler or h.is_sniper)

            if h.bought_usd > 0 and not is_cluster and not h.is_bundler:
                if is_cex:
                    real_cex_wallets.append(h.address)
                if is_cex or has_real_sol or has_mature_age or has_clean_label:
                    organic_real_wallets.append(h.address)

        # Cloned buys detection (identical buy size & avg MC across >= 2 wallets)
        buyers = [h for h in non_pool if h.bought_usd > 1.0]
        cloned_addrs: set[str] = set()
        cloned_pairs = 0
        for i in range(len(buyers)):
            for j in range(i + 1, len(buyers)):
                b1, b2 = buyers[i], buyers[j]
                amt_diff = abs(b1.bought_usd - b2.bought_usd) / max(b1.bought_usd, b2.bought_usd)
                if amt_diff <= amt_tol:
                    mc_ok = True
                    if b1.bought_avg_mc_usd > 0 and b2.bought_avg_mc_usd > 0:
                        mc_diff = abs(b1.bought_avg_mc_usd - b2.bought_avg_mc_usd) / max(
                            b1.bought_avg_mc_usd, b2.bought_avg_mc_usd
                        )
                        mc_ok = mc_diff <= mc_tol
                    if mc_ok:
                        cloned_pairs += 1
                        cloned_addrs.add(b1.address)
                        cloned_addrs.add(b2.address)
                        suspicious_addrs.add(b1.address)
                        suspicious_addrs.add(b2.address)

        top_n = non_pool[: min(10, total)]
        top_active_retention = (
            sum(1 for h in top_n if h.remaining_usd > 1.0) / len(top_n) if top_n else 0.0
        )

        # Organic size variety across buyers
        distinct_buckets = len({round(h.bought_usd / 15.0) for h in buyers})

        top20_buyers = [h for h in non_pool[:20] if h.bought_usd >= 20.0 and h.remaining_usd >= 10.0]
        trapped_bagholders = sum(1 for h in top20_buyers if h.unrealized_pnl_usd < -0.15 * h.bought_usd)
        trapped_ratio = round(trapped_bagholders / max(len(top20_buyers), 1), 3)

        return {
            "total_audited": total,
            "organic_real_count": len(set(organic_real_wallets)),
            "real_cex_wallets": len(set(real_cex_wallets)),
            "zero_buy_wallets": len(zero_buy_wallets),
            "cluster_wallets": len(cluster_wallets),
            "fresh_wallets": len(fresh_wallets),
            "bundler_wallets": len(bundler_wallets),
            "cloned_buy_pairs": cloned_pairs,
            "cloned_wallets": len(cloned_addrs),
            "suspicious_wallets": len(suspicious_addrs),
            "suspicious_ratio": round(len(suspicious_addrs) / max(total, 1), 3),
            "organic_ratio": round(len(set(organic_real_wallets)) / max(total, 1), 3),
            "top_active_retention": round(top_active_retention, 3),
            "buy_size_diversity_buckets": distinct_buckets,
            "trapped_ratio": trapped_ratio,
        }

    def _score_block_3_wallets(
        self, snapshot: TokenSnapshot, eff_liq: float
    ) -> tuple[BlockScore, dict[str, Any], float]:
        audit = self._audit_wallets(snapshot)
        signals: list[str] = []
        warnings: list[str] = []
        delta = 0.0
        synergy_delta = 0.0

        total = audit["total_audited"]
        if total > 0:
            org_ratio = audit["organic_ratio"]
            susp_ratio = audit["suspicious_ratio"]

            delta += 1.15 * math.tanh((org_ratio - 0.35) * 2.5)
            delta -= 1.35 * math.tanh(susp_ratio * 2.4)

            if audit["real_cex_wallets"] >= 2:
                delta += min(0.45, 0.12 * audit["real_cex_wallets"])
                signals.append(f"{audit['real_cex_wallets']} wallets financiadas desde CEX reales")

            if audit["zero_buy_wallets"] > 0:
                delta -= min(0.95, 0.25 * audit["zero_buy_wallets"])
                warnings.append(
                    f"{audit['zero_buy_wallets']} wallets con Bought=$0 y U.PnL>0 (transferencias/cluster)"
                )

            if audit["cluster_wallets"] > 0:
                delta -= min(0.90, 0.22 * audit["cluster_wallets"])
                warnings.append(f"{audit['cluster_wallets']} wallets comparten cluster en Funded By")

            if audit["cloned_buy_pairs"] > 0:
                delta -= min(0.75, 0.28 * audit["cloned_buy_pairs"])
                warnings.append(
                    f"{audit['cloned_buy_pairs']} par(es) de compras clonadas idénticas"
                )

            if audit["fresh_wallets"] > 0 and total >= 5:
                fresh_r = audit["fresh_wallets"] / total
                if fresh_r >= 0.30:
                    delta -= 1.25 * min(2.0, fresh_r * 2.2)
                    warnings.append(f"Alta proporción de fresh wallets ({fresh_r*100:.0f}%)")

            if total >= 5:
                fresh_r = audit["fresh_wallets"] / total
                if fresh_r >= 0.50 or susp_ratio >= 0.55:
                    delta -= 1.15
                    warnings.append("Mayoría de holders son fresh/bundlers/cluster (scam probable)")

            if audit.get("trapped_ratio", 0.0) >= 0.65 and total >= 8:
                delta -= 0.60
                warnings.append("Top holders mayormente atrapados en pérdidas")

            retention = audit["top_active_retention"]
            if retention >= 0.65:
                delta += 0.35
                signals.append(f"Top traders reteniendo ({retention*100:.0f}% activos)")
            elif retention <= 0.25:
                delta -= 0.65
                warnings.append(f"Top traders ya salieron ({retention*100:.0f}% activos)")

            if audit["buy_size_diversity_buckets"] >= 5 and org_ratio >= 0.35:
                delta += 0.25
                signals.append("Tamaños de compra orgánicos y variados")

            # Cross-block Bayesian synergy: clean security panel hiding wallet manipulation
            if snapshot.security.bundles_pct <= 2.0 and (
                audit["zero_buy_wallets"] >= 2
                or audit["cluster_wallets"] >= 2
                or susp_ratio >= 0.35
            ):
                synergy_delta -= 0.75 * min(1.4, 0.55 + susp_ratio)
                warnings.append(
                    "Manipulación oculta en wallets pese a panel con Bundles ~0%"
                )
        else:
            warnings.append("Sin filas de holders cargadas para auditar")

        # Temporal dynamics: holders vs liquidity proportionality
        if snapshot.prev_holders is not None and snapshot.prev_holders > 0:
            dh = snapshot.card.holders - snapshot.prev_holders
            pct_h = dh / snapshot.prev_holders
            if snapshot.prev_liquidity_usd is not None and snapshot.prev_liquidity_usd > 0 and eff_liq > 0:
                pct_liq = (eff_liq - snapshot.prev_liquidity_usd) / snapshot.prev_liquidity_usd
                if pct_h > 0.05 and pct_liq >= -0.05:
                    delta += 0.50
                    signals.append(f"Holders subiendo (+{dh}) con liquidez firme")
                elif pct_h < -0.15 and pct_liq > -0.10:
                    delta += 0.10
                    signals.append("Salida minorista sin fuga de liquidez")
                elif pct_h < -0.05 and pct_liq < -0.12:
                    delta -= 1.05
                    warnings.append(
                        f"Caída simultánea de holders ({dh}) y liquidez ({pct_liq*100:.1f}%)"
                    )
            elif dh > 0:
                delta += 0.35
                signals.append(f"Holders creciendo (+{dh})")

        block = BlockScore(
            name="Bloque 3: Auditoría Wallets y Holders",
            raw_delta_log_odds=round(delta, 4),
            score_0_100=_delta_to_score(delta),
            signals=signals,
            warnings=warnings,
        )
        return block, audit, synergy_delta

    def _score_block_4_timing(
        self,
        snapshot: TokenSnapshot,
        zone: Optional[LiquidityZone],
        base_prob_123: float,
    ) -> tuple[BlockScore, str, str]:
        signals: list[str] = []
        warnings: list[str] = []
        delta = 0.0

        thresh = self.config.get("decision_thresholds", {})
        early_max_ext = float(thresh.get("early_max_extension_ratio", 1.75))
        lz_low_f = float(thresh.get("liquidity_zone_entry_low_factor", 0.95))
        lz_high_f = float(thresh.get("liquidity_zone_entry_high_factor", 1.08))
        lz_rally_f = float(thresh.get("liquidity_zone_rally_min_factor", 1.30))
        strong_base_p = float(thresh.get("strong_base_probability_for_zone_wait", 0.62))

        current_mc = snapshot.card.market_cap_usd
        non_pool = _non_pool_holders(snapshot.holders)
        active_mcs = [
            (h.bought_avg_mc_usd, max(h.remaining_usd, 1.0))
            for h in non_pool
            if h.bought_avg_mc_usd > 0 and h.remaining_usd > 0
        ]
        if not active_mcs:
            active_mcs = [
                (h.bought_avg_mc_usd, max(h.bought_usd, 1.0))
                for h in non_pool
                if h.bought_avg_mc_usd > 0
            ]

        median_avg_mc = _weighted_quantile(active_mcs, 0.50) if active_mcs else 0.0
        ext_ratio = (current_mc / median_avg_mc) if (current_mc > 0 and median_avg_mc > 0) else 1.0

        peak_mc = current_mc
        if snapshot.candles:
            peak_mc = max(peak_mc, max(c.high_mc for c in snapshot.candles))

        collapsing = False
        if (
            snapshot.prev_holders is not None
            and snapshot.prev_holders > 0
            and snapshot.prev_liquidity_usd is not None
            and snapshot.prev_liquidity_usd > 0
        ):
            eff_liq = _effective_liquidity(snapshot)
            pct_h = (snapshot.card.holders - snapshot.prev_holders) / snapshot.prev_holders
            pct_liq = (eff_liq - snapshot.prev_liquidity_usd) / snapshot.prev_liquidity_usd if eff_liq > 0 else 0.0
            collapsing = pct_h < -0.10 and pct_liq < -0.12

        in_zone_pullback = False
        rallied_above_zone = False
        if zone is not None and current_mc > 0:
            rallied_above_zone = peak_mc >= zone.mc_high * lz_rally_f
            in_zone_pullback = (
                rallied_above_zone
                and (zone.mc_low * lz_low_f) <= current_mc <= (zone.mc_high * lz_high_f)
                and not collapsing
            )

        mode = "MODO_4A_ENTRADA_TEMPRANA"
        hint_decision = "AUTO"
        deeply_extended_over_zone = (
            zone is not None
            and current_mc >= zone.mc_high * 1.65
            and peak_mc >= zone.mc_high * 1.75
        )

        if in_zone_pullback and zone is not None:
            mode = "MODO_4B_ZONA_LIQUIDEZ"
            delta += 0.85 * max(0.5, zone.strength)
            signals.append(
                f"Precio en Zona de Liquidez (${zone.mc_low:,.0f}–${zone.mc_high:,.0f}) tras impulso a ${peak_mc:,.0f}"
            )
            hint_decision = "ENTRAR_ZONA_LIQUIDEZ"
        elif ext_ratio > early_max_ext or deeply_extended_over_zone:
            mode = "MODO_4B_ESPERA_PULLBACK"
            delta -= min(1.25, 0.55 * max(0.3, ext_ratio - 1.35))
            warnings.append(
                f"Precio extendido ({ext_ratio:.2f}x sobre Avg MC ${median_avg_mc:,.0f}); riesgo de llegar tarde"
            )
            if zone is not None and base_prob_123 >= strong_base_p:
                hint_decision = "ESPERAR_ZONA_LIQUIDEZ"
                signals.append(
                    f"Esperar retroceso a Zona de Liquidez (${zone.mc_low:,.0f}–${zone.mc_high:,.0f})"
                )
        else:
            mode = "MODO_4A_ENTRADA_TEMPRANA"
            if median_avg_mc > 0:
                delta += 0.55 * math.tanh((1.65 - ext_ratio) * 1.4)
                signals.append(
                    f"Entrada temprana alineada con Avg MC (${median_avg_mc:,.0f}, ext {ext_ratio:.2f}x)"
                )
            elif 4500.0 <= current_mc <= 18000.0:
                delta += 0.25
                signals.append(f"Entrada temprana en MC bajo (${current_mc:,.0f})")
            else:
                delta += 0.15

        if current_mc > 80000 and not in_zone_pullback:
            delta -= 0.45 * math.tanh((current_mc - 80000.0) / 50000.0)
            warnings.append(f"MC elevado (${current_mc:,.0f}) respecto al rango habitual")

        block = BlockScore(
            name="Bloque 4: Timing y Zonas de Liquidez",
            raw_delta_log_odds=round(delta, 4),
            score_0_100=_delta_to_score(delta),
            signals=signals,
            warnings=warnings,
        )
        return block, mode, hint_decision

    def evaluate(self, snapshot: TokenSnapshot) -> EvaluationResult:
        """Evaluate a TokenSnapshot across the 4 conditional probability blocks."""
        eff_liq = _effective_liquidity(snapshot)
        vetoes = self._check_hard_vetoes(snapshot, eff_liq)

        b1 = self._score_block_1_flow(snapshot, eff_liq)
        b2 = self._score_block_2_structure(snapshot)
        b3, audit, synergy_delta = self._score_block_3_wallets(snapshot, eff_liq)
        zone = detect_liquidity_zone(snapshot.candles, snapshot.holders, self.config)

        weights = self.config.get("block_weights", {})
        w1 = float(weights.get("block_1_flow", 1.0))
        w2 = float(weights.get("block_2_structure", 1.0))
        w3 = float(weights.get("block_3_wallets", 1.45))
        w4 = float(weights.get("block_4_timing", 1.1))
        prior = float(self.config.get("prior_log_odds", -0.35))

        log_odds_123 = (
            prior
            + w1 * b1.raw_delta_log_odds
            + w2 * b2.raw_delta_log_odds
            + w3 * b3.raw_delta_log_odds
            + synergy_delta
        )
        base_prob_123 = _sigmoid(log_odds_123)

        b4, mode, hint_decision = self._score_block_4_timing(snapshot, zone, base_prob_123)

        if vetoes:
            final_prob = 0.02
            decision = "DESCARTAR"
            mode = "VETO_FISICO"
        else:
            total_log_odds = log_odds_123 + w4 * b4.raw_delta_log_odds
            final_prob = _sigmoid(total_log_odds)

            enter_p = float(self.config.get("decision_thresholds", {}).get("enter_probability", 0.65))
            if hint_decision == "ESPERAR_ZONA_LIQUIDEZ":
                decision = "ESPERAR_ZONA_LIQUIDEZ"
            elif hint_decision == "ENTRAR_ZONA_LIQUIDEZ" and final_prob >= enter_p:
                decision = "ENTRAR_ZONA_LIQUIDEZ"
            elif final_prob >= enter_p and mode == "MODO_4A_ENTRADA_TEMPRANA":
                decision = "ENTRAR_TEMPRANO"
            else:
                decision = "DESCARTAR"

        final_prob_r = round(final_prob, 4)
        lz_text = (
            f" | Zona Liquidez: ${zone.mc_low:,.0f}–${zone.mc_high:,.0f}"
            if zone is not None
            else ""
        )
        summary = (
            f"{snapshot.card.symbol}: {decision} ({final_prob_r*100:.1f}% prob) | "
            f"B1={b1.score_0_100:.0f} B2={b2.score_0_100:.0f} "
            f"B3={b3.score_0_100:.0f} B4={b4.score_0_100:.0f}{lz_text}"
        )

        regime = classify_token_regime(snapshot.card.age_minutes)
        return EvaluationResult(
            symbol=snapshot.card.symbol,
            address=snapshot.card.address,
            probability=final_prob_r,
            decision=decision,
            mode=mode,
            blocks=[b1, b2, b3, b4],
            liquidity_zone=zone,
            wallet_audit=audit,
            regime=regime,
            hard_vetoes=vetoes,
            summary=summary,
        )
