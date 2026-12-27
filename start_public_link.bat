@echo off
cd /d "%~dp0"
start "Video Downloader Server" cmd /k python app.py
timeout /t 2 /nobreak >nul
echo Dang tao link cong khai (HTTPS)... Copy link *.lhr.life gui cho ban be:
ssh -o StrictHostKeyChecking=no -o ServerAliveInterval=30 -R 80:127.0.0.1:8799 nokey@localhost.run
pause
