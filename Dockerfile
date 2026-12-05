FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY chabagan chabagan
COPY config config
COPY fixtures fixtures
COPY scripts scripts
ENV DATABASE_PATH=/data/platform.db
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "chabagan.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
