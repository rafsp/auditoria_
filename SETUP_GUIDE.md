# DocFlow — Guia Completo de Setup e Deploy

> PEERS Consulting + Technology  
> Última atualização: Março/2026

---

## Sumário

1. [Pré-requisitos](#1-pré-requisitos)
2. [Provisionar recursos no Azure](#2-provisionar-recursos-no-azure)
3. [Configurar variáveis de ambiente](#3-configurar-variáveis-de-ambiente)
4. [Setup local (desenvolvimento)](#4-setup-local-desenvolvimento)
5. [Copiar schemas do projeto original](#5-copiar-schemas-do-projeto-original)
6. [Testar localmente](#6-testar-localmente)
7. [Configurar Azure DevOps](#7-configurar-azure-devops)
8. [Deploy no Azure (produção)](#8-deploy-no-azure-produção)
9. [Validações pós-deploy](#9-validações-pós-deploy)
10. [Operação do dia a dia](#10-operação-do-dia-a-dia)
11. [Troubleshooting](#11-troubleshooting)
12. [Pendências e próximos passos](#12-pendências-e-próximos-passos)

---

## 1. Pré-requisitos

### Na sua máquina

- [ ] Python 3.12+
- [ ] Docker Desktop instalado
- [ ] Azure CLI (`az`) instalado e logado (`az login`)
- [ ] Git configurado com acesso ao Azure DevOps
- [ ] Postman (para testar APIs manualmente)

### Acessos necessários

- [ ] Acesso ao Azure Portal (subscription com permissão para criar recursos)
- [ ] Token da Peers Brain API (`BRAIN_TOKEN`)
- [ ] API Key do Azure para Mistral OCR (`AZURE_API_KEY`)
- [ ] Acesso ao Azure DevOps da organização

### Confirmar com o time

- [ ] URL exata da API do Peers Brain (atualmente assumindo `{BRAIN_BASE_URL}/api/chat` — confirmar o path)
- [ ] Os `database_ids` corretos para o ambiente de produção (podem ser diferentes dos de dev/Postman)
- [ ] Se o `project_id` "pocvtal" é o correto para produção ou se precisa de outro

---

## 2. Provisionar recursos no Azure

### 2.1. Resource Group

```bash
az group create \
  --name rg-docflow \
  --location brazilsouth
```

### 2.2. PostgreSQL Flexible Server

```bash
# Criar servidor
az postgres flexible-server create \
  --resource-group rg-docflow \
  --name docflow-pgserver \
  --location brazilsouth \
  --admin-user docflowadmin \
  --admin-password '<SENHA_FORTE_AQUI>' \
  --sku-name Standard_B1ms \
  --tier Burstable \
  --storage-size 32 \
  --version 16

# Criar banco
az postgres flexible-server db create \
  --resource-group rg-docflow \
  --server-name docflow-pgserver \
  --database-name docflow

# Liberar acesso (seu IP para dev / Azure services para produção)
az postgres flexible-server firewall-rule create \
  --resource-group rg-docflow \
  --name docflow-pgserver \
  --rule-name AllowAzureServices \
  --start-ip-address 0.0.0.0 \
  --end-ip-address 0.0.0.0
```

- [ ] Anotar a connection string:
  ```
  postgresql://docflowadmin:<SENHA>@docflow-pgserver.postgres.database.azure.com:5432/docflow?sslmode=require
  ```

### 2.3. Storage Account + Blob Container

```bash
# Criar storage account
az storage account create \
  --name stdocflow \
  --resource-group rg-docflow \
  --location brazilsouth \
  --sku Standard_LRS \
  --kind StorageV2

# Pegar connection string
az storage account show-connection-string \
  --name stdocflow \
  --resource-group rg-docflow \
  --output tsv

# Criar container
az storage container create \
  --name docflow-documents \
  --account-name stdocflow
```

- [ ] Anotar a `AZURE_STORAGE_CONNECTION_STRING`

### 2.4. Container Registry (ACR)

```bash
az acr create \
  --resource-group rg-docflow \
  --name acrdocflow \
  --sku Basic \
  --admin-enabled true
```

- [ ] Anotar credenciais: `az acr credential show --name acrdocflow`

### 2.5. App Service Plan + Web App

```bash
# Plan
az appservice plan create \
  --name plan-docflow \
  --resource-group rg-docflow \
  --sku B1 \
  --is-linux

# Web App (container)
az webapp create \
  --resource-group rg-docflow \
  --plan plan-docflow \
  --name docflow-webapp \
  --deployment-container-image-name acrdocflow.azurecr.io/docflow:latest
```

---

## 3. Configurar variáveis de ambiente

### 3.1. Criar o arquivo `.env` local

```bash
cp .env.example .env
```

### 3.2. Preencher cada variável

| Variável | Onde pegar | Exemplo |
|----------|-----------|---------|
| `DATABASE_URL` | Seção 2.2 acima | `postgresql://docflowadmin:Senh@123@docflow-pgserver.postgres.database.azure.com:5432/docflow?sslmode=require` |
| `AZURE_STORAGE_CONNECTION_STRING` | Seção 2.3 acima | `DefaultEndpointsProtocol=https;AccountName=stdocflow;AccountKey=...` |
| `AZURE_STORAGE_CONTAINER` | Nome do container criado | `docflow-documents` |
| `AZURE_API_KEY` | Portal Azure → Mistral OCR → Keys | `sk-...` ou token do endpoint |
| `MISTRAL_OCR_ENDPOINT` | Portal Azure → Mistral OCR → Endpoint | `https://azu-opensource-hub.services.ai.azure.com/providers/mistral/azure/ocr` |
| `MISTRAL_OCR_MODEL` | Modelo do OCR | `mistral-document-ai-2505` |
| `BRAIN_TOKEN` | Token de autenticação do Peers Brain | Pedir ao admin da API |
| `BRAIN_API_URL` | URL do endpoint de chat | **CONFIRMAR:** `https://backend-cgdvfuabhqdkakd0.z03.azurefd.net/api/chat` |
| `BRAIN_PROJECT_ID` | ID do projeto no Peers Brain | `pocvtal` |
| `BRAIN_DATABASE_IDS` | IDs dos databases (separados por vírgula) | `4:053b8123-b89d-4e3a-ac2f-c619ddfb5244:110059,4:053b8123-b89d-4e3a-ac2f-c619ddfb5244:110061` |

### 3.3. Configurar variáveis no Azure App Service

```bash
az webapp config appsettings set \
  --resource-group rg-docflow \
  --name docflow-webapp \
  --settings \
    DATABASE_URL="postgresql://..." \
    AZURE_STORAGE_CONNECTION_STRING="..." \
    AZURE_STORAGE_CONTAINER="docflow-documents" \
    AZURE_API_KEY="..." \
    MISTRAL_OCR_ENDPOINT="https://azu-opensource-hub..." \
    MISTRAL_OCR_MODEL="mistral-document-ai-2505" \
    BRAIN_TOKEN="..." \
    BRAIN_API_URL="https://backend-cgdvfuabhqdkakd0..." \
    BRAIN_PROJECT_ID="pocvtal" \
    BRAIN_DATABASE_IDS="4:053b8123..."
```

---

## 4. Setup local (desenvolvimento)

```bash
# 1. Clonar
git clone <URL_DO_REPO_DEVOPS> && cd docflow

# 2. Criar venv
python -m venv .venv
source .venv/bin/activate   # Linux/Mac
# .venv\Scripts\activate    # Windows

# 3. Instalar dependências
pip install -r requirements.txt

# 4. Copiar e preencher .env
cp .env.example .env
# Editar o .env com seus valores

# 5. Rodar
streamlit run app.py
```

- [ ] Acesse `http://localhost:8501`
- [ ] Sidebar deve aparecer com branding PEERS (fundo azul escuro, logo com EE em lime)

---

## 5. Copiar schemas do projeto original

Os schemas JSON definem a estrutura de extração para cada tipo de documento. Copie do repositório original `MigracaoPocFirst`:

```bash
# Fluxo recebimento (4 obrigatórios + extras)
cp energisa/data/schemas/recebimento/arrecadacao_de_receitas_federais.json  schemas/recebimento/
cp energisa/data/schemas/recebimento/comprovante_de_pagamento.json         schemas/recebimento/
cp energisa/data/schemas/recebimento/relatorio_de_declaracao_completa.json  schemas/recebimento/
cp energisa/data/schemas/recebimento/recibo_de_entrega.json                schemas/recebimento/
cp energisa/data/schemas/recebimento/resumo_debitos.json                   schemas/recebimento/
cp energisa/data/schemas/recebimento/resumo_creditos.json                  schemas/recebimento/
cp energisa/data/schemas/recebimento/relatorio_debitos_dctfweb.json        schemas/recebimento/
cp energisa/data/schemas/recebimento/relatorio_creditos_dctfweb.json       schemas/recebimento/

# Fluxo parcelamento
cp energisa/data/schemas/parcelamento/requerimento_parcelamento.json       schemas/parcelamento/

# Fluxo compensação
cp energisa/data/schemas/compensacao/recibo_perdcomp.json                  schemas/compensacao/
cp energisa/data/schemas/compensacao/relatorio_perdcomp.json               schemas/compensacao/
```

**Nota:** O projeto já vem com os 4 schemas obrigatórios do fluxo recebimento. Os extras são para futura expansão.

- [ ] Verificar que cada JSON é válido: `python -c "import json; json.load(open('schemas/recebimento/arrecadacao_de_receitas_federais.json'))"`

---

## 6. Testar localmente

### 6.1. Verificar sintaxe de todo o projeto

```bash
python -m py_compile config.py
python -m py_compile database.py
python -m py_compile storage.py
python -m py_compile theme.py
python -m py_compile app.py
python -m py_compile pipeline/ocr.py
python -m py_compile pipeline/classifier.py
python -m py_compile pipeline/extractor.py
python -m py_compile pipeline/validator.py
python -m py_compile pipeline/orchestrator.py
```

Todos devem retornar sem erro.

### 6.2. Testar conexão com o banco

```bash
python -c "
from database import init_db, SessionLocal, Company
init_db()
session = SessionLocal()
print(f'Tabelas criadas. Companies: {session.query(Company).count()}')
session.close()
print('DB OK')
"
```

### 6.3. Testar conexão com Azure Blob

```bash
python -c "
from storage import get_storage
s = get_storage()
print(f'Storage type: {type(s).__name__}')
blobs = s.list_blobs()
print(f'Blobs existentes: {len(blobs)}')
print('Storage OK')
"
```

### 6.4. Testar Mistral OCR (com um PDF real)

```bash
python -c "
from pipeline.ocr import ocr_pdf
with open('test.pdf', 'rb') as f:
    text = ocr_pdf(f.read())
print(f'OCR retornou {len(text)} caracteres')
print(text[:500])
"
```

### 6.5. Testar Peers Brain API

```bash
python -c "
from pipeline.classifier import _call_llm
resp = _call_llm('Responda apenas: OK')
print(f'Brain API response: {resp}')
"
```

### 6.6. Teste end-to-end no Streamlit

1. `streamlit run app.py`
2. Ir em **Empresas** → cadastrar "PRISME SOLUCOES AMBIENTAIS"
3. Ir em **Upload** → selecionar empresa → upload de PDFs de teste
4. Ir em **Processamento** → clicar "Executar pipeline"
5. Ir em **Relatórios** → verificar checks

---

## 7. Configurar Azure DevOps

### 7.1. Criar repositório

- [ ] Ir no Azure DevOps → Project → Repos
- [ ] Criar repo "docflow"
- [ ] Push inicial:

```bash
git init
git add .
git commit -m "feat: DocFlow v0.1.0 — POC inicial"
git remote add origin <URL_DO_REPO>
git push -u origin main
```

### 7.2. Criar Service Connections

No Azure DevOps → Project Settings → Service Connections:

- [ ] **Docker Registry** → Azure Container Registry
  - Nome: `acr-connection`
  - Registry: `acrdocflow.azurecr.io`

- [ ] **Azure Resource Manager** → subscription
  - Nome: `azure-subscription`

### 7.3. Criar variáveis no pipeline

No Azure DevOps → Pipelines → Library → Variable Group:

- [ ] Grupo: `docflow-vars`
  - `ACR_NAME` = `acrdocflow`
  - Todas as variáveis do `.env` (marcar sensitive como secret)

### 7.4. Criar pipeline

- [ ] Pipelines → New Pipeline → Azure Repos Git → selecionar "docflow"
- [ ] Apontar para o `azure-pipelines.yml` existente no repo
- [ ] Rodar o pipeline manualmente para validar

---

## 8. Deploy no Azure (produção)

### 8.1. Build & push manual (primeiro deploy)

```bash
# Login no ACR
az acr login --name acrdocflow

# Build
docker build -t acrdocflow.azurecr.io/docflow:v0.1.0 .
docker build -t acrdocflow.azurecr.io/docflow:latest .

# Push
docker push acrdocflow.azurecr.io/docflow:v0.1.0
docker push acrdocflow.azurecr.io/docflow:latest
```

### 8.2. Configurar App Service para usar o container

```bash
az webapp config container set \
  --resource-group rg-docflow \
  --name docflow-webapp \
  --docker-custom-image-name acrdocflow.azurecr.io/docflow:latest \
  --docker-registry-server-url https://acrdocflow.azurecr.io \
  --docker-registry-server-user acrdocflow \
  --docker-registry-server-password '<ACR_PASSWORD>'
```

### 8.3. Configurar porta

```bash
az webapp config appsettings set \
  --resource-group rg-docflow \
  --name docflow-webapp \
  --settings WEBSITES_PORT=8501
```

### 8.4. Reiniciar e verificar

```bash
az webapp restart --resource-group rg-docflow --name docflow-webapp

# Ver logs
az webapp log tail --resource-group rg-docflow --name docflow-webapp
```

- [ ] Acessar `https://docflow-webapp.azurewebsites.net`
- [ ] Verificar que a tela de login/dashboard carrega com branding PEERS

---

## 9. Validações pós-deploy

### Checklist de saúde

- [ ] Webapp abre sem erro 500
- [ ] Sidebar com navegação funciona (Dashboard, Upload, Processamento, Relatórios, Empresas)
- [ ] Cadastro de empresa funciona (testar criar + verificar que aparece na lista)
- [ ] Upload de PDF funciona (arquivo vai pro Azure Blob)
- [ ] OCR processa (verificar logs: "OCR OK: X caracteres extraídos")
- [ ] Classificação funciona (documento recebe um tipo)
- [ ] Extração funciona (JSON extraído aparece para download)
- [ ] Validação funciona (relatório com checks aparece)
- [ ] Download de JSON extraído funciona

### Verificar recursos Azure

- [ ] Blob Storage → container `docflow-documents` → PDFs estão lá
- [ ] PostgreSQL → tabelas `companies`, `document_batches`, `documents`, `validation_reports` existem
- [ ] App Service → Health check retorna OK (`/​_stcore/health`)

---

## 10. Operação do dia a dia

### Fluxo do usuário

1. **Empresas** → cadastrar nova empresa (nome + CNPJ)
2. **Upload** → selecionar empresa, escolher fluxo (recebimento/parcelamento), arrastar PDFs
3. **Processamento** → acompanhar status (OCR → Classificação → Extração → Validação)
4. **Relatórios** → ver checks detalhados, baixar JSON
5. **Dashboard** → visão geral de métricas

### Monitoramento

```bash
# Logs em tempo real
az webapp log tail --resource-group rg-docflow --name docflow-webapp

# Métricas
az monitor metrics list \
  --resource docflow-webapp \
  --resource-group rg-docflow \
  --resource-type Microsoft.Web/sites \
  --metric Requests
```

---

## 11. Troubleshooting

| Sintoma | Causa provável | Solução |
|---------|---------------|---------|
| App não abre (502) | Container não subiu | `az webapp log tail` → verificar erro de import/dependência |
| "BRAIN_TOKEN não configurado" | `.env` ou App Settings incompleto | Verificar variáveis com `az webapp config appsettings list` |
| OCR retorna texto vazio | PDF escaneado com baixa qualidade | Testar com outro PDF; verificar se `AZURE_API_KEY` está válida |
| Classificação retorna JSON inválido | LLM retornou formato inesperado | Verificar logs; pode precisar ajustar prompt |
| Validação com tudo "Failed" | Extração veio com campos faltando | Verificar JSONs extraídos; comparar com schemas esperados |
| Blob upload falha | Connection string inválida | `az storage account show-connection-string --name stdocflow` |
| Banco não conecta | Firewall do PostgreSQL | Adicionar IP/Allow Azure Services no firewall rules |
| Docker build falha | Dependência não instalou | Verificar `requirements.txt`; testar `pip install` local |

---

## 12. Pendências e próximos passos

### Confirmar antes de ir pra produção

- [ ] **URL exata da API Peers Brain** — estou usando `BRAIN_API_URL`, confirmar se o path `/api/chat` está correto
- [ ] **database_ids de produção** — os IDs do Postman são os mesmos de produção?
- [ ] **Autenticação** — o app hoje não tem login. Precisa? (Azure AD? Basic auth?)
- [ ] **SSL** — o App Service já fornece HTTPS por padrão com `*.azurewebsites.net`

### Melhorias planejadas (pós-POC)

- [ ] Adicionar retry com backoff no Mistral OCR (hoje só tem no Peers Brain)
- [ ] Validação do JSON extraído contra o schema (Pydantic models)
- [ ] Logging estruturado com Application Insights (Azure Monitor)
- [ ] Processamento assíncrono (fila com Azure Service Bus ou Celery)
- [ ] Autenticação via Azure AD
- [ ] Migrar schemas para banco (em vez de arquivos JSON)
- [ ] Testes unitários para regras de validação
- [ ] Testes de regressão dos prompts
- [ ] Domínio customizado (ex: `docflow.peers.com.br`)

---

## Estrutura de arquivos

```
docflow/
├── app.py                  # Streamlit — 5 páginas (Dashboard, Upload, Processamento, Relatórios, Empresas)
├── config.py               # Settings centralizadas via env vars
├── database.py             # SQLAlchemy models (PostgreSQL)
├── storage.py              # Azure Blob Storage (com fallback local)
├── theme.py                # CSS customizado com brand PEERS
├── pipeline/
│   ├── ocr.py              # Mistral Document AI (Azure) — PDF → Markdown
│   ├── classifier.py       # Peers Brain API — Markdown → tipo de documento
│   ├── extractor.py        # Peers Brain API — Markdown + schema → JSON estruturado
│   ├── validator.py        # Python puro — validações cruzadas entre documentos
│   └── orchestrator.py     # Coordena: OCR → Classificação → Extração → Validação
├── schemas/
│   ├── recebimento/        # 4 schemas obrigatórios + extras
│   ├── parcelamento/       # Schema de requerimento
│   └── compensacao/        # Schemas PerdComp
├── Dockerfile              # Container para Azure App Service
├── azure-pipelines.yml     # CI/CD para Azure DevOps
├── requirements.txt        # Dependências Python
├── .env.example            # Template de variáveis de ambiente
└── .gitignore
```
