@echo off
rem 帧序列体检：黑场/呆帧/闪烁/空白/空画面/压边（补足静帧抽检与尾段动量检查）
rem 退出码：0 通过或有 WARN；1 有 ERROR；2 参数/环境错；3 SKIP（没有帧可检，verify 据此分开计数）
rem 用法：scripts-win\check_frames.cmd . --video out\final-4k.mp4
rem       scripts-win\check_frames.cmd . --dir out\stills --pattern "x*.png" --step 0.2
rem 注意：这里不用 ( ... ) 代码块包 exit /b %ERRORLEVEL% —— 块里的 %ERRORLEVEL%
rem       会在解析时展开，exit code 永远是 0（踩过）。用 label 分开写。
rem 注意：调 python 一定要带 call —— 若 python 被包成 .cmd 壳（conda/stub 都可能是），
rem       不带 call 调 .cmd 会把控制权交出去、本脚本的 exit /b 拿不到真实退出码（静默 EXIT=0）。
setlocal
rem 先确认 python 真能跑（Windows 应用商店的 python.exe 占位 stub 会 exit 9009）
call python -c "import sys" >nul 2>nul
if errorlevel 1 goto :try_py
call python "%~dp0check_frames.py" %*
exit /b %ERRORLEVEL%

:try_py
call py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto :no_python
call py -3 "%~dp0check_frames.py" %*
exit /b %ERRORLEVEL%

:no_python
echo [ERROR] 找不到可用的 Python 3：先装 Python 并把 python.exe 放进 PATH（或用 py 启动器）。
echo         需要 numpy + Pillow：pip install numpy pillow
exit /b 2
