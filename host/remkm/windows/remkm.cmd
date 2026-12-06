@echo off
rem remkm: clipboard sharing with the local PC (starts clip.ps1 and returns at once).
rem Run in %TEMP% so that this drive can be ejected while the script is running.
start "remkm clip" /d "%TEMP%" powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File "%~dp0clip.ps1"
