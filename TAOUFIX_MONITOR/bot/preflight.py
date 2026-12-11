"""Comprobacion previa: conecta o no con la pestana de Trenches abierta.

Responde a: "se conecta con mi pagina de Trenches en mi cuenta?"

Detecta los fallos reales:
- Chrome sin puerto de depuracion.
- Sesion de Padre no iniciada (redireccion ?signIn=true).
- Pagina sin monedas (filtros mal puestos o mercado muerto).
- Parseo sin MC (la pagina no es la lista real).
- DexScreener caido.

Uso:
  python -m bot.preflight

Codigo 0 = listo. Codigo 1 = hay un fallo critico (el .bat se para).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import socket
import sys
import urllib.request
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bot.padre_cdp import CDPClient, discover_padre_target
from bot.padre_ws import DOM_QUICK_ENRICH_JS, LivePadreTracker

MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
SOL_MINT = "So11111111111111111111111111111111111111112"
LOGIN_HINTS = ("signin", "sign in", "log in", "login", "connect wallet", "iniciar sesion", "conectar wallet")


def ok(msg: str) -> None:
    print(f"  [OK] {msg}")


def warn(msg: str, hint: str = "") -> None:
    print(f"  [AVISO] {msg}")
    if hint:
        print(f"          -> {hint}")


def bad(msg: str, hint: str = "") -> None:
    print(f"  [FALLA] {msg}")
    if hint:
        print(f"          -> {hint}")


def valid_mints(cards: list[dict]) -> list[str]:
    out: list[str] = []
    for c in cards:
        addr = str(c.get("address") or "")
        if MINT_RE.match(addr) and addr not in out:
            out.append(addr)
    return out


def check_cdp(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=4) as r:
            info = json.loads(r.read().decode("utf-8"))
        ok(f"Chrome con depuracion en :{port} ({info.get('Browser', 'Chrome')})")
        return True
    except Exception as e:
        bad(
            f"No hay Chrome escuchando en el puerto {port} ({type(e).__name__})",
            "Cierra la ventana de Chrome del bot y vuelve a abrir INICIAR_MONITOR.bat.",
        )
        return False


def check_tab(port: int, url_contains: str) -> dict | None:
    try:
        target = discover_padre_target(port)
    except Exception as e:
        bad(f"No encuentro ninguna pestana de padre.gg ({e})", "Abre https://trade.padre.gg/trenches en esa ventana.")
        return None
    url = str(target.get("url") or "")
    low = url.lower()
    if "padre.gg" not in low:
        bad(f"La pestana activa no es Padre: {url}", "Abre https://trade.padre.gg/trenches y vuelve a lanzar.")
        return None
    if "signin" in low or "login" in low:
        bad(
            "Padre pide iniciar sesion en esta ventana de Chrome",
            "Inicia sesion en trade.padre.gg en ESA ventana (solo la 1a vez; el perfil lo recuerda).",
        )
        return None
    if url_contains and url_contains not in low:
        bad(
            f"Estas en Padre pero no en {url_contains}: {url}",
            f"Abre la pestana de {url_contains} (Trenches) y dejala en primer plano.",
        )
        return None
    if "/trade/" in low:
        bad(f"Estas dentro de una moneda, no en la lista: {url}", "Pulsa atras hasta Trenches.")
        return None
    ok(f"Pestana correcta: {url}")
    return target


def check_dom(target: dict) -> dict | None:
    ws_url = target.get("webSocketDebuggerUrl")
    if not ws_url:
        bad("La pestana no tiene canal de depuracion", "Cierra Chrome del bot y vuelve a abrir el .bat.")
        return None
    client = CDPClient(ws_url)
    try:
        dom = asyncio.run(client.eval_js(DOM_QUICK_ENRICH_JS))
    except Exception as e:
        bad(f"No pude leer la pagina ({e})", "Recarga la pestana con F5 y reintenta.")
        return None
    if not isinstance(dom, dict):
        bad("La pagina no devolvio datos", "Espera a que cargue del todo y reintenta.")
        return None

    body = " ".join(str(x) for x in (dom.get("bodyLines") or [])).lower()
    cards = dom.get("cards") or []
    mints = valid_mints(cards)
    ok(f"Leidas {len(cards)} tarjetas, {len(mints)} con direccion de moneda valida")

    if not mints:
        if "signin" in str(dom.get("url", "")).lower() or any(w in body for w in LOGIN_HINTS):
            bad("La pagina pide iniciar sesion", "Inicia sesion en trade.padre.gg dentro de ESTA ventana de Chrome.")
        elif not cards:
            bad("La pagina no muestra monedas", "Revisa tus filtros (MC>=5K, Vol5m>=5K, Liq>=5K) o espera 1 minuto.")
        else:
            bad(
                "Las tarjetas no tienen direccion de moneda legible",
                "Recarga con F5. Si sigue asi, avisa para recalibrar selectores.",
            )
        return None
    if len(mints) < 3:
        warn(f"Solo {len(mints)} moneda(s) visibles", "Es poco. Revisa que el filtro de edad no sea muy estricto.")
    return dom


async def _sample_live(target: dict, dom: dict, seconds: float) -> tuple[int, int, str]:
    """Escucha el WebSocket de Padre unos segundos y construye snapshots.
    Devuelve (frames, monedas_con_MC, ejemplo)."""
    import json as _json
    import time as _time

    import websockets

    tracker = LivePadreTracker()
    try:
        tracker.merge_dom_context(dom)
    except Exception:
        pass

    frames = 0
    ws_url = str(target.get("webSocketDebuggerUrl"))
    async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
        await ws.send(_json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
        deadline = _time.monotonic() + seconds
        while _time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.8)
            except asyncio.TimeoutError:
                continue
            try:
                msg = _json.loads(raw)
            except Exception:
                continue
            if msg.get("method") == "Network.webSocketFrameReceived":
                payload = msg.get("params", {}).get("response", {}).get("payloadData", "")
                if payload:
                    frames += 1
                    tracker.ingest_ws_payload(payload)

    snaps = []
    for addr in list(tracker.tokens.keys()):
        snap = tracker.build_snapshot(addr)
        if snap and snap.card.market_cap_usd > 0:
            snaps.append(snap)
    example = ""
    if snaps:
        best = max(snaps, key=lambda x: x.card.market_cap_usd)
        example = f"{best.card.symbol} MC=${best.card.market_cap_usd:,.0f} Liq=${best.security.liquidity_usd:,.0f}"
    return frames, len(snaps), example


def check_live(target: dict, dom: dict, seconds: float = 12.0) -> bool:
    print(f"  Escuchando el flujo real de Padre {seconds:.0f}s...")
    try:
        frames, n_mc, example = asyncio.run(_sample_live(target, dom, seconds))
    except Exception as e:
        bad(f"No pude escuchar el flujo de datos ({type(e).__name__}: {e})", "Recarga Trenches con F5 y reintenta.")
        return False
    if frames == 0:
        bad(
            "Padre no envia datos (0 mensajes)",
            "Recarga la pestana con F5 y mantenla delante. Si sigue a 0, inicia sesion de nuevo.",
        )
        return False
    ok(f"{frames} mensajes recibidos de Padre")
    if n_mc == 0:
        bad(
            "Padre envia datos pero ninguna moneda trae Market Cap",
            "Espera 20s (la lista tarda en llenarse) o revisa que el filtro de edad no deje la lista vacia.",
        )
        return False
    ok(f"Datos reales OK: {n_mc} monedas con MC (ejemplo {example})")
    return True


def check_dex(dom: dict) -> bool:
    """Devuelve False solo si la red falla. Que una coin nueva no este
    indexada todavia es normal y no bloquea el monitor."""
    from bot.outcome_tracker import dex_reachable, fetch_dex_batch

    if not dex_reachable():
        bad(
            "DexScreener no responde (sin internet, VPN o bloqueo)",
            "El desenlace independiente no funcionara. Arregla la conexion antes de monitorizar.",
        )
        return False
    ok("DexScreener responde")

    mints = valid_mints((dom.get("cards") or []))[:10]
    if not mints:
        return True
    found = {k: v for k, v in fetch_dex_batch(mints).items() if v["mc"] > 0}
    if found:
        m, d = next(iter(found.items()))
        ok(f"{len(found)}/{len(mints)} monedas ya indexadas (ejemplo MC=${d['mc']:,.0f})")
    else:
        warn(
            f"0 de {len(mints)} monedas indexadas ahora mismo",
            "Normal en monedas de menos de 2 minutos. El monitor las recogera cuando DexScreener las liste.",
        )
    return True


def check_port(port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        busy = s.connect_ex(("127.0.0.1", port)) == 0
    if busy:
        ok(f"El panel ya esta escuchando en :{port} (se reutiliza, no se duplica)")
    else:
        ok(f"Puerto {port} libre para el panel")


def main() -> int:
    ap = argparse.ArgumentParser(description="Comprobacion previa de conexion con Padre.")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--url-contains", type=str, default="trenches")
    ap.add_argument("--panel-port", type=int, default=8765)
    args = ap.parse_args()

    critical = 0
    print("=" * 70)
    print("  COMPROBACION PREVIA - TAOUFIX MONITOR")
    print("=" * 70)

    print("\n[1/5] Chrome con depuracion")
    if not check_cdp(args.port):
        critical += 1
        print(f"\nRESULTADO: NO LISTO ({critical} fallo critico)")
        return 1

    print("\n[2/5] Pestana de Padre")
    target = check_tab(args.port, args.url_contains)
    if target is None:
        critical += 1
        print(f"\nRESULTADO: NO LISTO ({critical} fallo critico)")
        return 1

    print("\n[3/5] Lectura de la pagina")
    dom = check_dom(target)
    if dom is None:
        critical += 1
        print(f"\nRESULTADO: NO LISTO ({critical} fallo critico)")
        return 1

    print("\n[4/5] Flujo real de datos de Padre")
    if not check_live(target, dom):
        critical += 1

    print("\n[5/5] Desenlace independiente (DexScreener)")
    if not check_dex(dom):
        critical += 1

    print("\nPuerto del panel:")
    check_port(args.panel_port)

    print("\n" + "=" * 70)
    if critical:
        print(f"  RESULTADO: NO LISTO ({critical} fallo critico)")
        print("=" * 70)
        return 1
    print("  RESULTADO: LISTO PARA MONITORIZAR")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
