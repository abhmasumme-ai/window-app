@echo off
setlocal
set "ROOT=%~dp0"
set "RELAY_URL=%~1"
set "LOCAL_PORT=%~2"
if "%RELAY_URL%"=="" (
  echo Usage: build_installer.cmd ws://127.0.0.1:8444/relay [local-port]
  exit /b 2
)
if "%LOCAL_PORT%"=="" set "LOCAL_PORT=5000"

set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  echo Inno Setup 6 compiler not found.
  exit /b 3
)

set "STAGE=%TEMP%\DarkMullingSystemBuild-%RANDOM%-%RANDOM%"
set "OUTPUT=%TEMP%\DarkMullingSystemOutput-%RANDOM%-%RANDOM%"
if exist "%STAGE%" (
  echo Temporary build folder already exists: "%STAGE%"
  exit /b 4
)
mkdir "%STAGE%" || exit /b 5
mkdir "%OUTPUT%" || goto :failed
mkdir "%STAGE%\installer" || goto :failed
mkdir "%ROOT%downloads" 2>nul

for %%F in (auth_store.py bootstrap.pyw clicker_manager.py desktop.py entity_stream.py index.css index.html launch.vbs main.py requirements.txt run.bat script.js) do (
  copy /y "%ROOT%%%F" "%STAGE%\" >nul || goto :failed
)
xcopy "%ROOT%clickers" "%STAGE%\clickers\" /e /i /y >nul || goto :failed
xcopy "%ROOT%assets" "%STAGE%\assets\" /e /i /y >nul || goto :failed
copy /y "%ROOT%installer\setup.iss" "%STAGE%\installer\setup.iss" >nul || goto :failed
copy /y "%ROOT%installer\app_icon.ico" "%STAGE%\installer\app_icon.ico" >nul || goto :failed
copy /y "%ROOT%installer\installer_image.bmp" "%STAGE%\installer\installer_image.bmp" >nul || goto :failed
copy /y "%ROOT%installer\progress_track.png" "%STAGE%\installer\progress_track.png" >nul || goto :failed
copy /y "%ROOT%installer\progress_fill.png" "%STAGE%\installer\progress_fill.png" >nul || goto :failed

(
  echo {
  echo   "relay_url": "%RELAY_URL%",
  echo   "local_port": %LOCAL_PORT%
  echo }
) > "%STAGE%\config.json"

"%ISCC%" /Qp "/DSourceDir=%STAGE%" "/O%OUTPUT%" "%ROOT%installer\setup.iss"
if errorlevel 1 goto :failed
if not exist "%OUTPUT%\DarkMullingSystemSetup.exe" goto :failed
copy /y "%OUTPUT%\DarkMullingSystemSetup.exe" "%ROOT%downloads\DarkMullingSystemSetup.exe" >nul || goto :failed

rmdir /s /q "%STAGE%"
rmdir /s /q "%OUTPUT%"
echo Installer created: "%ROOT%downloads\DarkMullingSystemSetup.exe"
exit /b 0

:failed
set "RESULT=%ERRORLEVEL%"
if exist "%STAGE%" rmdir /s /q "%STAGE%"
if exist "%OUTPUT%" rmdir /s /q "%OUTPUT%"
if "%RESULT%"=="0" set "RESULT=1"
echo Installer build failed. Check the Inno Setup output above.
exit /b %RESULT%
