# Quotes API access control service. One image runs the API, migrations and quotesctl.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
  PYTHONUNBUFFERED=1 \
  PIP_NO_CACHE_DIR=1

RUN useradd --create-home --uid 10001 quotes
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && pip check
COPY pyproject.toml alembic.ini README.md ./
COPY src ./src
COPY migrations ./migrations
RUN pip install --no-deps .

USER quotes
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=5 CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status==200 else 1)"
CMD ["quotesctl", "serve", "--host", "0.0.0.0", "--port", "8000"]
