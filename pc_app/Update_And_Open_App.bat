@echo off
setlocal
set "ROOT=%~dp0.."
set "PI_IP=%~1"
for /f "usebackq delims=" %%I in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0find_pi.ps1" "%PI_IP%"`) do set "PI_IP=%%I"

if "%PI_IP%"=="" (
    set /p "PI_IP=Orange Pi not auto-detected. Enter Pi IP (e.g. 192.168.8.38): "
)
if "%PI_IP%"=="" exit /b 1

set "PI_HOST=orangepi@%PI_IP%"
echo WARNING: Only use Update_And_Open_App.bat after syncing this PC via Sync_From_Pi.bat or git pull.
echo Pressing Ctrl+C cancels; any key continues deploying from %ROOT% to %PI_IP%.
pause

echo [1/3] Uploading updated car, pc_app, and config files to %PI_IP% ...
pushd "%ROOT%"
scp -r car pc_app pi_agent docs scripts setup tests README.md %PI_HOST%:car_app/
popd
if errorlevel 1 (
    echo Upload failed!
    pause
    exit /b 1
)

echo [2/3] Restarting car controller on %PI_IP% ...
powershell -NoProfile -Command "$t=(ssh -o BatchMode=yes -o ConnectTimeout=4 %PI_HOST% 'tr -d \"\r\n\" < /home/orangepi/car_app/config/agent_token' 2>$null);if($t){Invoke-RestMethod -Uri 'http://%PI_IP%:8765/car/stop' -Method Post -Headers @{'X-Car-Token'=$t} -TimeoutSec 20|Out-Null;Start-Sleep -Seconds 1;Invoke-RestMethod -Uri 'http://%PI_IP%:8765/car/start' -Method Post -Headers @{'X-Car-Token'=$t;'Content-Type'='application/json'} -Body '{\"mode\":\"idle\"}' -TimeoutSec 20|Out-Null}else{exit 1}"
if errorlevel 1 (
    start "OrangePi AI Car Server" cmd /k ssh -t %PI_HOST% "pkill -f 'car\.brain' 2>/dev/null; sleep 1; cd ~/car_app && .venv/bin/python -u -m car.brain --mode idle"
)

echo [3/3] Opening PC App...
call "%~dp0Open_Car_App.bat" "%PI_IP%"
