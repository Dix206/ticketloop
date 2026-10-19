#!/bin/sh
# PID 1 of a run container: its own dockerd (Sysbox makes that work without --privileged),
# the pnpm store copied onto /vol, then idle until the supervisor has run the job via
# `docker exec` and removes the container. The supervisor may start it ahead of any job
# (sandbox.prewarm), so everything slow belongs before the ready file.
set -eu

# Not WORKDIR /vol/work: the runner deletes and re-clones it, and under Sysbox a dockerd whose
# cwd was deleted fails every overlay mount with "no such file or directory".
cd /
dockerd >/var/log/dockerd.log 2>&1 &

# /vol is the container's own volume (sandbox.run_args). pnpm hardlinks from the store into
# node_modules; from the image's overlay every link is a full copy and install takes 20 min,
# from the same volume it is a link. Copied once per container, never shared between jobs.
STORE_SEED=/opt/pnpm-store
STORE="${npm_config_store_dir:-/vol/pnpm-store}"
if [ -d "$STORE_SEED" ] && [ ! -d "$STORE" ]; then
  mkdir -p "$(dirname "$STORE")"
  cp -a "$STORE_SEED" "$STORE.partial"
  mv "$STORE.partial" "$STORE"
fi

i=0
until docker info >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 90 ]; then
    echo "dockerd did not come up" >&2
    tail -n 50 /var/log/dockerd.log >&2 || true
    exit 1
  fi
  sleep 1
done

# /var/lib/docker is the slot's volume: keep its image cache, drop whatever the previous job left.
docker ps -aq | xargs -r docker rm -f >/dev/null 2>&1 || true
docker volume prune -af >/dev/null 2>&1 || true
docker network prune -f >/dev/null 2>&1 || true
touch /run/ticketloop-ready

exec sleep infinity
