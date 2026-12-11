FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY . .
# Secrets and Catalyst endpoints (OPENAI_*, DAPR_GRPC_ENDPOINT, DAPR_HTTP_ENDPOINT,
# DAPR_API_TOKEN) come from Nasiko secrets at runtime, never from this image.
# The platform runs the container as a user whose HOME (/nonexistent) can't be written;
# CrewAI writes under ~/.local/share on import.
ENV APP_PORT=8000 BRIEFING_DB=/tmp/briefing.relate PYTHONUNBUFFERED=1 HOME=/tmp XDG_DATA_HOME=/tmp/.local/share
EXPOSE 8000
CMD [".venv/bin/python", "app.py"]
