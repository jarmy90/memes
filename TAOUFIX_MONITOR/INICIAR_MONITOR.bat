@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

set "CDP=9222"
set "PANEL=8765"
if not exist "%~dp0data" mkdir "%~dp0data" >nul 2>&1

echo ========================================================================
echo   TAOUFIX - MONITOR DE COINS (solo lectura, sin wallet)
echo   1. Python  2. Librerias  3. Chrome  4. Verificacion  5. Panel
echo ========================================================================
echo(

REM ---------- 1. Buscar Python ----------
echo [1/5] Buscando Python...
set "PYEXE="
where py >nul 2>&1
if %errorlevel% equ 0 set "PYEXE=py -3"
if not defined PYEXE (
    where python >nul 2>&1
    if !errorlevel! equ 0 set "PYEXE=python"
)
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not defined PYEXE if exist "%USERPROFILE%\miniconda3\python.exe" set "PYEXE=%USERPROFILE%\miniconda3\python.exe"

if not defined PYEXE (
    echo [!] No encuentro Python 3 en este portatil.
    echo     Descargalo de https://www.python.org/downloads/
    echo     Marca "Add python.exe to PATH" al instalar.
    echo(
    pause
    exit /b 1
)
echo     Python: %PYEXE%
%PYEXE% --version
if %errorlevel% neq 0 (
    echo [!] Ese Python no funciona. Reinstalalo marcando "Add to PATH".
    pause
    exit /b 1
)

REM ---------- 2. Dependencias ----------
echo(
echo [2/5] Comprobando librerias...
%PYEXE% -c "import fastapi, uvicorn, websockets, msgpack, requests, dotenv, solders, pydantic" >nul 2>&1
if %errorlevel% neq 0 (
    echo     Faltan librerias. Instalando desde requirements.txt...
    %PYEXE% -m pip install --upgrade pip
    %PYEXE% -m pip install -r requirements.txt
    if !errorlevel! neq 0 (
        echo [!] Fallo la instalacion. Revisa internet o permisos.
        pause
        exit /b 1
    )
) else (
    echo     Librerias OK.
)

REM ---------- 3. Chrome con depuracion ----------
echo(
echo [3/5] Comprobando Chrome con depuracion en puerto %CDP%...
set "CHROME_UP=0"
netstat -ano | findstr ":%CDP% " | findstr "LISTENING" >nul
if %errorlevel% equ 0 set "CHROME_UP=1"
if "!CHROME_UP!"=="0" (
    echo     Abriendo Chrome del bot en https://trade.padre.gg/trenches ...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launch_chrome_debug.ps1" -Port %CDP% -Url "https://trade.padre.gg/trenches"
    timeout /t 8 /nobreak >nul
) else (
    echo     Chrome ya estaba abierto con depuracion.
)

REM ---------- 4. Verificacion real ----------
echo(
echo [4/5] Verificando conexion con tu pagina de Trenches...
%PYEXE% -m bot.preflight --port %CDP% --url-contains trenches --panel-port %PANEL%
if %errorlevel% neq 0 (
    echo ----------------------------------------------------------------------
    echo  NO SE PUEDE MONITORIZAR TODAVIA.
    echo  Mira el punto marcado [FALLA] arriba. Lo mas comun:
    echo    - Inicia sesion en trade.padre.gg en la ventana de Chrome del bot.
    echo    - Deja la pestana de TRENCHES delante, no dentro de una moneda.
    echo    - Tus filtros deben dejar ver monedas: MC 5K, Vol5m 5K y Liq 5K.
    echo  Despues ejecuta otra vez INICIAR_MONITOR.bat.
    echo ----------------------------------------------------------------------
    pause
    exit /b 1
)

REM ---------- 5. Panel ----------
echo(
netstat -ano | findstr ":%PANEL% " | findstr "LISTENING" >nul
if %errorlevel% equ 0 (
    echo [5/5] El panel ya estaba activo. Abriendo http://127.0.0.1:%PANEL% ...
    start "" "http://127.0.0.1:%PANEL%"
    echo No se abre una segunda copia.
    timeout /t 4 /nobreak >nul
    exit /b 0
)

echo [5/5] Arrancando panel en http://127.0.0.1:%PANEL% ...
echo     Datos: data\research.db  y  data\independent_outcomes.db
echo     NO CIERRES ESTA VENTANA mientras monitorizas.
echo(
if not defined SKIP_BROWSER start "" /b cmd /c "timeout /t 6 /nobreak >nul & start http://127.0.0.1:%PANEL%"
%PYEXE% -m bot.dashboard --live --port %PANEL% --cdp-port %CDP%

echo(
echo [!] El panel se ha detenido. Mira los mensajes de arriba si hubo error.
pause
