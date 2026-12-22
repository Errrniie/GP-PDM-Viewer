@echo off
rem Build and publish a new version: publish.bat 0.2.0 "What changed"   (docs\UPDATES.md)
pushd "%~dp0"
".venv\Scripts\python.exe" tools\publish.py %*
set RESULT=%ERRORLEVEL%
popd
exit /b %RESULT%
