@echo off
setlocal
set "PI_IP=%~1"
for /f "usebackq delims=" %%I in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0find_pi.ps1" "%PI_IP%"`) do set "PI_IP=%%I"

if "%PI_IP%"=="" (
    set /p "PI_IP=Orange Pi not auto-detected. Enter Pi IP (e.g. 192.168.8.38): "
)
if "%PI_IP%"=="" exit /b 1

for /f "usebackq delims=" %%U in (`powershell -NoProfile -Command "$c=New-Object System.Net.Sockets.TcpClient;$ar=$c.BeginConnect('%PI_IP%',8443,$null,$null);if($ar.AsyncWaitHandle.WaitOne(500,$false)){$c.EndConnect($ar);$c.Close();'https://%PI_IP%:8443/'}else{$c.Close();'http://%PI_IP%:8080/'}"`) do set "URL=%%U"
set "EDGE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
echo Opening PC Car App at %URL% ...
if exist "%EDGE%" (
    start "" "%EDGE%" --app=%URL% --start-maximized
) else (
    start "" "%URL%"
)
