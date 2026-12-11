FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY . .
# Secrets and Catalyst endpoints (OPENAI_*, DAPR_GRPC_ENDPOINT, DAPR_HTTP_ENDPOINT,
# DAPR_API_TOKEN) come from Nasiko secrets at runtime, never from this image.
# HOME and the graph folder are chosen at startup by runtime_env.py (the host may run
# with a read-only filesystem and an unwritable HOME).
ENV APP_PORT=8000 PYTHONUNBUFFERED=1
EXPOSE 8000
CMD [".venv/bin/python", "app.py"]
