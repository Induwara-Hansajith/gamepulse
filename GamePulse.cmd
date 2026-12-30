@echo off
cd /d "%~dp0"
where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw -3 "%~dp0GamePulse.pyw" %*
    exit /b 0
)
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%~dp0GamePulse.pyw" %*
    exit /b 0
)
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%D\pythonw.exe" (
        start "" "%%D\pythonw.exe" "%~dp0GamePulse.pyw" %*
        exit /b 0
    )
)
for /d %%D in ("%ProgramFiles%\Python3*") do (
    if exist "%%D\pythonw.exe" (
        start "" "%%D\pythonw.exe" "%~dp0GamePulse.pyw" %*
        exit /b 0
    )
)
echo Python 3 (pythonw.exe or pyw.exe) was not found. Install Python 3 or run GamePulse.Portable.exe from Releases.
pause
