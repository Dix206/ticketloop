# syntax=docker/dockerfile:1
# This project's layer on the core's base image. Build context: a clean export of the
# integration branch. Seed the pnpm store for every app's lockfile (entrypoint.sh copies it
# onto the container's /vol) and install Chromium in the version the end-to-end app pins.
ARG BASE_IMAGE=ticketloop-runner:latest
FROM ${BASE_IMAGE}
COPY . /tmp/src
RUN set -eux; \
    for dir in apps/backend apps/web-app apps/cms apps/auth/theme apps/e2e; do (cd "/tmp/src/$dir" && pnpm fetch --store-dir /opt/pnpm-store); done; \
    PW="$(jq -r '.devDependencies["@playwright/test"] // .dependencies["@playwright/test"]' /tmp/src/apps/e2e/package.json | tr -d '^~')"; \
    npx -y "playwright@$PW" install --with-deps chromium; \
    rm -rf /tmp/src /root/.npm/_cacache
