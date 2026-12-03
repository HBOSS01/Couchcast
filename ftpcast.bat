@echo off
title FTP Cast - Sony KLV-40W652D
cd /d "%~dp0"
python ftpcast.py %*
pause
