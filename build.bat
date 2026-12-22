@echo off
rem Build dist\PDMViewer\PDMViewer.exe (+ PDMViewer-debug.exe) with PyInstaller.
rem See docs\BUILD.md. Re-run after every code change: the exe does not pick up source edits.
setlocal
pushd "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo .venv not found. Run launch.bat once first to create it, then install the dev
    echo requirements:  .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    popd
    exit /b 1
)

".venv\Scripts\python.exe" -c "import PyInstaller" 2>nul
if errorlevel 1 (
    echo PyInstaller is not installed in .venv. Run:
    echo     .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    popd
    exit /b 1
)

".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean pdm_viewer.spec
if errorlevel 1 (
    echo.
    echo BUILD FAILED.
    popd
    exit /b 1
)

echo.
echo Smoke test: dist\PDMViewer\PDMViewer-debug.exe --smoke
"dist\PDMViewer\PDMViewer-debug.exe" --smoke
set SMOKE=%ERRORLEVEL%
echo Smoke test exit code: %SMOKE%

for /f "usebackq delims=" %%S in (`powershell -NoProfile -Command "'{0:N1} MB' -f ((Get-ChildItem -LiteralPath 'dist\PDMViewer' -Recurse -File | Measure-Object Length -Sum).Sum / 1MB)"`) do set DISTSIZE=%%S
echo Dist folder: %CD%\dist\PDMViewer  (%DISTSIZE%)

popd
if not "%SMOKE%"=="0" exit /b %SMOKE%
exit /b 0
