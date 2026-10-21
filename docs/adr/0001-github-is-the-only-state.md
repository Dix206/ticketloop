# ADR-0001: GitHub is the only state; the supervisor is a reconciler

## Status

Accepted · 2026-10-19

## Context

The loop works on items that live for hours or days: a ticket waits for its blockers, a PR
goes through review, conflict resolution, CI fix rounds and live verification. The process
that drives them restarts (deploys, crashes, server reboots), and jobs get killed from outside
(OOM, time limits). Humans act on the same items at any time: they relabel, comment, push,
merge.

## Decision

GitHub holds all state: labels, one marker comment per issue/PR (counters such as review
rounds, fix rounds, attempts, verdicts per head SHA), commit statuses (`agent-review`,
`live-verification`) and the provenance block in the PR description (ADR-0009). The supervisor stores nothing that decides
what happens next.

Every tick builds a snapshot of each project from GitHub, **derives** each item's state from
it, and acts. Whether a job runs is asked of systemd, not of a label: `agent:running` without
a live unit is a crash and is cleaned up (branch discarded, back to `agent:ready`).

No framework-held state across jobs: no workflow engine, no checkpointer, no database. State
inside a job lives in memory and dies with the job.

## Consequences

- A restart loses nothing; a crashed job is redone from scratch by the next tick.
- Humans can steer with labels and comments; the loop sees it on the next tick.
- No inbound port and no webhooks: polling (every 5 minutes and right after each job) is the
  price, and it is acceptable for work measured in minutes.
- Every rule must be computable from a snapshot, which keeps `decide` a pure, testable function.
- Long-running state must fit into a marker comment; anything bigger (logs, evidence) stays on
  the server and is only linked.
