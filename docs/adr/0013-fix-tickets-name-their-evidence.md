# ADR-0013: Fix tickets name their evidence; an unproven fix waits for a human

## Status

Accepted · 2026-12-09

## Context

A `fix` ticket was an `impl` ticket without REQ-IDs: it needed acceptance criteria, and the
implement skill was told to reproduce the defect with a failing test first. Nothing in the loop
knew whether that had happened. A defect report from a user or an error tracker names what goes
wrong, not the criteria a fix must meet, and a defect that cannot be reproduced still came back as
a pull request that looked as finished as any other.

Debugging practice orders the proof of a fix: the defect seen in the running system and a test
that was red before the fix is the strongest; a test alone that hits the faulty path is weaker;
a cause the developer only suspects is no proof. A suspected fix merged without a word is how a
defect returns as "fixed" twice.

## Considered options

- **A new ticket type `bug`.** Another type in the core and in every project for what `fix`
  already names.
- **A gate check that runs the new tests on the base and expects them red.** A proof no agent can
  fake, but a new kind of gate run, and the decision was that the reviewer judges it from the
  failing output the implementer hands over.
- **Hold back an unproven fix entirely, only a diagnosis.** Safe, but a human releasing it gets
  nothing to look at.
- **The fix names its evidence; an unproven one is pushed without a pull request** (chosen).

## Decision

- **A `fix` ticket may describe its defect** (`## Observed`, `## Expected`, optional
  `## Steps to reproduce`) instead of listing acceptance criteria, in both contracts. Its
  deliverables are then the defect itself (`contract.DEFECT_CRITERIA`).
- **The implementer writes a diagnosis** (`diagnosis.md` in the job directory): its first line
  names the evidence, `reproduced`, `test` or `suspected`, followed by the attempts, the cause,
  the fix, the criteria it derived, the failing test output from before the fix, and the steps a
  verifier drives (or `Live: not verifiable: <reason>`). The core prompt fixes only this hand-over;
  how a defect is reproduced and proven is the project's `skills.implement.fix` (ADR-0012). The
  implementer of a `fix` gets the Playwright MCP browser the verifier uses, under Claude Code and
  under opencode (there for this one call, through `OPENCODE_CONFIG_CONTENT`).
- **`reproduced` and `test` open the pull request** as before. Its body names the evidence, the
  diagnosis goes on the issue as a tagged comment, and the reviewer and the verifier get it with
  the ticket.
- **`suspected` opens none.** After a green gate the supervisor pushes the branch, comments the
  diagnosis with the diff, notes the branch in the issue's marker and sets `needs-human`. A human
  who sets `agent:ready` again releases the fix: the next run starts from that branch, gets the
  diagnosis and the answers of people with write access below it, and its pull request carries
  the label `bug:unverified` unless the run now reproduced the defect.
- **The verifier of a `fix` proves the defect gone as high up as it reaches**: the UI, else the
  app's API, logs or mails. A defect with no surface in the running app is `ok: null` with the
  reason, never `FAIL`; the test in the change is its proof.

## Consequences

- A human sees on every fix how far it is proven, and decides on every unproven one before a pull
  request exists.
- Red before green rests on the reviewer reading the failing output the implementer reports, not on
  a run of the gate; a fabricated output is caught only by reading the test against the diagnosis.
- A held fix keeps its branch, which no pull request owns until it is released or the issue is
  closed.
- The diagnosis is container output: it is posted as text and capped, and the answers that reach a
  resumed run come only from logins with write access.
