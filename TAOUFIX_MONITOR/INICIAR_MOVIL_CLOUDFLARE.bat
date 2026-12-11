@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================================================
echo   TAOUFIX BOT - Acceso Movil Seguro via Cloudflare Tunnel (HTTPS)
echo   Usuario/Pass configurados en .env (DASHBOARD_REMOTE_USER / PASS)
echo ========================================================================
echo(

netstat -ano | findstr ":8765 " | findstr "LISTENING" >nul
if %errorlevel% neq 0 (
    echo [!] El Dashboard NO esta corriendo en http://127.0.0.1:8765.
    echo     Ejecuta primero INICIAR_MONITOR.bat y vuelve a abrir este script.
    echo(
    pause
    exit /b 1
)

if not exist "%~dp0scripts\cloudflared.exe" (
    echo [!] No se encuentra scripts\cloudflared.exe
    echo     Descargalo de https://github.com/cloudflare/cloudflared/releases (cloudflared-windows-amd64.exe)
    echo     y guardalo como scripts\cloudflared.exe
    echo(
    pause
    exit /b 1
)

if not exist "%~dp0.env" (
    echo [!] No existe .env (solo hace falta para ver el panel desde el movil).
    echo     Copia .env.example a .env y pon usuario y contrasena.
    echo(
    pause
    exit /b 1
)

echo Credenciales actuales en .env:
findstr /b "DASHBOARD_REMOTE_" "%~dp0.env"
echo(
echo Iniciando tunel HTTPS seguro... (Copia la URL https://....trycloudflare.com en tu movil)
echo Cierra esta ventana cuando ya no necesites ver el bot desde el movil.
echo(

"%~dp0scripts\cloudflared.exe" tunnel --url http://127.0.0.1:8765 --no-autoupdate
pause
