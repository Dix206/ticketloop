# ADR-0006: The hard gate is a fix loop over related tests; CI on the PR is the full check

## Status

Accepted · 2026-10-19

## Context

Run containers are slow (a few CPUs, limited memory). Running whole test suites per ticket,
several times (implementer, gate, coverage), took most of a ticket's time; tests that only
fail under load blocked tickets; a fixer that sees one category of failure at a time needs
more rounds.

## Decision

**Task gate** (after `implement`, `review-fix`, `resolve`):

1. Autofix without an agent (formatter, lint fix), committed; formatting never costs a round.
2. One check pass that does not stop at the first failure: static checks of every touched app;
   the tests reachable from the diff through the module graph (`vitest related`,
   `jest --findRelatedTests`), once; the whole suite only when the diff touches suite-wide
   files (config, setup, lockfile); the checks the project's strategy enables (diff coverage
   from the same run, spec coverage, script checks). Tests of an app with a red type check
   do not run.
3. Failed test files are re-run once unchanged; what passes now is flaky.
4. **One** fixer call with every finding of the round (a report file when large).
5. Targeted re-check: static checks of the apps involved, the failed test files plus the tests
   related to the fixer's changes, the strategy checks that were red. No complete run at the end.

Exits: green; only flakes left (green, with a note on the PR); round budget spent; two rounds
in a row with the same findings (no progress); wall clock (blocked, no infrastructure
restart); infrastructure failure (restart the run, do not re-prompt). Test timeouts are
multiplied in the container; global coverage thresholds are off there; CI is unchanged.

**PR into the integration branch:** CI runs the complete check. Red checks go to a fix job
with the failing test cases from the CI reports and the log tail of every other red step.
Failures that are red on the integration branch too are pre-existing and go to a human. Up to
a configured number of rounds; two rounds with the same findings end it.

## Consequences

- A task passes the gate in minutes instead of half an hour.
- What the module graph cannot see (configuration, fixtures referenced by string paths) is
  caught only by CI on the PR, where the fix loop handles it.
- The checks that judge a run come from the run image, not from the branch under work.

## Amendment · 2026-10-28: CI is the complete check, the gate never has to be

A complete backend run in the gate took 70 to 120 minutes under memory pressure, hit the gate's wall clock twice
(a ticket and an epic) and held the only slot meanwhile. The gate keeps its job (fast feedback on what the diff can
reach); what only a complete run can show is the CI's on the PR, where the fix loop already handles it.

- **Suite-wide change.** The gate no longer runs the complete suite for it. It runs the tests reachable from the rest
  of the change plus the app's `suite_wide.smoke` files and notes on the PR that CI runs the rest. An app that wants the
  old behaviour sets `suite_wide.tests: all`. The same rule applies to the re-check after a crashed run.
- **Budget spent in the tests.** When the static checks are green and the wall clock runs out in the tests (or the
  checks after them), the gate ends green and names what it did not run (`unverified`), also on the PR. A budget spent
  with red findings is still a timeout.
- **Refactoring pass (`branch-review`).** The gate checks the whole change statically, but runs only the tests of what the
  refactoring changed (`tests_since`: the head before the reviewer ran). The tickets of the branch passed their own gates;
  diff coverage is not measured again here, CI measures it on the PR.
- **eslint looks only at the change.** The gate's eslint check is the project's command with its paths replaced
  by the lintable files (`lint:`) of the change and `--no-warn-ignored`; it lints the whole app when the change touches
  eslint's configuration (`eslint.config.*`, `.eslintrc*`, `package.json`, the lockfile, `tsconfig*.json`), when the
  command is not a plain eslint call, or when eslint cannot run on the files (exit 2). typecheck, knip and depcruise
  see the whole app; CI lints everything on the PR.
- **Jest runs are always split** (complete, related or by file) into sequential processes: the runner lists the
  test files the run would run (`--listTests`) and runs `tests.suites_per_process` of them (25) per process, or
  `tests.shards` processes when that is set, so one process does not grow over hundreds of files. The processes run
  one after the other, not in parallel (the e2e specs share a database). If the listing fails, the run is one process.

