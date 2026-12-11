"""Auditoria en vivo del monitor. Funciona en PowerShell sin curl.

Uso:
    py -3 scripts/audit_live.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "http://127.0.0.1:8765/api/state"
RES = ROOT / "data" / "research.db"
IND = ROOT / "data" / "independent_outcomes.db"


def get_state() -> dict | None:
    try:
        with urllib.request.urlopen(API, timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print(f"  [FALLA] No responde el panel en {API} ({type(e).__name__})")
        print("          Abre INICIAR_MONITOR.bat y espera a 'LISTO PARA MONITORIZAR'.")
        return None


def check_panel(st: dict) -> bool:
    print("\n[1/5] PANEL Y CONEXION")
    conn = st.get("connection_status", {})
    ok = True
    if conn.get("connected"):
        print(f"  [OK] Conectado a Padre: {conn.get('target_url', '')[:60]}")
    else:
        print(f"  [FALLA] Sin conexion: {conn.get('last_error') or 'sin detalle'}")
        ok = False
    frames = int(conn.get("frames_received") or 0)
    print(f"  [{'OK' if frames > 0 else 'FALLA'}] Mensajes de Padre recibidos: {frames}")
    radar = st.get("radar") or []
    print(f"  [{'OK' if radar else 'AVISO'}] Monedas en el radar ahora: {len(radar)}")
    return ok


def check_auditor(st: dict) -> bool:
    print("\n[2/5] AUDITOR DE 50 WALLETS (Bloque 3)")
    aud = st.get("connection_status", {}).get("auditor")
    if not aud:
        print("  [AVISO] El panel corre con la version anterior (sin contadores).")
        print("          Cierra la ventana negra y abre INICIAR_MONITOR.bat.")
        return False
    att = int(aud.get("attempted") or 0)
    comp = int(aud.get("completed") or 0)
    rate = round(comp / att * 100.0, 1) if att else 0.0
    print(f"  Intentos: {att}   Completadas: {comp} ({rate}%)")
    print(f"  Vacias: {aud.get('empty')}   Timeout: {aud.get('timeout')}   Errores: {aud.get('error')}")
    print(f"  En cola: {aud.get('queued')}/{aud.get('queue_max')}   En curso: {aud.get('in_progress')}")
    closed = aud.get("orphan_tabs_closed")
    if closed is not None:
        print(f"  Pestanas huerfanas cerradas: {closed}")
    print(f"  Auditores activos: {aud.get('workers')}   Ultima: {aud.get('last_symbol') or '-'}")
    if aud.get("last_error"):
        print(f"  Ultimo mensaje: {aud['last_error']}")
    reasons = aud.get("empty_reasons") or {}
    if reasons:
        txt = "  ".join(f"{k}={v}" for k, v in reasons.items())
        print(f"  Motivos de vacias: {txt}")
    good = comp > 0 and rate >= 70.0
    print(f"  [{'OK' if good else 'AVISO'}] {'Ritmo correcto' if good else 'Ritmo bajo: mira vacias/timeout'}")
    return good


def check_onchain(st: dict) -> bool:
    print("\n[3/5] HOLDERS DESDE FUERA DE PADRE (Bloque 3 alternativo)")
    oc = st.get("onchain_auditor")
    if not oc:
        print("  [AVISO] El panel corre con la version anterior (sin este dato).")
        print("          Cierra la ventana negra y abre INICIAR_MONITOR.bat.")
        return False
    done = int(oc.get("done") or 0)
    failed = int(oc.get("failed") or 0)
    total = done + failed
    rate = round(done / total * 100.0, 1) if total else 0.0
    print(f"  Consultas buenas: {done}   Fallidas: {failed} ({rate}% buenas)")
    print(f"  En cola: {oc.get('queued')}   En curso: {oc.get('pending')}")
    if oc.get("last_error"):
        print(f"  Ultimo mensaje: {oc['last_error']}")
    with_oc = sum(1 for r in (st.get("radar") or []) if r.get("oc_total_holders"))
    radar_n = len(st.get("radar") or [])
    if radar_n:
        print(f"  Monedas del radar con holders de fuera: {with_oc} de {radar_n}")
    if total == 0:
        # Apagada a proposito: la fuente principal es Padre. No es un fallo.
        print("  [OK] Apagada (solo Padre). Se activa con ONCHAIN_FALLBACK=1")
        return True
    good = done > 0 and rate >= 70.0
    print(f"  [{'OK' if good else 'AVISO'}] {'Fuente externa funcionando' if good else 'Fuente externa lenta o fallando'}")
    return good


def check_dbs() -> None:
    now = time.time()
    print("\n[4/5] FRESCURA DE DATOS")
    if RES.exists():
        con = sqlite3.connect(f"file:{RES}?mode=ro", uri=True, timeout=10)
        last = con.execute("SELECT MAX(last_ts) FROM observations").fetchone()[0]
        n5 = con.execute("SELECT COUNT(*) FROM observations WHERE t0>=?", (now - 300,)).fetchone()[0]
        con.close()
        age = round(now - float(last), 1) if last else -1
        print(f"  Padre: ultimo dato hace {age}s | observaciones ultimos 5 min: {n5}")
        print(f"  [{'OK' if 0 <= age <= 30 else 'AVISO'}] {'Flujo vivo' if 0 <= age <= 30 else 'Flujo lento o parado'}")
    else:
        print("  [FALLA] No existe data/research.db")
    if IND.exists():
        con = sqlite3.connect(f"file:{IND}?mode=ro", uri=True, timeout=10)
        last = con.execute("SELECT MAX(ts) FROM ticks").fetchone()[0]
        n1 = con.execute("SELECT COUNT(*) FROM ticks WHERE ts>=?", (now - 60,)).fetchone()[0]
        mints = con.execute("SELECT COUNT(*) FROM mints").fetchone()[0]
        con.close()
        age = round(now - float(last), 1) if last else -1
        print(f"  Desenlace: ultimo tick hace {age}s | ticks ultimo minuto: {n1} | monedas: {mints}")
        print(f"  [{'OK' if 0 <= age <= 40 else 'AVISO'}] {'Flujo vivo' if 0 <= age <= 40 else 'Flujo lento o parado'}")
    else:
        print("  [FALLA] No existe data/independent_outcomes.db")


def check_coverage() -> None:
    print("\n[5/5] COBERTURA DE LOS 4 FILTROS (ultimas 2h)")
    if not RES.exists():
        return
    now = time.time()
    con = sqlite3.connect(f"file:{RES}?mode=ro", uri=True, timeout=10)
    cur = con.cursor()
    base = "FROM observations WHERE t0>=? AND mc_0>=5000 AND vol_5m_0>=5000 AND liq_0>=2000"
    tot = cur.execute("SELECT COUNT(DISTINCT address) " + base, (now - 7200,)).fetchone()[0]
    aud = cur.execute(
        "SELECT COUNT(DISTINCT address) " + base + " AND wallets_audited_0>=5", (now - 7200,)
    ).fetchone()[0]
    pct = round(aud / max(tot, 1) * 100.0, 1)
    print(f"  Monedas que pasan tus filtros: {tot}")
    print(f"  Con 50 wallets auditadas: {aud} ({pct}%)")
    print(f"  [{'OK' if pct >= 90 else 'AVISO'}] {'Cobertura valida' if pct >= 90 else 'Aun baja: objetivo 90%'}")
    print("  Por franja:")
    for s, n, a in cur.execute(
        """SELECT session_bucket_0, COUNT(DISTINCT address),
                  COUNT(DISTINCT CASE WHEN wallets_audited_0>=5 THEN address END)
           FROM observations WHERE t0>=? GROUP BY 1 ORDER BY 2 DESC""",
        (now - 7200,),
    ):
        print(f"    {s:<18} monedas={n:<5} con50W={a}")
    con.close()


def check_errors(st: dict) -> None:
    print("\n[ERRORES Y AVISOS]")
    conn = st.get("connection_status", {})
    sol = st.get("solana", {}) or {}
    print(f"  Ultimo error del lector: {conn.get('last_error') or 'ninguno'}")
    print(f"  Ejecutor: {sol.get('execution_mode', '?')} | kill switch: {sol.get('kill_switch', '?')}")
    print("  (El monitor es solo lectura. No se envia ninguna orden real.)")


def main() -> int:
    print("=" * 70)
    print("  AUDITORIA EN VIVO - TAOUFIX MONITOR")
    print("=" * 70)
    st = get_state()
    if st is None:
        return 1
    ok_panel = check_panel(st)
    ok_aud = check_auditor(st)
    ok_oc = check_onchain(st)
    check_dbs()
    check_coverage()
    check_errors(st)
    print("\n" + "=" * 70)
    if ok_panel and ok_aud:
        print("  RESULTADO: FUNCIONANDO CORRECTAMENTE")
    elif ok_panel:
        print("  RESULTADO: CAPTURA OK, AUDITORIA CON AVISOS")
    else:
        print("  RESULTADO: REVISAR CONEXION CON PADRE")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
