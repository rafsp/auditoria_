# DocFlow — PEERS Consulting + Technology

Webapp para gestão inteligente de documentos fiscais de terceiros.

## Arquitetura

```
PDF Upload → Azure Blob → Mistral OCR → Peers Brain API (Classificação)
                                       → Peers Brain API (Extração)
                                       → Validação cruzada (Python)
                                       → Relatório
```

## Stack

| Componente     | Tecnologia                          |
|----------------|-------------------------------------|
| Frontend       | Streamlit + PEERS Brand Theme       |
| Backend        | Python 3.12                         |
| Banco          | PostgreSQL (Azure)                  |
| Storage        | Azure Blob Storage                  |
| OCR            | Mistral Document AI (Azure)         |
| LLM            | Peers Brain API (HTTP direto)       |
| CI/CD          | Azure DevOps                        |
| Deploy         | Azure App Service (Container)       |

## Setup local

```bash
# 1. Clone
git clone <repo-url> && cd docflow

# 2. Env
cp .env.example .env
# Preencha as variáveis

# 3. Deps
pip install -r requirements.txt

# 4. Schemas
# Copie os JSON schemas de data/schemas/ do repo original para schemas/

# 5. Run
streamlit run app.py
```

## Docker

```bash
docker build -t docflow .
docker run -p 8501:8501 --env-file .env docflow
```

## Estrutura

```
docflow/
├── app.py                  # Streamlit app principal
├── config.py               # Settings via env vars
├── database.py             # SQLAlchemy models (PostgreSQL)
├── storage.py              # Azure Blob Storage abstraction
├── theme.py                # PEERS brand CSS + componentes
├── pipeline/
│   ├── ocr.py              # Mistral Document AI
│   ├── classifier.py       # Classificação via Peers Brain API
│   ├── extractor.py        # Extração via Peers Brain API + schemas
│   ├── validator.py        # Regras de validação cruzada
│   └── orchestrator.py     # Coordena o pipeline completo
├── schemas/                # JSON schemas por tipo de documento
│   ├── recebimento/
│   └── parcelamento/
├── Dockerfile
├── azure-pipelines.yml
├── requirements.txt
└── .env.example
```
