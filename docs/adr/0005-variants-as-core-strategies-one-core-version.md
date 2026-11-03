# ADR-0005: Project variants as core strategies; one core version for all projects

## Status

Accepted · 2026-10-19 · Amended by [ADR-0012](0012-project-skills-per-task-from-the-integration-branch.md) (prompts and skills)

## Context

Projects share the idea of the loop but differ in places: how a ticket states what it must
deliver (scenario IDs in a spec vs. acceptance criteria), whether GitHub rulesets merge
sub-PRs or the supervisor must, which checks the gate runs, whether lint warnings count, extra
autofix steps, toolchain commands. Copies of the code let each project change anything, and
they drifted.

## Decision

- **The core knows no project.** Project-specific values come from the registry (ADR-0004) or
  from `.ticketloop/` in the project repo: `project.yaml`, prompt slot texts, a Dockerfile
  layered on the core's base image.
- **Variants are core strategies** with a fixed set of values (`contract`, `ticket_types`,
  `merge.sub_pr`, `gate.checks`, `lint.warnings_fail`, …). A project selects and parametrises.
  A new variant is added to the core and is available to every project. Project code that
  replaces core behaviour is an escape hatch that needs a written reason.
- **Prompts belong to the core** with named slots for project rules; replacing a whole prompt
  is allowed and logged.
- **Roles and their permissions belong to the core** (the reviewer cannot write); a project
  only picks the model per role.
- **One core version for all.** `main` is deployed to the server and applies to every project
  at once. Improvements and fixes apply everywhere; new behavioural variants are opt-in with
  the previous behaviour as default.
- **Config compatibility:** `project.yaml` has a schema version; new options have defaults;
  an older schema is read with a warning. `ticketloop validate` checks a project's config;
  the core's tests run against example configurations that cover every strategy value.

## Consequences

- A core change needs no change in the projects in the normal case.
- The core grows a strategy for every real difference; the inventory of differences is the
  test of whether a strategy is warranted.
- A project cannot pin an old core version; a regression hits all projects, which the example
  configs and structural tests have to catch.
- Skills (ticket writing, PR description, verification) stay in the projects; the contract
  formats per strategy are documented in the core so the skills can follow them.
