# Hosted MCP server (https://mcp.qeda.io/mcp). See src/qeda_mcp/hosted.py.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev && useradd --uid 10001 --no-create-home qeda
USER 10001

# QEDA_PUBLIC_URL (required): the endpoint as clients reach it, e.g. https://mcp.qeda.io/mcp
# QEDA_API_URL / QEDA_AUTH_ISSUER: default https://api.qeda.io
ENV HOST=0.0.0.0 PORT=8000
EXPOSE 8000
CMD ["/app/.venv/bin/qeda-mcp", "--transport", "streamable-http"]
