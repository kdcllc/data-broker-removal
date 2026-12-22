# dbr: the data-broker removal agent, run as an Azure Container Apps job, and the
# owner's web UI (`dbr web`) as a scale-to-zero container app from the same image.
# The image holds code only. Household data is mounted at /data at run time.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first, from the lock file, so code changes reuse this layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --extra azure --extra web
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --extra azure --extra web

FROM python:3.12-slim
ENV PATH=/app/.venv/bin:$PATH
RUN useradd --create-home --uid 10001 dbr
COPY --from=build /app/.venv /app/.venv
USER dbr
ENV PYTHONUNBUFFERED=1 \
    DBR_SENDING_ENABLED=false
# `dbr web` listens here (the web container app only; the job opens no port).
EXPOSE 8000
ENTRYPOINT ["dbr"]
CMD ["check"]
