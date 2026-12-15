@echo off
rem Starts the server silently, waits until it is ready, then opens the page.
cd /d %~dp0
where pythonw >nul 2>nul && (start "" pythonw launcher.pyw) || (start "" /min python launcher.pyw)
