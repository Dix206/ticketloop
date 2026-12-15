# ADR-0015: The issue type says what a ticket is

## Status

Accepted · 2026-12-15

## Context

A ticket named its type in its body (`## Agent` → `- type: impl`), an epic its branch
(`- epic: epic/<slug>`). On the board nobody saw what an issue was without opening it: a bug, a
refactoring and a slice of an epic looked alike, and labels such as `bug` or `security` were the only
hint. A line of text is also easy to get wrong when a person edits a ticket by hand, and the parser
was the only one who read it.

GitHub offers issue types per organization: a field on every issue, shown in lists and on project
boards, filterable and groupable. They belong to the organization, and only an owner can create them.

A small feature had no way into the loop of its own: even one ticket needed an epic, because the spec
change needs a branch before the loop takes the ticket.

## Considered options

- **The body stays the source, the supervisor mirrors the type onto the issue type.** No dependency on
  the organization, but two places that say the same thing, and the visible one is only a copy.
- **Labels for the kind** (`kind:bug`, …). In reach of the bot, but they drown among the state labels
  (`agent:*`, `needs-human`, `sentry:*`) the board already shows.
- **The issue type is the source, the body holds only data** (chosen).

## Decision

- **The GitHub issue type decides the ticket type**, the body never names it (`contract.ISSUE_TYPES`):
  `Task` and `Feature` are `impl`, `Bug` is `fix`, `Refactor` is `refactor`, `Maintenance` is
  `security`. `Epic` is the container and never a ticket. A `- type:` or `- epic:` line is a contract
  violation, so a stale ticket skill shows at once.
- **A label refines a type where one type has two runs**: a `Task` with the label `journey` is the
  journey ticket of its epic. The internal ticket types, the skills per type and `ticket_types` stay
  as they are; only where the type is read changed.
- **The type fits the parent**: a `Task` is a sub-issue of an `Epic`, a `Feature` and an `Epic` have
  no parent, `Bug`, `Refactor` and `Maintenance` may do either. A parent that is no `Epic` is a
  violation too.
- **`## Agent` keeps the data**: `reqs`, `e2e-reqs`, `base`, and `branch`: an Epic names its branch
  there (`- branch: epic/<slug>`), a Feature may name its prepared branch
  (`- branch: feature/<number>-<slug>`) and the run builds on it, so a small feature's spec change can
  be pushed ahead without an epic. A ticket that needs no data has no `## Agent` section.
- **The organization's owner creates the types**, once and by hand (docs/setup.md). `bootstrap`
  fails and names the missing ones; the loop never creates them, its token cannot. The Sentry triage
  sets `Bug` on a defect itself.
- **No transition period**: `ticketloop migrate-issue-types` carries the open tickets of a repository
  over once; afterwards only the issue type is read.

## Consequences

- The board shows what each issue is, and changing the type there changes how the loop runs it.
  A wrong click is caught where it breaks the rules above; a plausible one (`Refactor` instead of
  `Bug`) is taken as meant.
- Every organization a project lives in needs the six types with exactly these names. A project in
  an organization without them stops at `bootstrap`, and each of its tickets is refused with the
  reason.
- Ticket skills of every project set the issue type when they create an issue (REST `type`).
