@echo off
setlocal enabledelayedexpansion

echo ============================================================
echo   JARVIS AIRCONTROL -- Touchless Gesture Control Installer
echo ============================================================
echo.

:: Detect Python 3.13 or default py launcher
set "PY_CMD="

py -3.13 --version >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    set "PY_CMD=py -3.13"
    goto :PYTHON_FOUND
)

python --version >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    set "PY_CMD=python"
    goto :PYTHON_FOUND
)

py --version >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    set "PY_CMD=py"
    goto :PYTHON_FOUND
)

echo [ERROR] Python was not found in PATH or py launcher.
echo Please install Python 3.13 and add it to PATH.
pause
exit /b 1

:PYTHON_FOUND
echo [*] Using Python interpreter: %PY_CMD%
%PY_CMD% --version
echo.

:: Verify base JARVIS dependencies
echo [*] Verifying existing core dependencies...
%PY_CMD% -c "import cv2, numpy, pyautogui, PyQt6; print('    Core dependencies verified: OpenCV, NumPy, PyAutoGUI, PyQt6 OK')"
if %ERRORLEVEL% NEQ 0 (
    echo [WARNING] Base dependencies missing. Please install main requirements first:
    echo     %PY_CMD% -m pip install -r requirements.txt
    echo.
)

:: Install AirControl dependencies
echo [*] Installing AirControl dependencies from requirements-gesture.txt...
%PY_CMD% -m pip install -r requirements-gesture.txt
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Failed to install gesture requirements.
    pause
    exit /b 1
)

:: Download Google MediaPipe Hand Landmarker model
echo.
echo [*] Checking MediaPipe Hand Landmarker model asset...
%PY_CMD% assets\models\download_model.py
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Failed to obtain MediaPipe Hand Landmarker model.
    pause
    exit /b 1
)

:: Run test suite verification
echo.
echo [*] Running AirControl test suite...
%PY_CMD% -m unittest tests/test_aircontrol.py
if %ERRORLEVEL% NEQ 0 (
    echo [WARNING] Some automated tests reported issues. Review log output above.
) else (
    echo.
    echo ============================================================
    echo   JARVIS AirControl successfully installed and verified!
    echo ============================================================
    echo.
    echo To activate AirControl:
    echo   1. Start JARVIS: %PY_CMD% main.py
    echo   2. Say: "Jarvis, enable AirControl" or open SETUP -^> AIRCONTROL
    echo   3. Raise index finger to point, pinch thumb-index to click
    echo   4. Press Ctrl+Alt+G for emergency stop at any time.
    echo.
)

pause
