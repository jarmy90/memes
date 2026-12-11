"""Diagnostico: por que la edad de las monedas sale "no verificada".

Hace tres cosas:
  1. Cuenta cuantas monedas del radar tienen la edad verificada.
  2. Espera un minuto y mira si las monedas sin edad se rellenan solas.
     llegan las fechas (deployedAt / createdAt), que son las que dan la edad.
  3. Dice que hacer con el resultado.

Uso:  py -3 scripts\\diagnose_age.py
      py -3 scripts\\diagnose_age.py --port 8765 --cdp-port 9222
"""

from __future__ import annotations

import argparse
import asyncio
import json
import urllib.request


def _get_json(url: str, timeout: float = 8.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


async def _scan_flow(cdp_port: int, seconds: float = 20.0) -> dict:
    """Abre una pestana de Padre y cuenta las monedas que traen fecha.

    No se usa la pestana que ya lee el panel: Chrome solo admite un cliente
    por pestana. Se abre una nueva y se cierra al terminar.
    """
    import websockets

    ver = _get_json(f"http://127.0.0.1:{cdp_port}/json/version")
    browser_ws = str(ver["webSocketDebuggerUrl"])
    tokens: dict[str, dict] = {}
    frames = 0
    target_id = ""

    async with websockets.connect(browser_ws, max_size=8 * 1024 * 1024) as bws:
        await bws.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Target.createTarget",
                    "params": {"url": "about:blank", "background": True},
                }
            )
        )
        while True:
            msg = json.loads(await asyncio.wait_for(bws.recv(), timeout=6.0))
            if msg.get("id") == 1:
                target_id = str((msg.get("result") or {}).get("targetId") or "")
                break

    if not target_id:
        return {"frames": 0, "tokens": 0, "con_fecha": 0, "error": "sin pestana"}

    tabs = _get_json(f"http://127.0.0.1:{cdp_port}/json")
    tab = next((t for t in tabs if t.get("id") == target_id), None)
    tab_ws_url = str((tab or {}).get("webSocketDebuggerUrl") or "")

    try:
        async with websockets.connect(tab_ws_url, max_size=16 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
            await ws.send(
                json.dumps(
                    {
                        "id": 2,
                        "method": "Page.navigate",
                        "params": {"url": "https://trade.padre.gg/trenches"},
                    }
                )
            )
            end = asyncio.get_event_loop().time() + seconds
            while asyncio.get_event_loop().time() < end:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                except asyncio.TimeoutError:
                    continue
                msg = json.loads(raw)
                if msg.get("method") != "Network.webSocketFrameReceived":
                    continue
                frames += 1
                data = str(
                    (msg.get("params") or {}).get("response", {}).get("payloadData") or ""
                )
                if "deployed" not in data and "createdAt" not in data:
                    continue
                try:
                    obj = json.loads(data)
                except Exception:  # noqa: BLE001
                    continue
                stack = [obj]
                while stack:
                    node = stack.pop()
                    if isinstance(node, dict):
                        mint = node.get("address") or node.get("mint") or node.get("tokenAddress")
                        if isinstance(mint, str) and mint:
                            info = tokens.setdefault(
                                mint, {"deployedAt": False, "createdAt": False}
                            )
                            if node.get("deployedAt"):
                                info["deployedAt"] = True
                            if node.get("createdAt"):
                                info["createdAt"] = True
                        stack.extend(node.values())
                    elif isinstance(node, list):
                        stack.extend(node)
    finally:
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{cdp_port}/json/close/{target_id}", timeout=3
            ).read()
        except Exception:  # noqa: BLE001
            pass

    con_fecha = sum(1 for v in tokens.values() if v["deployedAt"] or v["createdAt"])
    return {"frames": frames, "tokens": len(tokens), "con_fecha": con_fecha}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--cdp-port", type=int, default=9222)
    ap.add_argument("--seconds", type=float, default=20.0)
    args = ap.parse_args()

    print("=" * 70)
    print("  DIAGNOSTICO DE EDAD DE LAS MONEDAS")
    print("=" * 70)

    print("\n[1/3] RADAR DEL PANEL")
    try:
        state = _get_json(f"http://127.0.0.1:{args.port}/api/state")
    except Exception as e:  # noqa: BLE001
        print(f"  [ERROR] El panel no responde en :{args.port} ({type(e).__name__}).")
        print("          Arranca INICIAR_MONITOR.bat y repite.")
        return 1
    radar = state.get("radar") or []
    if not radar:
        print("  [ERROR] El radar esta vacio. Espera 1 minuto y repite.")
        return 1
    ok = [r for r in radar if r.get("age_verified") is not False]
    bad = [r for r in radar if r.get("age_verified") is False]
    print(f"  monedas en el radar: {len(radar)}")
    print(f"  con edad verificada: {len(ok)}")
    print(f"  SIN edad verificada: {len(bad)}")
    muestra = bad[0] if bad else ok[0]
    print(
        f"  ejemplo: {muestra.get('symbol')}  edad={muestra.get('age_min')} "
        f"verificada={muestra.get('age_verified')}"
    )

    print(f"\n[2/3] ESPERA DE {int(args.seconds)} s: ¿se rellenan solas?")
    pendientes = {r.get("address") for r in bad if r.get("address")}
    if not pendientes:
        print("  No habia monedas pendientes. Nada que comprobar.")
        resueltas = 0
    else:
        import time

        resueltas = 0
        t0 = time.time()
        while time.time() - t0 < args.seconds:
            time.sleep(10)
            try:
                st2 = _get_json(f"http://127.0.0.1:{args.port}/api/state")
            except Exception:  # noqa: BLE001
                continue
            vivas = {r.get("address"): r for r in (st2.get("radar") or [])}
            resueltas = sum(
                1
                for m in pendientes
                if (vivas.get(m) or {}).get("age_verified") is True
            )
            print(
                f"  {int(time.time() - t0):>3}s: {resueltas} de {len(pendientes)} "
                f"ya tienen edad verificada"
            )

    print("\n[3/3] CONCLUSION")
    if pendientes and resueltas == 0:
        print("  La edad NO se rellena. Es un fallo y hay que investigarlo.")
        print("  Copia esta salida y mandala.")
    elif pendientes and resueltas == len(pendientes):
        print("  La edad se rellena sola en menos de un minuto. Todo correcto.")
        print("  El aviso 'Edad aun no verificada' es normal en monedas recien vistas.")
    else:
        print(f"  Se rellenan {resueltas} de {len(pendientes)}. Normal: las mas nuevas")
        print("  tardan un poco mas. Vuelve a ejecutar este diagnostico en 5 minutos.")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
