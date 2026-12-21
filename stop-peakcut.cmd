@echo off
rem PeakCut: hentikan server yang sedang jalan di port 8765.
cd /d "%~dp0"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue; if ($p) { $p.OwningProcess | Sort-Object -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }; Write-Host 'PeakCut dihentikan.' } else { Write-Host 'PeakCut tidak sedang jalan.' }"

ping -n 3 127.0.0.1 >nul 2>&1
exit /b 0
