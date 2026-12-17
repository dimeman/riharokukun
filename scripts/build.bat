@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0.."
rem りはろく君 ビルド (Windows)

set "PY_CMD="
py -3 --version >nul 2>&1
if not errorlevel 1 set "PY_CMD=py -3"
if not defined PY_CMD (
  python --version >nul 2>&1
  if not errorlevel 1 set "PY_CMD=python"
)
if not defined PY_CMD (
  echo エラー: Python 3 が見つかりません。Python 3.10以上をインストールしてください。
  goto :fail
)

if not exist ".venv\Scripts\python.exe" (
  echo 仮想環境 ^(.venv^) を作成中...
  %PY_CMD% -m venv .venv
  if errorlevel 1 goto :fail
)

".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail
".venv\Scripts\python.exe" -m pip install --upgrade -r requirements.txt
if errorlevel 1 goto :fail

set "NEED_FFMPEG=0"
if not exist "bin\ffmpeg\ffmpeg.exe" set "NEED_FFMPEG=1"
if not exist "bin\ffmpeg\ffprobe.exe" set "NEED_FFMPEG=1"
if "%NEED_FFMPEG%"=="1" (
  echo ffmpeg をダウンロード中...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile 'ffmpeg.zip'; Expand-Archive -Path 'ffmpeg.zip' -DestinationPath 'ffmpeg_tmp' -Force"
  if errorlevel 1 goto :fail
  if not exist "bin\ffmpeg" mkdir "bin\ffmpeg"
  for /d %%d in ("ffmpeg_tmp\*") do (
    if exist "%%~d\bin\ffmpeg.exe" copy /y "%%~d\bin\ffmpeg.exe" "bin\ffmpeg\" >nul
    if exist "%%~d\bin\ffprobe.exe" copy /y "%%~d\bin\ffprobe.exe" "bin\ffmpeg\" >nul
  )
  if exist "ffmpeg_tmp" rmdir /s /q "ffmpeg_tmp"
  if exist "ffmpeg.zip" del /q "ffmpeg.zip"
  if not exist "bin\ffmpeg\ffmpeg.exe" goto :fail
  if not exist "bin\ffmpeg\ffprobe.exe" goto :fail
)

".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed --name riharokukun ^
  --icon "assets\riharokukun.ico" ^
  --paths src ^
  --add-data "bin\ffmpeg;ffmpeg" ^
  --add-data "assets;assets" ^
  --collect-all tkinterdnd2 ^
  src\riharokukun\app.py
if errorlevel 1 goto :fail

echo 完成: dist\riharokukun.exe
if /i not "%~1"=="--no-pause" pause
exit /b 0

:fail
echo ビルドに失敗しました。
if /i not "%~1"=="--no-pause" pause
exit /b 1
