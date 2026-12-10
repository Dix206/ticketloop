# ADR-0014: Sentry issues become tickets; their outcome goes back to Sentry

## Status

Accepted · 2026-12-10

## Context

Errors in production collect in Sentry and wait there until someone looks. Some are defects in the
code, many are noise: browser extensions, bots, third-party scripts, network drops the code already
handles. Sentry keeps showing both until a human sorts them, and an issue whose fix was merged stays
unresolved until a human remembers to resolve it. The loop can fix defects
([ADR-0013](0013-fix-tickets-name-their-evidence.md)); what it lacked was a way in, and a way to
tell Sentry what became of an issue.

An event holds personal data: the user, IP address, cookies, request bodies, sometimes an address in
a message. GitHub is not a processor the projects name for that data, and the run container is not
trusted with credentials ([ADR-0003](0003-trusted-host-untrusted-run-containers.md)).

## Considered options

- **Sentry's GitHub integration creates the issues.** Every issue, noise included, lands on GitHub
  with its event data, and nothing sorts or syncs it.
- **A triage run straight from Sentry, a ticket only for a defect.** Less on GitHub, but what has
  been triaged would have to live in Sentry, against
  [ADR-0001](0001-github-is-the-only-state.md).
- **The supervisor opens a ticket per issue, a triage job sorts it, labels carry the outcome back**
  (chosen).

## Decision

- **The supervisor polls Sentry** with the project's token, which stays on the host (registry
  `sentry_token_file`). From the tick, at most every ten minutes per project
  (`ticketloop/sentry_sync.py`); a failure is logged and never stops the loop.
- **Every unresolved issue of the configured projects, in every environment, gets a ticket**
  labelled `sentry:triage`, with technical data only (`sentry.technical`): the error, the in-app
  frames, counts, release, environment, the link, and mail addresses, IP addresses and tokens
  masked. The hidden line `<!-- sentry:<id> -->` ties the ticket to its issue. New issues come in
  at once; the backlog, issues first seen more than a day ago, at most `sentry.backlog_per_day` a
  day, so it is worked off without crowding out the rest.
- **A triage job sorts each ticket** (`sentry-triage`, role `triager`, Claude Code read only, the
  project's `skills.sentry-triage`). It sees the latest event without the user, cookies,
  credentials and request bodies, with personal strings masked (`sentry.scrub`), and reads the
  code. A defect becomes a `fix` ticket with `agent:ready` and the project's `sentry.labels`; when
  in doubt it is a defect, because the fix's own evidence level catches what cannot be reproduced.
  Noise is archived in Sentry until it escalates, and its ticket is closed as not planned. A weekly
  `sentry:digest` issue lists last week's noise.
- **A closed ticket carries its outcome back**: closed as completed (its fix merged) resolves the
  issue in the next release, closed as not planned archives it until it escalates. `sentry:synced`
  records that. An issue unresolved again behind a synced ticket is a regression, or noise that
  escalated: it gets a new ticket that names the old one.

## Consequences

- Sentry shows what is still open; everything else is resolved or archived by the loop, and a
  human sees each decision as a ticket and each week's noise as one list.
- A wrong noise verdict hides a defect until it escalates or someone reads the digest; reopening the
  ticket with a comment and `sentry:triage` triages it again with that comment.
- "Resolved in the next release" needs releases in Sentry. A project without them gets plainly
  resolved issues, and the first event after the merge, even from a build without the fix, comes
  back as a regression.
- The issue list from Sentry is capped at ten pages of a hundred per pass; a larger backlog is
  reached as the most recently seen issues are worked off.
