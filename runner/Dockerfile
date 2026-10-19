# syntax=docker/dockerfile:1
# Base image of every project's run container (`ticketloop-runner`). Built by the supervisor
# from a clean export of the core (build context = core repo root); each project builds its
# own image on top (`.ticketloop/Dockerfile`, `FROM ${BASE_IMAGE}`). Runs under Sysbox: every
# job gets its own dockerd and network namespace, no --privileged, no host Docker socket.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    # Claude Code refuses --dangerously-skip-permissions as root unless it knows it is sandboxed.
    IS_SANDBOX=1 \
    PATH=/opt/node/bin:/root/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONPATH=/opt/ticketloop-runner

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

# Node 24, checksum-verified; pnpm via corepack (a project without `packageManager` pins it in its layer).
RUN set -eux; \
    V="$(curl -fsSL https://nodejs.org/dist/index.json | python3 -c "import json,sys; print(next(r['version'] for r in json.load(sys.stdin) if r['version'].startswith('v24.')))")"; \
    cd /tmp; \
    curl -fsSLO "https://nodejs.org/dist/$V/node-$V-linux-x64.tar.xz"; \
    curl -fsSL "https://nodejs.org/dist/$V/SHASUMS256.txt" | grep " node-$V-linux-x64.tar.xz" | sha256sum -c -; \
    mkdir -p /opt/node; \
    tar -xJf "node-$V-linux-x64.tar.xz" -C /opt/node --strip-components=1; \
    rm "node-$V-linux-x64.tar.xz"; \
    corepack enable

# Agent CLIs. Pin with --build-arg when a release breaks the loop (TICKETLOOP_IMAGE_BUILD_ARGS).
ARG OPENCODE_VERSION=latest
ARG CLAUDE_CODE_VERSION=latest
RUN npm install -g "opencode-ai@${OPENCODE_VERSION}" "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force

RUN git config --system safe.directory '*' \
 && git config --system init.defaultBranch main

COPY runner /opt/ticketloop-runner/runner
# Chromium for the live verification's Playwright MCP, in the Playwright version its pinned
# package depends on. The core's opencode permissions (no agent reads a .env file) apply to
# every run; roles are written per job (runner/roles.py).
RUN set -eux; \
    MCP="$(jq -r '.mcpServers.playwright.args[] | select(startswith("@playwright/mcp@"))' /opt/ticketloop-runner/runner/mcp/playwright.json)"; \
    PW="$(npm view "$MCP" dependencies.playwright | tr -d '^~')"; \
    npx -y "playwright@$PW" install --with-deps chromium; \
    mkdir -p /root/.config/opencode; \
    cp /opt/ticketloop-runner/runner/opencode.json /root/.config/opencode/opencode.json; \
    install -m 0755 /opt/ticketloop-runner/runner/entrypoint.sh /usr/local/bin/ticketloop-entrypoint; \
    rm -rf /root/.npm/_cacache

# Every pnpm in the container (runner and agents alike) uses the store on /vol; one that used
# another store would refuse the node_modules the runner installed. A project layer seeds
# /opt/pnpm-store (`pnpm fetch --store-dir /opt/pnpm-store`); entrypoint.sh copies it onto /vol.
ENV npm_config_store_dir=/vol/pnpm-store

WORKDIR /vol
ENTRYPOINT ["/usr/local/bin/ticketloop-entrypoint"]
