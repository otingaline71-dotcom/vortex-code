@echo off
rem Install the `vortexcode` command for the current user (Windows).
rem %LOCALAPPDATA%\Microsoft\WindowsApps is on the user PATH by default,
rem so after running this script a NEW terminal window accepts `vortexcode`.
setlocal
set "REPO=%~dp0"
set "DEST=%LOCALAPPDATA%\Microsoft\WindowsApps\vortexcode.cmd"

> "%DEST%" echo @echo off
>> "%DEST%" echo python "%REPO%VortexCode.py" %%*

echo Installed: %DEST%
echo Otkroy NOVOE okno terminala i vvedi: vortexcode
endlocal
