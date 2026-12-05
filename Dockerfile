FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml alembic.ini ./
COPY src src
COPY alembic alembic
COPY codifiers codifiers
RUN pip install --no-cache-dir .
CMD ["python", "-m", "master_kassa.bot"]
