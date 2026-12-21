@echo off
rem Build KATCall.exe - double-click this file. Run again after editing call.py.
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating virtual environment...
  py -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  python -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
  echo Python was not found. Install it from https://www.python.org and run this again.
  pause
  exit /b 1
)

echo [2/3] Installing packages...
".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt pyinstaller
if errorlevel 1 (
  echo Package install failed. Check your internet connection.
  pause
  exit /b 1
)

echo [3/3] Building KATCall.exe ... (1-2 minutes)
".venv\Scripts\python.exe" -m PyInstaller --onefile --console --name KATCall --clean --noconfirm --log-level WARN call.py
if not exist "dist\KATCall.exe" (
  echo Build failed. Check the messages above.
  pause
  exit /b 1
)

copy /y "dist\KATCall.exe" "KATCall.exe" >nul
rmdir /s /q build 2>nul
rmdir /s /q dist 2>nul
del /q KATCall.spec 2>nul

echo.
echo Done: %~dp0KATCall.exe
echo  - Keep KATCall.exe and .env in the same folder, then double-click KATCall.exe.
echo  - The .env file (API key) is NOT inside the exe. Copy it together if you move the exe.
pause
