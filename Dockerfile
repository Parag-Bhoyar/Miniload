FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml ./
COPY miniload ./miniload
COPY alembic.ini ./
COPY migrations ./migrations
COPY scripts ./scripts

RUN pip install --upgrade pip && pip install .

# Default command overridden per service in docker-compose.yml
CMD ["uvicorn", "miniload.controller.app:app", "--host", "0.0.0.0", "--port", "8000"]
