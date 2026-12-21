@echo off
rem PeakCut versi "debug": server jalan di jendela ini, jadi pesan dan error-nya terlihat.
rem Pakai ini kalau PeakCut tidak mau menyala lewat start-peakcut.cmd.
cd /d "%~dp0"
title PeakCut (log)

python -m studio.server

echo.
echo Server berhenti. Salin pesan di atas kalau perlu bantuan.
pause
