"""Construye TAOUFIX_MONITOR_LAPTOP.zip copiando todo lo que hace falta.

Copia el arbol completo de bot/, scripts/ y los documentos, y deja fuera
SIEMPRE: .env, keys.env, bases de datos, __pycache__ y .pyc.

Uso:  py -3 scripts/build_package.py
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAGE = ROOT / "dist" / "TAOUFIX_MONITOR"
OUT = ROOT / "TAOUFIX_MONITOR_LAPTOP.zip"

TOP_FILES = [
    "requirements.txt",
    "DOSSIER_METODO_TAOUFIX.md",
    "MODELO_PROBABILISTICO.md",
    "FASE1_MONITOR_PERFECTO.md",
    "LEEME_PORTATIL.txt",
    "CONVERSACION_COMPLETA.txt",
    "PROMPT_AUDITORIA.txt",
    "INSTALAR_EN_PORTATIL.bat",
    "INICIAR_MONITOR.bat",
    "INICIAR_MOVIL_CLOUDFLARE.bat",
]

SKIP_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".log", ".zip"}
# cloudflared.exe son 54 MB y solo hace falta para ver el panel desde el movil.
# El .bat explica donde descargarlo.
SKIP_NAMES = {
    ".env",
    "keys.env",
    "research.db",
    "independent_outcomes.db",
    "cloudflared.exe",
}


def _copy_tree(src: Path, dst: Path) -> int:
    n = 0
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix in SKIP_SUFFIXES or p.name in SKIP_NAMES:
            continue
        if "__pycache__" in p.parts:
            continue
        target = dst / p.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        n += 1
    return n


def main() -> int:
    if STAGE.parent.exists():
        shutil.rmtree(STAGE.parent)
    STAGE.mkdir(parents=True)

    files = 0
    for folder in ("bot", "scripts"):
        files += _copy_tree(ROOT / folder, STAGE / folder)

    for name in TOP_FILES:
        src = ROOT / name
        if src.exists():
            shutil.copy2(src, STAGE / name)
            files += 1
        else:
            print(f"[AVISO] No existe {name}")

    (STAGE / "data").mkdir(parents=True, exist_ok=True)
    (STAGE / "data" / ".keep").write_text("placeholder", encoding="utf-8")

    missing = [n for n in TOP_FILES if not (STAGE / n).exists()]
    if not (STAGE / "bot" / "config.json").exists():
        print("[ERROR] Falta bot/config.json")
        return 1
    if not (STAGE / "bot" / "static" / "index.html").exists():
        print("[ERROR] Falta bot/static/index.html")
        return 1
    if missing:
        print(f"[ERROR] Faltan archivos: {missing}")
        return 1

    if OUT.exists():
        OUT.unlink()
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(STAGE.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(STAGE.parent))

    # Revisar que no se haya colado nada sensible.
    leaks = []
    with zipfile.ZipFile(OUT) as zf:
        for name in zf.namelist():
            base = Path(name).name
            if base in SKIP_NAMES or name.endswith(".db"):
                leaks.append(name)
    shutil.rmtree(STAGE.parent)

    size_kb = round(OUT.stat().st_size / 1024)
    print(f"{files} archivos -> {OUT.name} ({size_kb} KB)")
    if leaks:
        print(f"[ERROR] Fuga de datos: {leaks}")
        return 1
    print("Sin .env, sin keys, sin bases de datos. OK")
    print("Sin cloudflared.exe (54 MB): el .bat de movil dice donde bajarlo.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
