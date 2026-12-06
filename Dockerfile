FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/var/cache/master-kassa/huggingface
ARG INSTALL_STT_LOCAL=1
COPY pyproject.toml alembic.ini ./
COPY src src
COPY alembic alembic
COPY codifiers codifiers
COPY docs/mcp_write_contract.json docs/mcp_write_contract.json
RUN case "$INSTALL_STT_LOCAL" in \
      1) pip install --no-cache-dir --only-binary=:all: '.[stt-local]' ;; \
      0) pip install --no-cache-dir . ;; \
      *) echo 'INSTALL_STT_LOCAL must be 0 or 1' >&2; exit 1 ;; \
    esac \
    && groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --home-dir /tmp app \
    && install -d -o app -g app -m 0750 "$HF_HOME"
USER app
CMD ["python", "-m", "master_kassa.bot"]
