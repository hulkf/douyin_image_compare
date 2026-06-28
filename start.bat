@echo off
title douyin_image_compare
echo ============================================
echo   DouYin vs Tmall - Style Compare Tool
echo ============================================
echo.

cd /d "D:\JR_project\douyin_image_compare"

REM kill any lingering Flask process from this project
taskkill /f /fi "WINDOWTITLE eq douyin_flask" 2>nul 1>nul

echo [INFO] Starting service...
echo.

REM start Flask in a minimized background window
start "douyin_flask" /MIN python app.py

REM poll until ready (max ~15s)
echo [INFO] Waiting for service to start...
set WAIT_COUNT=0
:WAIT_LOOP
timeout /t 2 /nobreak >nul
set /a WAIT_COUNT+=1

>nul 2>&1 curl -s http://127.0.0.1:5000/
if %errorlevel% equ 0 (
    echo [INFO] Service is ready!
    goto OPEN_BROWSER
)

if %WAIT_COUNT% lss 7 goto WAIT_LOOP

echo [WARN] Service is taking longer. Please open manually:
echo        http://127.0.0.1:5000
goto DONE

:OPEN_BROWSER
echo [INFO] Opening browser...
start http://127.0.0.1:5000

:DONE
echo.
echo [INFO] Service started. Browser should open.
echo [INFO] You may close this window - service runs in background.
echo [INFO] To stop, close the douyin_flask window.
echo.
pause
