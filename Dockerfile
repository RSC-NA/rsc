# syntax=docker/dockerfile:1

# The bot as a container image, for a later move off the uv environment under systemd.
# docs/deployment.md has the commands. compose.yaml builds and runs it as the `bot` service.
#
# Both stages use the Python version in .python-version. uv is told not to download another one,
# so the build fails if the two ever differ.

FROM python:3.11.15-slim-bookworm AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv
# Three dependencies come from git repositories, and uv clones them with git.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked


FROM python:3.11.15-slim-bookworm

# The state and log folders are created here with the bot's user as owner, so a named volume
# mounted on either one starts with that owner.
RUN groupadd --system --gid 10001 rsc \
    && useradd --system --uid 10001 --gid rsc --home-dir /app --shell /usr/sbin/nologin rsc \
    && install -d -o rsc -g rsc -m 0700 /var/lib/rsc-bot /var/log/rsc-bot

WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY alembic.ini ./
COPY rsc ./rsc
# The bot's user cannot write to /app, so the bytecode is built now.
RUN ./.venv/bin/python -m compileall -q rsc

ENV PATH=/app/.venv/bin:$PATH \
    STATE_DIRECTORY=/var/lib/rsc-bot \
    LOG_DIR=/var/log/rsc-bot

USER rsc
EXPOSE 8008

# 503 makes urlopen raise, so the check fails until the gateway is ready and the database answers.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8008/healthz', timeout=4)"]

CMD ["python", "-m", "rsc"]
