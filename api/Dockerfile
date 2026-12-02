# One image, three jobs (see docker-entrypoint.sh):
#   api      gunicorn with uvicorn workers on :8000 (default)
#   worker   python -m app.jobs.worker (background jobs and schedules)
#   migrate  alembic upgrade head, then exit
#   cli ...  python -m app.cli ... (create-owner, rotate-data-keys, enqueue, check-config)
ARG PYTHON_VERSION=3.13
ARG UV_VERSION=0.9

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# ---------------------------------------------------------------- build: the virtualenv
FROM python:${PYTHON_VERSION}-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# dependencies first, so a code change does not reinstall them
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
# The production server. Pinned here until gunicorn and uvicorn-worker are in pyproject.toml;
# once they are, uv sync above installs them and this step does nothing.
RUN /opt/venv/bin/python -c "import gunicorn, uvicorn_worker" 2>/dev/null \
    || uv pip install --no-cache --python /opt/venv/bin/python "gunicorn==27.0.1" "uvicorn-worker==0.4.0"

# ---------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim AS runtime
ARG APP_VERSION=dev
LABEL org.opencontainers.image.title="mfd-office-api" \
      org.opencontainers.image.version="${APP_VERSION}"
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_VERSION=${APP_VERSION} \
    FILES_DIR=/data/files
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data/files && chown -R app:app /data
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --chown=root:root alembic.ini gunicorn.conf.py docker-entrypoint.sh ./
COPY --chown=root:root migrations ./migrations
COPY --chown=root:root app ./app
RUN chmod 0755 docker-entrypoint.sh && python -m compileall -q app migrations
USER app
EXPOSE 8000
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health/live', timeout=4).status == 200 else 1)"]
ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["api"]
