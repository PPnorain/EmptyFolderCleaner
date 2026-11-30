@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo [1/2] 安装/更新依赖...
python -m pip install -r requirements-dev.txt
if errorlevel 1 goto :failed

echo [2/2] 打包单文件 exe...
python -m PyInstaller --onefile --windowed --clean --noconfirm --name EmptyFolderCleaner empty_folder_cleaner.py
if errorlevel 1 goto :failed

echo.
echo 完成，输出文件：dist\EmptyFolderCleaner.exe
echo 注意：打包前请先关闭正在运行的旧版 exe。
pause
exit /b 0

:failed
echo.
echo 打包失败，请检查 Python 环境和上方错误信息。
pause
exit /b 1
