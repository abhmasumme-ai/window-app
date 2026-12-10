@echo off
setlocal
set "PG_CTL=%ProgramFiles%\PostgreSQL\17\bin\pg_ctl.exe"

rem Prefer the new "DarkMullingSystem" folder; fall back to the legacy
rem "CricketPanel" path so existing databases keep working.
set "NEW_PGDATA=%LOCALAPPDATA%\DarkMullingSystem\postgres-local"
set "LEGACY_PGDATA=%LOCALAPPDATA%\CricketPanel\postgres-local"

if exist "%NEW_PGDATA%\PG_VERSION" (
  set "PGDATA=%NEW_PGDATA%"
) else if exist "%LEGACY_PGDATA%\PG_VERSION" (
  set "PGDATA=%LEGACY_PGDATA%"
  echo NOTE: using legacy database directory at:
  echo       "%LEGACY_PGDATA%"
  echo       To migrate, close the app and run:
  echo       move "%LEGACY_PGDATA%" "%NEW_PGDATA%"
) else (
  echo Local database directory was not found in either location.
  exit /b 1
)

set "PGLOG=%PGDATA%.log"

if not exist "%PG_CTL%" (
  echo PostgreSQL 17 pg_ctl.exe was not found at:
  echo   "%PG_CTL%"
  exit /b 1
)

"%PG_CTL%" status -D "%PGDATA%" >nul 2>&1
if not errorlevel 1 (
  echo Local PostgreSQL is already running on port 5433.
  exit /b 0
)

"%PG_CTL%" start -D "%PGDATA%" -l "%PGLOG%" -o "-h 127.0.0.1 -p 5433" -w
if errorlevel 1 exit /b 1
echo Local PostgreSQL is running on 127.0.0.1:5433.