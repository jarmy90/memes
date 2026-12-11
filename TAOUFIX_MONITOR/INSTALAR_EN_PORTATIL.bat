@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================================================
echo   TAOUFIX MONITOR - Instalador 1-Click para Portatil Windows
echo ========================================================================
echo(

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
    echo     IMPORTANTE: marca "Add python.exe to PATH" al instalar.
    pause
    exit /b 1
)

echo [1/2] Python detectado: %PYEXE%
%PYEXE% --version
echo(
echo [2/2] Instalando librerias necesarias...
%PYEXE% -m pip install --upgrade pip
%PYEXE% -m pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [!] Error instalando dependencias. Revisa tu conexion o Python.
    pause
    exit /b 1
)

echo(
echo ========================================================================
echo   INSTALACION COMPLETADA
echo ========================================================================
echo(
echo Siguientes pasos:
echo   1. Doble clic en INICIAR_MONITOR.bat
echo   2. La primera vez, inicia sesion en trade.padre.gg en la ventana de Chrome.
echo   3. Deja la pestana de TRENCHES delante.
echo   4. En Energia de Windows pon "Suspender: Nunca" mientras este enchufado.
echo(
pause
