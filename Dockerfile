FROM python:3.13-slim

WORKDIR /app

# Install system deps for psycopg2
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

COPY app/ .
COPY alembic.ini /alembic.ini

# Default: run API server
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
