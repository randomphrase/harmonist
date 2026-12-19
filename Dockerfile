# Harmonist — Bandcamp → MusicBrainz → Plex tagging tool.
#
# The CSS bundle (static/harmonist.css) is pre-built and committed, so the
# runtime image needs no Node/Tailwind toolchain — just Python + runtime deps.
# Browser JavaScript and web fonts are copied from locked npm packages in a
# build-only stage.
#
# Built for linux/amd64 and linux/arm64; published to GHCR by CI. To build
# locally: docker build -t harmonist:latest .
FROM node:26-bookworm-slim AS browser-assets
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY scripts/build_browser_assets.sh ./scripts/
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.13.16 AS uv

FROM python:3.15-slim AS python-deps
COPY --from=uv /uv /usr/local/bin/uv
# The pinned source dependency is built here; Git stays out of the final image.
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev

FROM python:3.15-slim
RUN apt-get update && apt-get install -y --no-install-recommends libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/*

ENV HARMONIST_MUSIC_DIR=/music \
    HARMONIST_CONFIG_DIR=/config \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH

# Signals "running in a container" — the app omits log-line timestamps and lets
# the log driver stamp at capture (use `docker logs -t`).
ENV HARMONIST_IN_CONTAINER=1

WORKDIR /app

# Copy the whole package + root-level templates/static. main.py locates
# templates/ and static/ by walking up from its own path to the project root
# (/app), so we install editable and run from here.
COPY pyproject.toml uv.lock LICENSE ./
COPY --from=python-deps /app/.venv /app/.venv
COPY src ./src
COPY templates ./templates
COPY static ./static
COPY --from=browser-assets /build/static/vendor ./static/vendor

# The build's git commit, baked so the app logs which build it's running at
# startup (avoids testing a stale deploy). Placed AFTER dependency installation so a new SHA
# only invalidates this cheap layer, not the dependency build. CI passes
# --build-arg GIT_SHA=<sha>; a plain `docker build` leaves it "unknown".
ARG GIT_SHA=unknown
ENV HARMONIST_GIT_SHA=${GIT_SHA}

# Library + config live on bind mounts (see docker-compose.yml). Created so the
# defaults resolve even before anything is mounted.
RUN mkdir -p /music /config
VOLUME ["/music", "/config"]

EXPOSE 8000

# Probe the address selected at startup, including any host and port overrides.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "from harmonist.web.container import healthcheck; healthcheck()"]

CMD ["python", "-m", "harmonist.web.container"]
