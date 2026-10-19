#!/usr/bin/env bash
# Provision a server for ticketloop: Docker (rootful) + Sysbox, the isolated network for run
# containers and its firewall, swap, uv, the directory layout under /opt/ticketloop and a
# systemd user session for the loop's user. Idempotent: safe to run again after an upgrade or
# on a fresh Ubuntu 24.04.
#
#   sudo bash server/provision.sh
#
# Settings (environment):
#   LOOP_USER        user that runs the supervisor              (default: agent)
#   SYSBOX_VERSION   Sysbox CE release                          (default: 0.7.1)
#   SYSBOX_SHA256    expected sha256 of the .deb, from the Sysbox install docs (optional;
#                    without it the script prints the hash for you to compare)
#   RUNS_NETWORK     Docker network of the run containers       (default: ticketloop-runs)
#   RUNS_SUBNET      its subnet                                 (default: 172.30.0.0/16)
#   SWAP_SIZE        swap file size if the host has no swap     (default: 4G, "0" = none)
#
# What it does not do (see docs/operations.md): private network access (e.g. a VPN) and SSH
# hardening, bot identities, model credentials, the registry, the supervisor units.
set -euo pipefail

LOOP_USER="${LOOP_USER:-agent}"
SYSBOX_VERSION="${SYSBOX_VERSION:-0.7.1}"
SYSBOX_SHA256="${SYSBOX_SHA256:-}"
RUNS_NETWORK="${RUNS_NETWORK:-ticketloop-runs}"
RUNS_SUBNET="${RUNS_SUBNET:-172.30.0.0/16}"
SWAP_SIZE="${SWAP_SIZE:-4G}"
ROOT_DIR="/opt/ticketloop"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$(id -u)" -eq 0 ]] || fail "run as root (sudo bash $0)"
. /etc/os-release
[[ "${ID}" == "ubuntu" ]] || fail "Ubuntu expected, found ${ID}"
id "$LOOP_USER" >/dev/null 2>&1 || fail "user $LOOP_USER does not exist (create it first, see docs/operations.md)"

step "Docker (rootful daemon; run containers get their own dockerd through Sysbox)"
if ! command -v docker >/dev/null 2>&1 || ! dpkg -s docker-ce >/dev/null 2>&1; then
  apt-get update
  apt-get install -y ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker.service docker.socket
# The docker group is root on the host. Accepted: the loop's user is trusted; what must not
# reach the host are the agents, and they run in Sysbox containers.
usermod -aG docker "$LOOP_USER"

step "Sysbox ${SYSBOX_VERSION}"
if ! docker info --format '{{json .Runtimes}}' | grep -q '"sysbox-runc"'; then
  if [[ -n "$(docker ps -q)" ]]; then
    fail "the Sysbox installer restarts Docker; stop running containers first (docker ps)"
  fi
  apt-get install -y jq
  deb="/tmp/sysbox-ce_${SYSBOX_VERSION}.linux_amd64.deb"
  curl -fsSL -o "$deb" "https://downloads.nestybox.com/sysbox/releases/v${SYSBOX_VERSION}/sysbox-ce_${SYSBOX_VERSION}-0.linux_amd64.deb"
  if [[ -n "$SYSBOX_SHA256" ]]; then
    echo "${SYSBOX_SHA256}  ${deb}" | sha256sum -c -
  else
    echo "sha256 of the downloaded package (compare with the release page):"
    sha256sum "$deb"
  fi
  apt-get install -y "$deb"
  rm -f "$deb"
fi
docker info --format '{{json .Runtimes}}' | grep -q '"sysbox-runc"' || fail "sysbox-runc is not registered with Docker"
systemctl is-active --quiet sysbox || fail "sysbox service is not running (systemctl status sysbox)"

step "Network ${RUNS_NETWORK} (${RUNS_SUBNET}, no traffic between run containers)"
if ! docker network inspect "$RUNS_NETWORK" >/dev/null 2>&1; then
  docker network create --driver bridge \
    --subnet "$RUNS_SUBNET" \
    --opt "com.docker.network.bridge.name=br-${RUNS_NETWORK:0:12}" \
    --opt com.docker.network.bridge.enable_icc=false \
    "$RUNS_NETWORK"
fi
[[ "$(docker network inspect "$RUNS_NETWORK" --format '{{index .Options "com.docker.network.bridge.enable_icc"}}')" == "false" ]] \
  || fail "$RUNS_NETWORK allows inter-container traffic; remove it (docker network rm $RUNS_NETWORK) and run again"

step "Firewall: run containers reach the internet, nothing private and not the host"
install -m 0755 "$HERE/ticketloop-runs-firewall.sh" /usr/local/sbin/ticketloop-runs-firewall
sed "s#@RUNS_SUBNET@#${RUNS_SUBNET}#" "$HERE/ticketloop-runs-firewall.service" > /etc/systemd/system/ticketloop-runs-firewall.service
systemctl daemon-reload
systemctl enable ticketloop-runs-firewall.service
systemctl restart ticketloop-runs-firewall.service

step "Swap"
if [[ "$SWAP_SIZE" != "0" ]] && [[ -z "$(swapon --show --noheadings)" ]]; then
  fallocate -l "$SWAP_SIZE" /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon --show

step "uv (the supervisor's Python environment)"
if ! sudo -u "$LOOP_USER" bash -lc 'command -v uv' >/dev/null 2>&1; then
  sudo -u "$LOOP_USER" bash -lc 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi

step "Directories under ${ROOT_DIR}"
install -d -o "$LOOP_USER" -g "$LOOP_USER" -m 755 "$ROOT_DIR"
install -d -o "$LOOP_USER" -g "$LOOP_USER" -m 700 "$ROOT_DIR"/{projects.d,secrets,state}
install -d -o "$LOOP_USER" -g "$LOOP_USER" -m 750 "$ROOT_DIR"/{logs,projects}
for file in config.env run.env; do
  [[ -e "$ROOT_DIR/$file" ]] || install -o "$LOOP_USER" -g "$LOOP_USER" -m 600 /dev/null "$ROOT_DIR/$file"
done
grep -q '^TICKETLOOP_RUN_NETWORK=' "$ROOT_DIR/config.env" || echo "TICKETLOOP_RUN_NETWORK=${RUNS_NETWORK}" >> "$ROOT_DIR/config.env"

step "systemd user session for ${LOOP_USER} without login (supervisor timer)"
loginctl enable-linger "$LOOP_USER"

step "Done"
cat <<MSG
Next (as ${LOOP_USER}; log in again so the docker group applies):
  docker run --rm --runtime=sysbox-runc --network ${RUNS_NETWORK} alpine true   # Sysbox works
  bash ${HERE}/check-isolation.sh                                              # isolation probes
Then: docs/operations.md, "Install the core" and "Register a project".
MSG
