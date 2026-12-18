@echo off
setlocal
set "PI_IP=%~1"
for /f "usebackq delims=" %%I in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0find_pi.ps1" "%PI_IP%"`) do set "PI_IP=%%I"

if "%PI_IP%"=="" (
    set /p "PI_IP=Orange Pi not auto-detected. Enter Pi IP (e.g. 192.168.8.38): "
)
if "%PI_IP%"=="" exit /b 1

set "PI_HOST=orangepi@%PI_IP%"
set "EDGE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

echo Starting Orange Pi AI Car controller on %PI_IP% ...
powershell -NoProfile -Command "$ok=$false;try{$t=(ssh -o BatchMode=yes -o ConnectTimeout=4 %PI_HOST% 'tr -d \"\r\n\" < /home/orangepi/car_app/config/agent_token' 2>$null);if($t){$r=Invoke-RestMethod -Uri 'http://%PI_IP%:8765/car/start' -Method Post -Headers @{'X-Car-Token'=$t;'Content-Type'='application/json'} -Body '{\"mode\":\"idle\"}' -TimeoutSec 15;if($r.ok){$ok=$true}}}catch{};if(-not $ok){exit 1}"
if errorlevel 1 (
    start "OrangePi AI Car Server" cmd /k ssh -t %PI_HOST% "cd ~/car_app && .venv/bin/python -u -m car.brain --mode idle"
)

echo Waiting for web server on %PI_IP%:8080 ...
powershell -NoProfile -Command "for($i=0;$i -lt 60;$i++){try{$c=New-Object System.Net.Sockets.TcpClient;$ar=$c.BeginConnect('%PI_IP%',8080,$null,$null);if($ar.AsyncWaitHandle.WaitOne(400,$false)){$c.EndConnect($ar);$c.Close();exit 0};$c.Close()}catch{};Start-Sleep -Milliseconds 500};exit 1"

for /f "usebackq delims=" %%U in (`powershell -NoProfile -Command "$c=New-Object System.Net.Sockets.TcpClient;$ar=$c.BeginConnect('%PI_IP%',8443,$null,$null);if($ar.AsyncWaitHandle.WaitOne(500,$false)){$c.EndConnect($ar);$c.Close();'https://%PI_IP%:8443/'}else{$c.Close();'http://%PI_IP%:8080/'}"`) do set "URL=%%U"
if exist "%EDGE%" (
    start "" "%EDGE%" --app=%URL% --start-maximized
) else (
    start "" "%URL%"
)
