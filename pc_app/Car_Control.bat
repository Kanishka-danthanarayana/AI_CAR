@echo off
rem Double-click to open Car Control. Needs Python 3 for Windows (python.org).
where pyw >nul 2>nul && (start "" pyw -3 "%~dp0CarControl.pyw" & exit /b)
where pythonw >nul 2>nul && (start "" pythonw "%~dp0CarControl.pyw" & exit /b)
echo Python 3 is not installed. Get it from https://www.python.org/downloads/windows/
echo (tick "Add python.exe to PATH" during install), then run this file again.
pause
