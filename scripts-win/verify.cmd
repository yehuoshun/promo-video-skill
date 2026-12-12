@echo off
rem 一键体检：目录/环境/时间轴/质量合同/素材/离线素材/配乐/同步/静帧/帧序列/排版/成片/编码，项目默认十二道
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0verify.ps1" %*
exit /b %ERRORLEVEL%
