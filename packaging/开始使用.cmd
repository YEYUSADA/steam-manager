@echo off
setlocal
pushd "%~dp0"
if not exist "%~dp0steam-manager.exe" (
  echo steam-manager.exe not found. Please extract the whole folder first.
  pause
  popd
  exit /b 1
)
"%~dp0steam-manager.exe" gui
if errorlevel 1 pause
popd
endlocal
