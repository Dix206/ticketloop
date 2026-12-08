#!/usr/bin/env bash
# Probe what a run container can reach. Run as the loop user after provision.sh; every line must say ok.
#   bash server/check-isolation.sh
set -uo pipefail  # no -e: a failed probe is counted, not fatal

NETWORK="${TICKETLOOP_RUN_NETWORK:-ticketloop-runs}"
IMAGE="curlimages/curl:8.10.1"
failures=0

probe() {  # probe <expect: open|blocked> <description> <url>
  local expect="$1" what="$2" url="$3" got
  if docker run --rm --runtime=sysbox-runc --network "$NETWORK" --dns 1.1.1.1 "$IMAGE" -sS -m 5 -o /dev/null "$url" >/dev/null 2>&1; then
    got=open
  else
    got=blocked
  fi
  if [[ "$got" == "$expect" ]]; then
    echo "ok       $what ($got)"
  else
    echo "FAILED   $what: expected $expect, got $got"
    failures=$((failures + 1))
  fi
}

gateway="$(docker network inspect "$NETWORK" --format '{{(index .IPAM.Config 0).Gateway}}')"
public_ip="$(ip -4 route get 1.1.1.1 | awk '{for (i = 1; i <= NF; i++) if ($i == "src") print $(i + 1)}')"
# The host's address on a private overlay network, if any (VPN_IP, else Tailscale's when installed).
vpn_ip="${VPN_IP:-$(tailscale ip -4 2>/dev/null | head -n1 || true)}"

probe open    "internet (GitHub)"                    https://github.com
probe open    "npm registry"                         https://registry.npmjs.org/
probe blocked "cloud metadata 169.254.169.254"       http://169.254.169.254/
probe blocked "host via bridge gateway $gateway"     "http://$gateway:22/"
probe blocked "host via public IP $public_ip"        "http://$public_ip:22/"
[[ -n "$vpn_ip" ]] && probe blocked "host via VPN IP $vpn_ip" "http://$vpn_ip:22/"
probe blocked "VPN range (100.100.100.100)"   http://100.100.100.100/
probe blocked "private range 10.0.0.1"               http://10.0.0.1/
probe blocked "private range 192.168.0.1"            http://192.168.0.1/

# Two run containers must not see each other.
peer="$(docker run -d --rm --runtime=sysbox-runc --network "$NETWORK" python:3.12-alpine python -m http.server 8080)"
sleep 3
peer_ip="$(docker inspect "$peer" --format "{{(index .NetworkSettings.Networks \"$NETWORK\").IPAddress}}")"
probe blocked "another run container $peer_ip"       "http://$peer_ip:8080/"
docker rm -f "$peer" >/dev/null

# Inner Docker works without --privileged.
if docker run --rm --runtime=sysbox-runc --network "$NETWORK" -e DOCKER_HOST=unix:///var/run/docker.sock docker:27-dind sh -c 'dockerd >/dev/null 2>&1 & for i in $(seq 30); do docker info >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'; then
  echo "ok       inner dockerd starts without --privileged"
else
  echo "FAILED   inner dockerd does not start in a Sysbox container"
  failures=$((failures + 1))
fi

echo
# For the monitoring stack (ADR-0009), where it is set up; ticketloop-isolation.timer runs this daily.
metrics_dir="${TICKETLOOP_ROOT:-/opt/ticketloop}/metrics"
if [[ -d "$metrics_dir" ]]; then
  tmp="$metrics_dir/.isolation.prom.$$"
  {
    echo "# HELP ticketloop_isolation_failures Failed probes of the last isolation check."
    echo "# TYPE ticketloop_isolation_failures gauge"
    echo "ticketloop_isolation_failures $failures"
    echo "# HELP ticketloop_isolation_last_run_timestamp_seconds When the isolation check last ran."
    echo "# TYPE ticketloop_isolation_last_run_timestamp_seconds gauge"
    echo "ticketloop_isolation_last_run_timestamp_seconds $(date +%s)"
  } > "$tmp" && mv "$tmp" "$metrics_dir/isolation.prom"
fi
if [[ "$failures" -eq 0 ]]; then echo "isolation: ok"; else echo "isolation: $failures FAILED"; exit 1; fi
