@echo off
rem One-click control window for the background outreach dashboard (Start / Stop / Open dashboard / status).
rem With arguments it runs in this console instead, for example:  outreach-control.cmd -Action Status
if "%~1"=="" start "" powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0outreach-control.ps1" & exit /b 0
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0outreach-control.ps1" %*
