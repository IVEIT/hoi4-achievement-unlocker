@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem Prefer the standalone build when it is present.
if exist "%~dp0Hoi4AchievementUnlocker.exe" (
    start "" "%~dp0Hoi4AchievementUnlocker.exe"
    exit /b 0
)

rem Otherwise start the Python source with a windowless interpreter.
where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%~dp0hoi4_unlocker.py"
    exit /b 0
)

where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0hoi4_unlocker.py"
    exit /b 0
)

set "PYW="
for /d %%P in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%~fP\pythonw.exe" set "PYW=%%~fP\pythonw.exe"
)
for /d %%P in ("%ProgramFiles%\Python3*") do (
    if defined PYW goto :found
    if exist "%%~fP\pythonw.exe" set "PYW=%%~fP\pythonw.exe"
)
for /d %%P in ("C:\Python3*") do (
    if defined PYW goto :found
    if exist "%%~fP\pythonw.exe" set "PYW=%%~fP\pythonw.exe"
)

:found
if defined PYW (
    start "" "%PYW%" "%~dp0hoi4_unlocker.py"
    exit /b 0
)

echo Python 3 was not found.
echo Run Hoi4AchievementUnlocker.exe, or install Python 3.10+ with tkinter.
pause
exit /b 1
