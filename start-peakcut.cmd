@echo off
rem PeakCut: nyalakan server (kalau belum jalan), lalu buka dashboard di jendela sendiri.
rem Double-click file ini. Tidak perlu terminal.
cd /d "%~dp0"

where pythonw >nul 2>&1
if errorlevel 1 (
  echo Python tidak ditemukan di PATH.
  echo Pasang Python 3.10 atau lebih baru dulu, lalu coba lagi.
  pause
  exit /b 1
)

start "" pythonw -m studio.launch
exit /b 0
