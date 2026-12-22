@echo off
setlocal
pushd "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    py -3.13 -m venv .venv
    if errorlevel 1 goto :fail
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :fail
)
".venv\Scripts\python.exe" -m pdm_viewer.main %*
set EXITCODE=%ERRORLEVEL%
popd
exit /b %EXITCODE%

:fail
echo Setup failed. See messages above.
pause
popd
exit /b 1
