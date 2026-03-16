FROM python:3.12-slim

WORKDIR /app

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential libpq-dev curl \
    && rm -rf /var/lib/apt/lists/*

# Python deps (produção: PostgreSQL + Azure Blob)
COPY requirements-prod.txt .
RUN pip install --no-cache-dir -r requirements-prod.txt

# App
COPY . .

# Streamlit config
RUN mkdir -p /root/.streamlit
RUN echo '\
[server]\n\
headless = true\n\
port = 8501\n\
enableCORS = false\n\
enableXsrfProtection = false\n\
\n\
[theme]\n\
primaryColor = "#E1FF00"\n\
backgroundColor = "#FFFFFF"\n\
secondaryBackgroundColor = "#EFF6F8"\n\
textColor = "#011334"\n\
font = "sans serif"\n\
' > /root/.streamlit/config.toml

EXPOSE 8501

HEALTHCHECK CMD curl --fail http://localhost:8501/_stcore/health || exit 1

ENTRYPOINT ["streamlit", "run", "app.py", "--server.address=0.0.0.0"]
