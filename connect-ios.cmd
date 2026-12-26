@echo off
setlocal
usbipd list
if errorlevel 1 goto failed
set "BUSID="
set /p "BUSID=Enter the USB BUSID of your iPhone or iPod touch (e.g. 1-3): "
if not defined BUSID exit /b 1
set BUSID | findstr /r /x "BUSID=[0-9][0-9]*-[0-9][0-9]*" >nul
if errorlevel 1 goto failed
wsl.exe --exec test -S /var/run/usbmuxd
if errorlevel 1 (
    wsl.exe --exec sudo service usbmuxd start
    if errorlevel 1 goto failed
)
usbipd attach --wsl --busid %BUSID%
if errorlevel 1 goto failed
wsl.exe --exec test -S /var/run/usbmuxd
if errorlevel 1 goto failed
echo Keep this window open and press F2 in iPod Manager.
wsl.exe --exec socat TCP4-LISTEN:27319,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/var/run/usbmuxd
if errorlevel 1 goto failed
exit /b 0
:failed
echo Check the iOS setup instructions in README.md.
pause
exit /b 1
