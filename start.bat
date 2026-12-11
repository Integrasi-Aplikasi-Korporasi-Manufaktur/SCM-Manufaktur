@echo off
rem Start the SCM app on http://localhost:9001 (turn on MySQL in XAMPP first)
cd /d "%~dp0"

netstat -an | findstr /r /c:":3306 .*LISTENING" >nul
if errorlevel 1 (
    echo MySQL is not running. Start it in the XAMPP Control Panel, then run this again.
    pause
    exit /b 1
)

rem Open the browser once Flask has had a moment to start
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://localhost:9001"
echo SCM running at http://localhost:9001  (close this window or press Ctrl+C to stop)
.venv\Scripts\python -m flask --app backend.app run --debug --port 9001
pause
