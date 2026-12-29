@echo off
setlocal
chcp 65001 >nul
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0app\boot.py" --convert %*
set "result=%errorlevel%"
pause
exit /b %result%
