@echo off
chcp 65001 >nul
title Phone-Test Backend (watchdog)
cd /d D:\Users\59520\IDEProjects\xxinde\phone-test\backend
set PY=C:\ProgramData\anaconda3\python.exe

:loop
rem 日志超过 50MB 则轮转，防止长期运行撑满磁盘
for %%A in (_server.log) do if %%~zA GTR 52428800 move /Y _server.log _server.log.old >nul 2>&1
echo [watchdog] %date% %time% starting backend... >> _server.log
"%PY%" -m uvicorn app.main:app --host 0.0.0.0 --port 8080 --no-access-log >> _server.log 2>&1
echo [watchdog] %date% %time% backend exited, restart in 5s... >> _server.log
timeout /t 5 /nobreak >nul
goto loop