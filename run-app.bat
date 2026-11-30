@echo off
cd /d "%~dp0"
if not defined DATABASE_URL if exist "instance\start-postgres.bat" (
    call "instance\start-postgres.bat"
    if errorlevel 1 exit /b 1
)
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" app.py
) else (
    python app.py
)
pause
