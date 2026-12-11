param(
    [int]$Port = 9222,
    [string]$ProfileDir = "$env:LOCALAPPDATA\ChromePadreBot",
    [string]$Url = "https://trade.padre.gg/trenches"
)

# Abre Chrome con el canal de depuracion (CDP) que usa el bot.
# Perfil propio y persistente: la sesion de Padre se guarda entre reinicios,
# asi solo hay que iniciar sesion la primera vez.

$chromePaths = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$edgePaths = @(
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
)

$chromeExe = ($chromePaths + $edgePaths) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $chromeExe) {
    Write-Host "[!] No encuentro Chrome ni Edge en este portatil." -ForegroundColor Red
    Write-Host "    Instala Google Chrome: https://www.google.com/chrome/" -ForegroundColor Yellow
    exit 1
}

if (-not (Test-Path $ProfileDir)) {
    New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
}

Write-Host "Chrome: $chromeExe" -ForegroundColor DarkGray
Write-Host "Perfil del bot: $ProfileDir" -ForegroundColor DarkGray
Write-Host "Puerto de depuracion: $Port" -ForegroundColor DarkGray
Write-Host "Si es la primera vez, inicia sesion en trade.padre.gg en la ventana que se abre." -ForegroundColor Yellow
Write-Host "Deja la pestana de Trenches delante y vuelve a la ventana negra." -ForegroundColor Yellow

# Los tres argumentos de rendimiento son obligatorios: sin ellos Chrome frena
# las pestanas en segundo plano y la ficha de la moneda no llega a cargar la
# lista de holders. Eso producia auditorias vacias.
Start-Process -FilePath $chromeExe -ArgumentList @(
    "--remote-debugging-port=$Port",
    "--remote-allow-origins=*",
    "--user-data-dir=$ProfileDir",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-popup-blocking",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
    $Url
)
