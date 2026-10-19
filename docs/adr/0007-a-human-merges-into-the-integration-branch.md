# ADR-0007: A human merges into the integration branch

## Status

Accepted · 2026-10-19

## Context

Inside an epic, sub-PRs are small and judged by hard checks and a reviewer agent; merging
them automatically keeps the loop moving. A PR into the integration branch is different: it
carries a whole epic or a standalone ticket, and what lands there reaches shared environments.
Green CI alone does not tell whether a merge is low-risk.

## Decision

- The loop never merges into the integration branch. It merges only sub-PRs into `epic/*`
  (strategy `merge.sub_pr`).
- For an epic PR and a standalone PR, in this order: branch review (refactoring commit) → CI
  green (with the fix loop of ADR-0006) → **PR description** (summary, evidence that really
  exists, merge risk: one-way or two-way door, blast radius, recommendation) → **live
  verification** (an independent agent drives the running app; verdict per head SHA as status
  `live-verification` and a comment) → `needs-human`, green or red.
- When the integration branch moves on, the loop merges it in, and CI, description and live
  verification run again on the new head: a verdict is valid only for the SHA it was made on.
- After the human merges, the loop closes the epic or ticket.

## Consequences

- Every merge into the integration branch is a deliberate human act, made with a description
  and a live verdict at hand. `needs-human` also means "done, please check".
- One description job and one live verification per PR.
- A description written before a later fix push can be slightly stale; the live verdict
  always names its SHA.
