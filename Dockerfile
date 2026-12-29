# Stage 1: Frontend build
FROM node:22-slim AS frontend-build
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Backend build
FROM python:3.12-slim AS backend-build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --compile-bytecode
COPY . .
# The app user cannot write into the image, so bytecode that is not built here
# is compiled again at every start. The default timestamp check is deliberate:
# a source file mounted over the image's copy still wins over the old bytecode.
RUN python -m compileall -q comicarr alembic

# Stage 3: Runtime
FROM python:3.12-slim AS runtime
# The base image ships the standard library without bytecode. Parts the server
# never imports are left out to keep the image small.
RUN python -m compileall -q \
    -x 'site-packages|idlelib|lib2to3|pydoc_data|tkinter|turtledemo' /usr/local/lib/python3.*
ARG COMICARR_BUILD_ID
ARG COMICARR_BUILD_COMMIT
WORKDIR /opt/comicarr
RUN apt-get update && apt-get install -y --no-install-recommends \
    git p7zip-full unrar-free unar gosu \
    && rm -rf /var/lib/apt/lists/*
COPY --from=backend-build /app /opt/comicarr
COPY --from=frontend-build /app/frontend/dist /opt/comicarr/frontend/dist
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENV COMICARR_BUILD_ID=${COMICARR_BUILD_ID} \
    COMICARR_BUILD_COMMIT=${COMICARR_BUILD_COMMIT} \
    PATH="/opt/comicarr/.venv/bin:$PATH"
EXPOSE 8090
VOLUME ["/config", "/comics"]
ENTRYPOINT ["/entrypoint.sh"]
CMD []
