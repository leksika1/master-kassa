FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.lock ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.lock
COPY pyproject.toml alembic.ini ./
COPY src src
COPY alembic alembic
COPY codifiers codifiers
COPY docs/mcp_write_contract.json docs/mcp_write_contract.json
RUN python -m pip install --no-cache-dir --no-build-isolation --no-deps . \
    && python -m pip check \
    && groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --home-dir /tmp app
USER app
CMD ["python", "-m", "master_kassa.bot"]
