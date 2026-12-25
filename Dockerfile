FROM python:3.14.2-slim-bookworm@sha256:34bb71a7de6dbecc839d8d6f8aaff8c4bf67ce01634764eaf929cb64d3ae315e AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
ENV APP_DATA_PROJECT_ROOT=/app
WORKDIR /app

FROM base AS dependencies
RUN --mount=type=bind,source=.docker-wheels,target=/wheels,readonly \
    --mount=type=bind,source=requirements-runtime.lock,target=/tmp/requirements.lock,readonly \
    python -m pip install --no-cache-dir --no-compile --no-index \
        --find-links=/wheels --prefix=/install/usr/local -r /tmp/requirements.lock \
    && chmod 0755 /install /install/usr /install/usr/local \
    && find /install -depth -exec touch -h -d @0 {} +

FROM base AS application
RUN --mount=type=bind,source=.docker-wheels,target=/wheels,readonly \
    python -m pip install --no-cache-dir --no-index --find-links=/wheels setuptools==82.0.1
COPY pyproject.toml ./
COPY src ./src
RUN python -m pip install --no-deps --no-build-isolation --no-compile --prefix=/install .

FROM base AS runtime
RUN useradd --uid 10001 --no-create-home appdata \
    && mkdir -p /data/board-library /data/app-releases /data/community-media \
    && chown 10001:10001 /data/board-library /data/app-releases /data/community-media
COPY --link --from=dependencies /install/ /
COPY --link --from=application /install/ /usr/local/
COPY --link pyproject.toml alembic.ini ./
COPY --link migrations ./migrations
USER 10001:10001
EXPOSE 8000
ENV UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN=45
CMD ["app-data", "serve"]
