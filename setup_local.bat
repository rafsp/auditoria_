@echo off
REM ============================================
REM DocFlow - Setup Local (Windows)
REM Roda uma vez para configurar o ambiente
REM ============================================

echo.
echo ================================================
echo   DocFlow - PEERS Consulting + Technology
echo   Setup Local (Windows)
echo ================================================
echo.

REM 1. Verificar Python
echo [1/5] Verificando Python...
python --version >nul 2>&1
if errorlevel 1 (
    echo ERRO: Python nao encontrado. Instale Python 3.12+
    exit /b 1
)
python --version
echo   OK

REM 2. Criar venv
echo.
echo [2/5] Criando ambiente virtual...
if not exist ".venv" (
    python -m venv .venv
    echo   OK: .venv criado
) else (
    echo   OK: .venv ja existe
)

REM Ativar venv
call .venv\Scripts\activate.bat
echo   OK: venv ativado

REM 3. Instalar deps
echo.
echo [3/5] Instalando dependencias...
pip install -q --upgrade pip
pip install -q -r requirements.txt
echo   OK: dependencias instaladas

REM 4. Configurar .env
echo.
echo [4/5] Configurando ambiente...
if not exist ".env" (
    copy .env.local .env >nul
    echo   ATENCAO: .env criado a partir de .env.local
    echo   ^>^>^> EDITE O ARQUIVO .env E PREENCHA:
    echo       - AZURE_API_KEY (Mistral OCR)
    echo       - BRAIN_TOKEN (Peers Brain API)
) else (
    echo   OK: .env ja existe
)

REM 5. Testar imports
echo.
echo [5/5] Verificando imports...
python -c "import streamlit, sqlalchemy, httpx, dotenv; print('  OK: dependencias instaladas')"
python -c "from config import settings; print(f'  OK: config carregada')"
python -c "from database import init_db; init_db(); print('  OK: banco inicializado (SQLite)')"

echo.
echo ================================================
echo   Setup concluido!
echo.
echo   Proximos passos:
echo   1. Edite o .env com suas API keys
echo   2. Execute: streamlit run app.py
echo   3. Acesse: http://localhost:8501
echo ================================================
echo.
pause
