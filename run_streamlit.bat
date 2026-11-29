@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"
set PORT=8501

echo ========================================================
echo  네이버 뉴스 브리핑 Streamlit UI 실행 (포트 %PORT%)
echo ========================================================

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%PORT% " ^| findstr "LISTENING"') do (
    echo [안내] 기존에 포트 %PORT% 를 사용 중인 프로세스(PID: %%a^)를 종료합니다...
    taskkill /F /PID %%a >nul 2>&1
)

timeout /t 1 /nobreak >nul
echo [실행] 브라우저에서 http://127.0.0.1:%PORT% 를 엽니다...
start "" http://127.0.0.1:%PORT%
".\.venv\Scripts\python.exe" -m streamlit run streamlit_app.py --server.port %PORT% --server.headless true
pause
