#!/bin/sh
# Egress rules for the run containers' network: internet yes; private ranges, link-local
# (cloud metadata), carrier-grade NAT (VPN overlays) and the host itself no. Idempotent;
# re-applied by ticketloop-runs-firewall.service after every Docker start (iptables rules do
# not survive a reboot).
set -eu
SUBNET="${1:?usage: ticketloop-runs-firewall <runs-subnet>}"

has() { iptables -C "$@" 2>/dev/null; }

# Docker creates DOCKER-USER on start; wait for it.
i=0
until iptables -L DOCKER-USER -n >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -lt 30 ] || { echo "DOCKER-USER chain missing" >&2; exit 1; }
  sleep 1
done

# Forwarded traffic (to other machines): drop private destinations. -I puts each rule on
# top, so the ESTABLISHED rule inserted last ends up first.
for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 127.0.0.0/8 224.0.0.0/4; do
  has DOCKER-USER -s "$SUBNET" -d "$net" -j DROP || iptables -I DOCKER-USER -s "$SUBNET" -d "$net" -j DROP
done
has DOCKER-USER -s "$SUBNET" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN \
  || iptables -I DOCKER-USER -s "$SUBNET" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN

# Traffic to the host itself (its gateway address on the bridge, its public IP, anything
# it listens on): new connections from run containers are dropped.
has INPUT -s "$SUBNET" -m conntrack --ctstate NEW -j DROP \
  || iptables -I INPUT -s "$SUBNET" -m conntrack --ctstate NEW -j DROP

echo "ticketloop-runs firewall active for $SUBNET"
