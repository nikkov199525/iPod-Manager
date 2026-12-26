@echo off
setlocal EnableExtensions
cd /d "%~dp0" || exit /b 1

set "PYTHON_EXE=py -3"
py -3 -c "import sys" >nul 2>&1
if errorlevel 1 set "PYTHON_EXE=python"
%PYTHON_EXE% -c "import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)"
if errorlevel 1 (
    echo Python 3.13 or newer is required on the build computer.
    set "RESULT=1"
    goto :finish
)

if not exist "bin\ffmpeg.exe" call "%~dp0download-ffmpeg.bat"
if errorlevel 1 (
    echo FFmpeg download failed.
    set "RESULT=1"
    goto :finish
)
if not exist "bin\ffprobe.exe" call "%~dp0download-ffmpeg.bat"
if errorlevel 1 (
    echo FFprobe download failed.
    set "RESULT=1"
    goto :finish
)

%PYTHON_EXE% -m venv ".build-venv"
if errorlevel 1 (
    echo Could not create the build environment.
    set "RESULT=1"
    goto :finish
)
set "BUILD_PYTHON=%CD%\.build-venv\Scripts\python.exe"
"%BUILD_PYTHON%" -m pip install --disable-pip-version-check -r requirements.txt "pyinstaller>=6.15"
if errorlevel 1 (
    echo Could not install build dependencies.
    set "RESULT=1"
    goto :finish
)

if not exist "bin\ios\libimobiledevice-1.0.dll" "%BUILD_PYTHON%" download_ios.py
if not exist "bin\ios\libimobiledevice-1.0.dll" goto :copy_failed

"%BUILD_PYTHON%" -m PyInstaller --noconfirm --clean --onedir --windowed ^
    --name iPodManager ^
    --collect-submodules iTunesDB_Parser ^
    --collect-submodules iTunesDB_Writer ^
    --collect-submodules SQLiteDB_Writer ^
    --collect-submodules ArtworkDB_Parser ^
    --collect-submodules ArtworkDB_Writer ^
    --collect-submodules SyncEngine ^
    --collect-binaries wasmtime ^
    --add-data "iTunesDB_Writer\wasm;iTunesDB_Writer\wasm" ^
    --exclude-module PyQt6 ^
    app.py
if errorlevel 1 (
    echo PyInstaller failed.
    set "RESULT=1"
    goto :finish
)
if not exist "dist\iPodManager\iPodManager.exe" (
    echo Build output is missing: dist\iPodManager\iPodManager.exe
    set "RESULT=1"
    goto :finish
)
if not exist "dist\iPodManager\bin" mkdir "dist\iPodManager\bin"
if not exist "dist\iPodManager\bin\ios" mkdir "dist\iPodManager\bin\ios"
copy /y "bin\ios\*.dll" "dist\iPodManager\bin\ios\" >nul
if errorlevel 1 goto :copy_failed
copy /y "connect-ios.cmd" "dist\iPodManager\connect-ios.cmd" >nul
if errorlevel 1 goto :copy_failed
copy /y "README.md" "dist\iPodManager\README.md" >nul
if errorlevel 1 goto :copy_failed
copy /y "bin\ffmpeg.exe" "dist\iPodManager\bin\ffmpeg.exe" >nul
if errorlevel 1 goto :copy_failed
copy /y "bin\ffprobe.exe" "dist\iPodManager\bin\ffprobe.exe" >nul
if errorlevel 1 goto :copy_failed
if exist "bin\FFmpeg-LICENSE.txt" copy /y "bin\FFmpeg-LICENSE.txt" "dist\iPodManager\bin\FFmpeg-LICENSE.txt" >nul
rem Optional Apple AAC encoder: qaac plus its own CoreAudioToolbox copy in bin\QTfiles64.
for %%F in (qaac64.exe libsoxr64.dll) do if exist "bin\%%F" copy /y "bin\%%F" "dist\iPodManager\bin\%%F" >nul
if exist "bin\QTfiles64\CoreAudioToolbox.dll" (
    if not exist "dist\iPodManager\bin\QTfiles64" mkdir "dist\iPodManager\bin\QTfiles64"
    copy /y "bin\QTfiles64\*.dll" "dist\iPodManager\bin\QTfiles64\" >nul
    if errorlevel 1 goto :copy_failed
)
copy /y "iOpenPod-LICENSE.txt" "dist\iPodManager\iOpenPod-LICENSE.txt" >nul
if errorlevel 1 goto :copy_failed
copy /y "Rustunes-LICENSE.txt" "dist\iPodManager\Rustunes-LICENSE.txt" >nul
if errorlevel 1 goto :copy_failed
copy /y "LICENSE" "dist\iPodManager\LICENSE.txt" >nul
if errorlevel 1 goto :copy_failed
if not exist "dist\iPodManager\_internal\iTunesDB_Writer\wasm\calcHashAB.wasm" (
    echo Required iPod hash data is missing from the package.
    set "RESULT=1"
    goto :finish
)
if not exist "dist\iPodManager\_internal\wasmtime\win32-x86_64\_wasmtime.dll" (
    echo Required Wasmtime library is missing from the package.
    set "RESULT=1"
    goto :finish
)

echo.
echo Standalone package: "%~dp0dist\iPodManager"
echo Copy the entire folder to a Windows computer. Python is not required there.
set "RESULT=0"
goto :finish

:copy_failed
echo Could not copy required files into the package.
set "RESULT=1"

:finish
if not "%~1"=="--no-pause" pause
exit /b %RESULT%
