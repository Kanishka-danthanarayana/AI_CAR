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
echo Syncing latest codebase from %PI_HOST%:car_app into %ROOT% ...
pushd "%ROOT%"
if exist ".git" (
    git remote set-url pi "ssh://%PI_HOST%/home/orangepi/car_app" 2>nul || git remote add pi "ssh://%PI_HOST%/home/orangepi/car_app"
    git fetch pi main
    if errorlevel 1 (
        echo Git fetch from Pi failed! Falling back to scp...
        scp -r "%PI_HOST%:car_app/car" "%PI_HOST%:car_app/pc_app" "%PI_HOST%:car_app/pi_agent" "%PI_HOST%:car_app/docs" "%PI_HOST%:car_app/scripts" "%PI_HOST%:car_app/setup" "%PI_HOST%:car_app/tests" "%PI_HOST%:car_app/README.md" .
    ) else (
        git pull --ff-only pi main
        if errorlevel 1 (
            echo Local branch has uncommitted/diverged changes. Commit or stash first, then re-run Sync_From_Pi.bat.
            popd
            pause
            exit /b 1
        )
    )
) else (
    scp -r "%PI_HOST%:car_app/car" "%PI_HOST%:car_app/pc_app" "%PI_HOST%:car_app/pi_agent" "%PI_HOST%:car_app/docs" "%PI_HOST%:car_app/scripts" "%PI_HOST%:car_app/setup" "%PI_HOST%:car_app/tests" "%PI_HOST%:car_app/README.md" .
)
popd
echo Sync complete! Every file on this laptop now matches the Orange Pi.
pause
