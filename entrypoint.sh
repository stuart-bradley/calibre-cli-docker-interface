#!/usr/bin/env bash
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
PORT="${CALIBRE_WEB_CLI_PORT:-8084}"

# When invoked as non-root (e.g. `docker run --user 1026:100 …` for ad-hoc
# maintenance, or someone using compose's `user:` directive), skip the
# user/group setup and the chown — they would fail without CAP_CHOWN /
# CAP_SETUID. The caller has already chosen the identity; just exec.
if [ "$(id -u)" -ne 0 ]; then
  exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port "$PORT" \
    --workers 1 \
    --no-access-log
fi

# Root path: provision user/group matching PUID/PGID, then drop privileges.
if ! getent group "$PGID" >/dev/null; then
  groupadd -g "$PGID" appgrp
fi
if ! getent passwd "$PUID" >/dev/null; then
  useradd -u "$PUID" -g "$PGID" -M -N -s /bin/false appuser
fi

# Ensure /data is writable by the app user. `|| true` because the bind mount may
# be owned by a different UID on the host and chown can fail without root caps.
mkdir -p /data/snapshots

# Seed Calibre's config + a writable HOME (CALIBRE_CONFIG_DIRECTORY and HOME are
# set in the Dockerfile to live under /data). The Amazon.com metadata plugin's
# `server` pref must be "amazon" — the default "auto" routes through Google/Bing
# site:amazon.com searches that are bot-blocked in this container and return no
# results. Written every start so the setting is guaranteed regardless of any
# stale config on the persistent volume.
mkdir -p "${CALIBRE_CONFIG_DIRECTORY:-/data/calibre-config}/metadata_sources" "${HOME:-/data/home}"
printf '{\n  "server": "amazon"\n}\n' \
  > "${CALIBRE_CONFIG_DIRECTORY:-/data/calibre-config}/metadata_sources/Amazon.com.json"

chown -R "$PUID:$PGID" /data || true

# CRITICAL: --workers 1 is non-negotiable. The in-memory job queue lives in
# this process; spawning multiple worker processes would silently break the
# single-writer guarantee for metadata.db (see plan §Architecture).
exec gosu "$PUID:$PGID" uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "$PORT" \
  --workers 1 \
  --no-access-log
