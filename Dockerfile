FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Calibre version + SHA256s pinned. Update both whenever bumping CALIBRE_VERSION.
# Hashes computed via `curl -sL <url> | sha256sum`.
ARG CALIBRE_VERSION=9.8.0
ARG CALIBRE_SHA256_AMD64=bab10c55562a2cdae140396d9a2c966511418059eb39d1e642b58254f60a2639
ARG CALIBRE_SHA256_ARM64=e9ace1a39388b2ac2ba51450a2713a2bb4d1bd4d88af1af745238137838a5328

# libasound2 provides libasound.so.2 — the sole system lib missing for
# PyQt6.QtWebEngineCore. Without it the Amazon.com metadata plugin's Qt WebEngine
# scraper fails to import ("libasound.so.2: cannot open shared object file") and
# every metadata lookup returns no results.
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-venv \
      libmtp9 \
      libasound2 \
      libegl1 libopengl0 libgl1 libglx-mesa0 \
      libfreetype6 libfontconfig1 libnss3 \
      libxcb-cursor0 libxkbcommon0 libxkbcommon-x11-0 \
      libxcomposite1 libxdamage1 libxrandr2 libxtst6 libxi6 libxrender1 \
      libxslt1.1 libxkbfile1 \
      libdbus-1-3 libgssapi-krb5-2 \
      fontconfig \
      xz-utils wget curl gosu ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Calibre from upstream — pinned version, SHA256-verified per arch.
# Pulling the tarball directly (instead of the wget|sh installer) lets us pin
# and verify; the installer is just a thin wrapper around this anyway. After
# extraction the binaries (calibre, calibredb, ebook-convert, fetch-ebook-metadata,
# calibre-debug, ...) live under /opt/calibre and are already executable —
# symlink each into /usr/local/bin so they're on PATH without modifying the env.
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) suffix="x86_64"; expected="${CALIBRE_SHA256_AMD64}";; \
        arm64) suffix="arm64";  expected="${CALIBRE_SHA256_ARM64}";; \
        *) echo "unsupported arch: $arch" >&2; exit 1;; \
    esac; \
    url="https://download.calibre-ebook.com/${CALIBRE_VERSION}/calibre-${CALIBRE_VERSION}-${suffix}.txz"; \
    wget -nv -O /tmp/calibre.txz "$url"; \
    echo "${expected}  /tmp/calibre.txz" | sha256sum -c -; \
    mkdir -p /opt/calibre; \
    tar -xJf /tmp/calibre.txz -C /opt/calibre; \
    rm /tmp/calibre.txz; \
    for bin in calibre calibredb ebook-convert ebook-meta ebook-viewer ebook-edit \
               ebook-polish ebook-device fetch-ebook-metadata lrf2lrs lrs2lrf \
               calibre-server calibre-smtp calibre-customize calibre-debug \
               markdown-calibre web2disk; do \
        if [ -f "/opt/calibre/$bin" ]; then \
            ln -sf "/opt/calibre/$bin" "/usr/local/bin/$bin"; \
        fi; \
    done; \
    command -v calibre-debug; \
    command -v calibredb; \
    command -v ebook-convert; \
    command -v fetch-ebook-metadata

WORKDIR /app
# The app's `data_path` default is `./data` (handy for local non-container
# dev); inside the image it would resolve to /app/data, which is owned by
# root and not writable by the unprivileged runtime user. Pin it to /data
# so the image matches the bind-mount + entrypoint chown contract.
ENV DATA_PATH=/data
# Metadata download runs Calibre's Amazon.com plugin, whose scraper embeds
# Chromium via Qt WebEngine. In this headless container that needs:
#   - offscreen Qt platform (no display),
#   - Chromium's sandbox disabled (no userns/CAP_SYS_ADMIN here — it otherwise
#     aborts with "Running as root without --no-sandbox is not supported"),
#   - a writable HOME + config dir (entrypoint creates and chowns these).
# The Amazon plugin's `server` pref is seeded to "amazon" by entrypoint.sh: the
# default "auto" routes lookups through Google/Bing site:amazon.com searches,
# which are bot-blocked here and return nothing; "amazon" queries Amazon
# directly (reachable) and matches by ASIN/ISBN/title.
ENV QT_QPA_PLATFORM=offscreen \
    QTWEBENGINE_CHROMIUM_FLAGS="--no-sandbox --disable-gpu" \
    CALIBRE_CONFIG_DIRECTORY=/data/calibre-config \
    HOME=/data/home
# Copy everything pip needs to build the wheel: pyproject.toml declares
# `readme = "README.md"` so hatchling reads it during metadata generation.
COPY pyproject.toml README.md /app/
COPY app /app/app
RUN pip install --no-cache-dir --break-system-packages /app

EXPOSE 8084

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
