@echo off
REM ============================================================
REM  Builds the Windows app:  dist\Express Publisher\Express Publisher.exe
REM  Double-click this file (Python must be installed on THIS PC only).
REM ============================================================
cd /d "%~dp0"

echo.
echo [1/3] Installing what the app needs + the build tool (PyInstaller)...
python -m pip install --upgrade -r requirements.txt pyinstaller
if errorlevel 1 goto fail

echo.
echo [2/3] Building the app (takes 2-5 minutes)...
python -m PyInstaller --noconfirm --clean ExpressPublisher.spec
if errorlevel 1 goto fail

echo.
echo [3/3] Adding the logos folder next to the .exe...
if exist static xcopy /e /i /y /q static "dist\Express Publisher\static" >nul

echo.
echo ============================================================
echo  DONE!  Your app is in:  dist\Express Publisher\
echo  Start it with:          dist\Express Publisher\Express Publisher.exe
echo  To share it: zip the whole "Express Publisher" folder.
echo  (Your settings.dat is NOT copied - each user enters their own tokens.)
echo ============================================================
pause
exit /b 0

:fail
echo.
echo  BUILD FAILED - scroll up to see the red error, or send it to Claude.
pause
exit /b 1
