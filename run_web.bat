@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo 네이버 뉴스 브리핑 웹 UI를 시작합니다... (http://127.0.0.1:8000)
start "" http://127.0.0.1:8000
".\.venv\Scripts\python.exe" web_app.py
pause
