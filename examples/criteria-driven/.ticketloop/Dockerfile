# syntax=docker/dockerfile:1
# This project's layer on the core's base image. The apps' package.json name no
# packageManager, so pnpm is pinned here like in the CI workflows.
ARG BASE_IMAGE=ticketloop-runner:latest
FROM ${BASE_IMAGE}
ARG PNPM_VERSION=10.25.0
COPY . /tmp/src
RUN set -eux; \
    corepack prepare "pnpm@${PNPM_VERSION}" --activate; \
    for dir in apps/backend apps/web-app; do (cd "/tmp/src/$dir" && pnpm fetch --store-dir /opt/pnpm-store); done; \
    rm -rf /tmp/src
