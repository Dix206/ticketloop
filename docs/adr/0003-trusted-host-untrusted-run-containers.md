# ADR-0003: Trusted host, untrusted run containers (Sysbox)

## Status

Accepted · 2026-10-19

## Context

Agents write code, install dependencies, start Compose stacks, run browsers and search the
web without a human in between, with permission prompts off. The server also holds a GitHub
token with write access and model credentials, and people work on it interactively.

Requirements: a run reaches nothing on the server beyond what its job needs (no secrets, no
other projects, no other runs, no host services, no private network); a run can use Docker
itself; several runs run in parallel without colliding; no GitHub token inside a run. The
server may lack nested virtualisation (`/dev/kvm`), which rules out microVM sandboxes.

## Considered options

- Runs as a separate host user with rootless Docker: shared network, Docker and loopback;
  parallel runs collide on fixed container names and ports.
- Containers with the host Docker socket: the socket is root on the host.
- MicroVM sandboxes: strongest boundary, but need KVM.
- **One Sysbox container per job** (chosen).

## Decision

- **Sysbox** as container runtime: every run container gets its own dockerd through user
  namespaces, without `--privileged` and without the host socket. One container per job,
  removed afterwards; a warm container may be started ahead and adopted when its fingerprint
  matches. A per-slot volume keeps the inner image cache.
- **Network:** all run containers on one network without inter-container traffic; internet
  allowed (package registries, model APIs, web search); private ranges, the tailnet,
  link-local and the host blocked by a firewall; public DNS.
- **No GitHub token in a container.** The trusted clone is mounted read-only; commits leave as
  a git bundle and are pushed by the supervisor. Model credentials go in; agents need them.
- **The host orchestrates, the container executes.** The supervisor alone talks to GitHub and
  decides; jobs run their flows on the host and call single runner steps in the container.
  The checks that judge a run come from the image, not from the branch under work.
- Limits per container (memory, CPUs, pids) are configuration.

## Consequences

- Compose files run unchanged inside a run; parallelism is a number in the config.
- A compromised run can damage its own branch and, through the PR flow, at most the
  integration branch, never production or the server.
- Sysbox is a dependency of the server setup; the isolation check script verifies it.
- `docker cp` does not work with the inner Docker volume; files move via `docker exec` streams.
