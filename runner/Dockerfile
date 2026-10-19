# syntax=docker/dockerfile:1
# Run container of the veridu agent loop. Built by `python3 -m supervisor build-image` from a
# clean export of develop (build context = repo root), run under Sysbox: every job gets its
# own dockerd and network namespace, no --privileged, no host Docker socket.
# Layout and contract: tools/agent-runner/README.md.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    # Claude Code refuses --dangerously-skip-permissions as root unless it knows it is sandboxed.
    IS_SANDBOX=1 \
    PATH=/opt/node/bin:/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONPATH=/opt/veridu-runner \
    RUNNER_SCRIPTS_DIR=/opt/veridu-runner/scripts

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg git jq python3 xz-utils make g++ procps iproute2 iptables unzip \
 && install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" \
      > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-compose-plugin \
 && rm -rf /var/lib/apt/lists/*

# Node 24 (the repo requires >=24 <25), checksum-verified; pnpm comes from packageManager via corepack.
RUN set -eux; \
    V="$(curl -fsSL https://nodejs.org/dist/index.json | python3 -c "import json,sys; print(next(r['version'] for r in json.load(sys.stdin) if r['version'].startswith('v24.')))")"; \
    cd /tmp; \
    curl -fsSLO "https://nodejs.org/dist/$V/node-$V-linux-x64.tar.xz"; \
    curl -fsSL "https://nodejs.org/dist/$V/SHASUMS256.txt" | grep " node-$V-linux-x64.tar.xz" | sha256sum -c -; \
    mkdir -p /opt/node; \
    tar -xJf "node-$V-linux-x64.tar.xz" -C /opt/node --strip-components=1; \
    rm "node-$V-linux-x64.tar.xz"; \
    corepack enable

# Agent CLIs. Pin with --build-arg when a release breaks the loop (SUPERVISOR_IMAGE_BUILD_ARGS).
ARG OPENCODE_VERSION=latest
ARG CLAUDE_CODE_VERSION=latest
RUN npm install -g "opencode-ai@${OPENCODE_VERSION}" "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force

RUN git config --system safe.directory '*' \
 && git config --system init.defaultBranch main

# Warm caches from develop: the pnpm store for every app's lockfile and Chromium for Playwright.
# The store is only a seed: entrypoint.sh copies it onto the container's /vol, next to the
# workspace, because hardlinks out of an image layer are full copies under overlayfs.
# Then keep only what runs here: the runner and the gate scripts (develop's, not the branch's).
COPY . /tmp/src
RUN set -eux; \
    for app in backend web-app payload-cms e2e keycloak/keycloakify; do (cd "/tmp/src/apps/$app" && pnpm fetch --store-dir /opt/pnpm-store); done; \
    PW="$(jq -r '.devDependencies["@playwright/test"] // .dependencies["@playwright/test"]' /tmp/src/apps/e2e/package.json | tr -d '^~')"; \
    npx -y "playwright@$PW" install --with-deps chromium; \
    mkdir -p /opt/veridu-runner; \
    cp -r /tmp/src/tools/agent-runner/runner /opt/veridu-runner/runner; \
    cp -r /tmp/src/scripts /opt/veridu-runner/scripts; \
    install -m 0755 /tmp/src/tools/agent-runner/entrypoint.sh /usr/local/bin/veridu-entrypoint; \
    rm -rf /tmp/src /root/.npm/_cacache

# Every pnpm in the container (runner and agents alike) uses the store on /vol; one that used
# another store would refuse the node_modules the runner installed.
ENV npm_config_store_dir=/vol/pnpm-store

WORKDIR /vol
ENTRYPOINT ["/usr/local/bin/veridu-entrypoint"]
