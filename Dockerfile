# syntax=docker/dockerfile:1.7

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---------------------------------------------------------------------------
# Stage 1 — install the Google Antigravity CLI (agy)
#
# agy ships as a signed native binary, not as a pip/npm package. We install
# into a scratch stage and copy the single binary forward, keeping the runtime
# image free of the installer's build dependencies.
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS agy-installer

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ENV DEBIAN_FRONTEND=noninteractive \
    AGY_CLI_DISABLE_AUTO_UPDATE=true

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl bash coreutils \
    && rm -rf /var/lib/apt/lists/*

# Offline path: if vendor/agy/cli_linux_x64.tar.gz is in the build context
# (download it on the host; storage.googleapis.com can be very slow), install
# from it the same way install.sh does: verify sha512, extract the
# `antigravity` member and place it as `agy`. Otherwise fall back to the online
# installer, which fetches + verifies the SHA512 manifest itself.
# Build with --build-arg AGY_TARBALL_SHA512= to skip the check for a different
# release (default = manifests/linux_amd64.json, version 1.5.26).
ARG AGY_TARBALL_SHA512=329e6075826b130477140cc53d19c51dc92336d417283902d33414a0bef4e3fbc9c504c93d8c3174ed5e2449d9378edffefbaeaca0c0a1c40a4b2fb74fb7fe81
COPY vendor/ /tmp/vendor/
RUN set -eux; \
    tarball=/tmp/vendor/agy/cli_linux_x64.tar.gz; \
    if [ -f "$tarball" ]; then \
        if [ -n "${AGY_TARBALL_SHA512}" ]; then \
            echo "${AGY_TARBALL_SHA512}  $tarball" | sha512sum -c -; \
        fi; \
        stage="$(mktemp -d)"; \
        tar -xzf "$tarball" -C "$stage" antigravity; \
        cp "$stage/antigravity" /usr/local/bin/agy; \
        chmod +x /usr/local/bin/agy; \
        rm -rf "$stage"; \
    else \
        curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin; \
    fi; \
    rm -rf /tmp/vendor

RUN set -eux; \
    test -x /usr/local/bin/agy; \
    HOME=/tmp timeout 60 /usr/local/bin/agy --version 2>&1 | head -n 5 || true

# ---------------------------------------------------------------------------
# Stage 2 — install Claude Code CLI with npm on the official Node image. The
# runtime copies only the node binary and the global package.
# ---------------------------------------------------------------------------
FROM node:22-bookworm-slim AS claude-installer

ARG CLAUDE_CODE_VERSION=2.1.337
ENV DISABLE_AUTOUPDATER=1
RUN npm install -g --omit=dev "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# ---------------------------------------------------------------------------
# Stage 3 — base runtime: python + node + claude, no agy. Buildable alone with
# `docker build --target claude-base .` (no agy download needed).
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS claude-base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # agy stores everything under $HOME/.gemini/antigravity-cli
    HOME=/home/app \
    # Never let the CLI self-update inside a container
    AGY_CLI_DISABLE_AUTO_UPDATE=true \
    WORKSPACE_ROOT=/workspace \
    # Claude Code: keep all state (incl. .claude.json) inside the volume
    CLAUDE_CONFIG_DIR=/home/app/.claude \
    DISABLE_AUTOUPDATER=1 \
    # STRICT MODEL POLICY: claude-haiku-5-5 at low effort only. Also enforced by
    # /etc/claude-code/managed-settings.json, which users cannot override.
    ANTHROPIC_MODEL=claude-haiku-5-5 \
    CLAUDE_CODE_EFFORT_LEVEL=low \
    ANTHROPIC_DEFAULT_HAIKU_MODEL=claude-haiku-5-5 \
    ANTHROPIC_DEFAULT_SONNET_MODEL=claude-haiku-5-5 \
    ANTHROPIC_DEFAULT_OPUS_MODEL=claude-haiku-5-5 \
    CLAUDE_CODE_SUBAGENT_MODEL=claude-haiku-5-5

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        git \
        ripgrep \
        tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/app --shell /bin/bash app

COPY --from=claude-installer /usr/local/bin/node /usr/local/bin/node
COPY --from=claude-installer /usr/local/lib/node_modules/@anthropic-ai /usr/local/lib/node_modules/@anthropic-ai
COPY --chown=root:root --chmod=0644 docker/claude-code/managed-settings.json /etc/claude-code/managed-settings.json
RUN ln -s ../lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe /usr/local/bin/claude \
    && chmod 0755 /etc/claude-code \
    && mkdir -p /workspace /home/app/.gemini/antigravity-cli /home/app/.claude \
    && chown -R app:app /home/app /workspace

# ---------------------------------------------------------------------------
# Stage 4 — runtime
# ---------------------------------------------------------------------------
FROM claude-base AS runtime

COPY --from=agy-installer /usr/local/bin/agy /usr/local/bin/agy

WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY ui ./ui
COPY .claude/commands ./.claude/commands
COPY pyproject.toml ./

# Create the credential directories *in the image* and own them as `app`, so
# Docker seeds the named volumes with the right ownership on first use.
RUN mkdir -p /workspace /home/app/.gemini/antigravity-cli /home/app/.claude \
    && chown -R app:app /home/app /workspace

COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/entrypoint.sh

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

# tini reaps the agy/claude process groups when the container is stopped
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
