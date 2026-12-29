@echo off
rem Build dist\FileCleaner.exe with PyInstaller (Anaconda3)
setlocal
cd /d "%~dp0"
set "PATH=%USERPROFILE%\Anaconda3;%USERPROFILE%\Anaconda3\Library\bin;%USERPROFILE%\Anaconda3\Scripts;%PATH%"
"%USERPROFILE%\Anaconda3\python.exe" -m PyInstaller --noconfirm --onefile --windowed --name FileCleaner --exclude-module PIL --exclude-module numpy --distpath dist --workpath _build --specpath _build file_cleaner_gui.py
exit /b %errorlevel%
