FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install locked runtime dependencies first so source changes reuse this layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

RUN useradd --create-home --shell /usr/sbin/nologin app \
    && chown -R app:app /app

ENV PATH="/app/.venv/bin:$PATH"
USER app

EXPOSE 8000

ENTRYPOINT ["contained_ssh_mcp"]
CMD ["--config", "config.yaml", "--transport", "http"]
