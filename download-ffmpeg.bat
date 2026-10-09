@echo off
setlocal EnableExtensions
cd /d "%~dp0" || exit /b 1

if exist "bin\ffmpeg.exe" if exist "bin\ffprobe.exe" exit /b 0
where curl.exe >nul 2>&1 || (echo curl.exe is required. & exit /b 1)
where tar.exe >nul 2>&1 || (echo tar.exe is required. & exit /b 1)
where certutil.exe >nul 2>&1 || (echo certutil.exe is required. & exit /b 1)

set "WORK_NAME=iPodManager-ffmpeg-%RANDOM%-%RANDOM%"
for %%I in ("%TEMP%") do set "TEMP_ABS=%%~fI"
for %%I in ("%TEMP%\%WORK_NAME%") do set "WORK_ABS=%%~fI"
if /i not "%WORK_ABS%"=="%TEMP_ABS%\%WORK_NAME%" (echo Unsafe temporary path. & exit /b 1)
if exist "%WORK_ABS%" (echo Temporary path already exists. & exit /b 1)
mkdir "%WORK_ABS%\extract" || exit /b 1
set "RESULT=1"

set "URL=https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
echo Downloading FFmpeg...
curl.exe --silent --show-error --fail --location --retry 3 --output "%WORK_ABS%\ffmpeg.zip" "%URL%" || (echo FFmpeg download failed. & goto :finish)
curl.exe --silent --show-error --fail --location --retry 3 --output "%WORK_ABS%\ffmpeg.sha256" "%URL%.sha256" || (echo Checksum download failed. & goto :finish)

set "EXPECTED="
for /f "usebackq tokens=1" %%H in ("%WORK_ABS%\ffmpeg.sha256") do if not defined EXPECTED set "EXPECTED=%%H"
certutil.exe -hashfile "%WORK_ABS%\ffmpeg.zip" SHA256 >"%WORK_ABS%\hash.txt" || (echo Could not calculate the FFmpeg checksum. & goto :finish)
set "ACTUAL="
for /f "usebackq skip=1 tokens=1" %%H in ("%WORK_ABS%\hash.txt") do if not defined ACTUAL set "ACTUAL=%%H"
if not defined EXPECTED (echo FFmpeg checksum is missing. & goto :finish)
if /i not "%EXPECTED%"=="%ACTUAL%" (echo FFmpeg checksum mismatch. & goto :finish)

echo Extracting FFmpeg...
tar.exe -xf "%WORK_ABS%\ffmpeg.zip" -C "%WORK_ABS%\extract" || (echo Could not extract FFmpeg. & goto :finish)
set "SOURCE_FFMPEG="
set "SOURCE_FFPROBE="
set "SOURCE_LICENSE="
for /r "%WORK_ABS%\extract" %%F in (ffmpeg.exe) do if exist "%%~fF" if not defined SOURCE_FFMPEG set "SOURCE_FFMPEG=%%~fF"
for /r "%WORK_ABS%\extract" %%F in (ffprobe.exe) do if exist "%%~fF" if not defined SOURCE_FFPROBE set "SOURCE_FFPROBE=%%~fF"
for /r "%WORK_ABS%\extract" %%F in (LICENSE LICENSE.txt) do if exist "%%~fF" if not defined SOURCE_LICENSE set "SOURCE_LICENSE=%%~fF"
if not defined SOURCE_FFMPEG (echo Archive has no ffmpeg.exe. & goto :finish)
if not defined SOURCE_FFPROBE (echo Archive has no ffprobe.exe. & goto :finish)
if not exist "bin" mkdir "bin" || goto :finish
copy /y "%SOURCE_FFMPEG%" "bin\ffmpeg.exe" >nul || (echo Could not copy ffmpeg.exe. & goto :finish)
copy /y "%SOURCE_FFPROBE%" "bin\ffprobe.exe" >nul || (echo Could not copy ffprobe.exe. & goto :finish)
if defined SOURCE_LICENSE copy /y "%SOURCE_LICENSE%" "bin\FFmpeg-LICENSE.txt" >nul
echo FFmpeg and FFprobe are ready in bin.
set "RESULT=0"

:finish
if /i "%WORK_ABS%"=="%TEMP_ABS%\%WORK_NAME%" if exist "%WORK_ABS%" rmdir /s /q "%WORK_ABS%"
exit /b %RESULT%
