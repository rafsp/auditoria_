#!/bin/bash
# ============================================
# DocFlow - Setup Local
# Roda uma vez para configurar o ambiente
# ============================================

set -e

echo ""
echo "================================================"
echo "  DocFlow - PEERS Consulting + Technology"
echo "  Setup Local"
echo "================================================"
echo ""

# 1. Verificar Python
echo "[1/5] Verificando Python..."
if ! command -v python3 &> /dev/null; then
    echo "ERRO: Python 3 não encontrado. Instale Python 3.12+"
    exit 1
fi
PYTHON_VERSION=$(python3 --version 2>&1)
echo "  OK: $PYTHON_VERSION"

# 2. Criar venv
echo ""
echo "[2/5] Criando ambiente virtual..."
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
    echo "  OK: .venv criado"
else
    echo "  OK: .venv já existe"
fi

# Ativar venv
source .venv/bin/activate 2>/dev/null || source .venv/Scripts/activate 2>/dev/null
echo "  OK: venv ativado"

# 3. Instalar deps
echo ""
echo "[3/5] Instalando dependências..."
pip install -q --upgrade pip
pip install -q -r requirements.txt
echo "  OK: dependências instaladas"

# 4. Configurar .env
echo ""
echo "[4/5] Configurando ambiente..."
if [ ! -f ".env" ]; then
    cp .env.local .env
    echo "  ATENÇÃO: .env criado a partir de .env.local"
    echo "  >>> EDITE O ARQUIVO .env E PREENCHA:"
    echo "      - AZURE_API_KEY (Mistral OCR)"
    echo "      - BRAIN_TOKEN (Peers Brain API)"
    echo ""
else
    echo "  OK: .env já existe"
fi

# 5. Testar imports
echo ""
echo "[5/5] Verificando imports..."
python3 -c "
import streamlit, sqlalchemy, httpx, dotenv
print('  OK: todas as dependências instaladas')
from config import settings
print(f'  OK: config carregada (storage azure: {settings.storage.is_azure})')
from database import init_db
init_db()
print('  OK: banco de dados inicializado (SQLite)')
from storage import get_storage
s = get_storage()
print(f'  OK: storage inicializado ({type(s).__name__})')
"

echo ""
echo "================================================"
echo "  Setup concluído!"
echo ""
echo "  Próximos passos:"
echo "  1. Edite o .env com suas API keys"
echo "  2. Execute: streamlit run app.py"
echo "  3. Acesse: http://localhost:8501"
echo "================================================"
echo ""
