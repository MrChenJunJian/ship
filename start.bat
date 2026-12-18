@echo off
rem Starts the server silently, waits until it is ready, then opens the page.
rem Installs missing packages first (only when something is missing).
cd /d %~dp0
python -c "import fastapi, uvicorn, requests" >nul 2>nul || (echo Installing dependencies, please wait... & python -m pip install -r requirements.txt || (echo Install failed. & pause & exit /b 1))
where pythonw >nul 2>nul && (start "" pythonw launcher.pyw) || (start "" /min python launcher.pyw)
