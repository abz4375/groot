#!/bin/sh
# Starts as root only to prepare a mounted data volume (e.g. Railway's, which is
# root-owned), then drops to the unprivileged `app` user for the real process.
set -e
if [ "$(id -u)" = "0" ]; then
    if [ -n "${DATA_DIR:-}" ]; then
        mkdir -p "$DATA_DIR/.gemini/antigravity-cli" "$DATA_DIR/.claude" "$DATA_DIR/workspace"
        chown -R app:app "$DATA_DIR"
    fi
    exec setpriv --reuid=10001 --regid=10001 --init-groups "$@"
fi
exec "$@"
