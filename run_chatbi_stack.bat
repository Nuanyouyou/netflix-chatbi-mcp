@echo off
setlocal enabledelayedexpansion

set "PROJECT_DIR=%~dp0"
pushd "%PROJECT_DIR%"

set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    echo [ERROR] Isolated virtual environment not found at .venv\Scripts\python.exe
    echo Create it first via: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    popd
    exit /b 1
)

set "PYTHONUTF8=1"
set "ALLOW_EXTERNAL_API=false"
if not defined CHATBI_API_URL set "CHATBI_API_URL=http://127.0.0.1:8000"

echo [1/3] Ensuring deterministic 3NF SQLite analytical warehouse (random_state = 42)...
"%PYTHON_EXE%" -m src.seed_warehouse
if errorlevel 1 (
    echo [ERROR] Failed to bootstrap analytical warehouse.
    popd
    exit /b 1
)

echo [2/3] Starting FastAPI Analytics API on http://127.0.0.1:8000 ...
start "Netflix ChatBI FastAPI" /D "%PROJECT_DIR%" "%PYTHON_EXE%" -m uvicorn api.main:app --host 127.0.0.1 --port 8000

echo [3/3] Starting Streamlit Analytics Workbench on http://127.0.0.1:8501 ...
start "Netflix ChatBI Workbench" /D "%PROJECT_DIR%" "%PYTHON_EXE%" -m streamlit run app/chatbi_workbench.py --server.address 127.0.0.1 --server.port 8501

echo.
echo Stack launched cleanly (offline-first, ALLOW_EXTERNAL_API=false):
echo   - FastAPI Health & Docs : http://127.0.0.1:8000/docs
echo   - Streamlit Workbench   : http://127.0.0.1:8501
echo   - MCP Server (stdio)    : .venv\Scripts\python.exe -m mcp_server.server

popd
endlocal
