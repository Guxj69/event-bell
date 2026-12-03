@echo off
rem Raise WMI event-subscription quota. Double-click this file; approve the UAC prompt.
setlocal
net session >nul 2>&1
if errorlevel 1 (
    echo Requesting administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0set-wmi-quota.ps1"
