@echo off
rem Build the Windows portable exe with PyInstaller.
rem Prerequisites: run this from the project root inside a venv with dependencies installed:
rem   python -m pip install -r requirements.txt pyinstaller
setlocal
pushd "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  echo .venv not found. Create it and install requirements.txt + pyinstaller first.
  popd
  exit /b 1
)
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --name steam-manager --onedir --console --paths . --collect-submodules steam_manager --distpath dist --workpath build/pyinstaller --specpath packaging --add-data "%CD%\steam_manager\gui\static;steam_manager\gui\static" --icon "%CD%\packaging\app.ico" packaging\entry.py
popd
endlocal
