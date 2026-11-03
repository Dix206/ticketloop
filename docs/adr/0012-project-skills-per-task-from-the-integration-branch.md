# ADR-0012: Project skills per agent task, read from the integration branch

## Status

Accepted · 2026-11-02 · Amends [ADR-0005](0005-variants-as-core-strategies-one-core-version.md)

## Context

ADR-0005 put the prompts in the core, with named slots for project text, and left the skills in
the projects. The prompts then mixed three kinds of text:

- the hand-over to the supervisor: the JSON result it parses, the files it reads, "do not push";
- the rules the loop's guarantees rest on: tests are not weakened, the reviewer does not write,
  both sides of a conflict survive, a skipped path is never reported as verified;
- how to work: how to implement and test, what a reviewer looks for, how to verify a feature.

The third kind belongs to a project, but it sat in the core: the journey review criteria of one
project (page objects, seed helpers), the structure of one project's verify skill (feature map,
`Reachable states`), its screenshot conventions. The skills a project did provide were fixed by
name and path (`.claude/skills/pr/SKILL.md`), and only the Claude Code roles had any. The five
slots were global: text for the fixer also reached the implementer.

The skills were read from the checkout, that is from the branch under work. An implementer could
change the review or verify skill on its branch, and the reviewer or verifier would follow it.

## Considered options

- **Let a project replace whole prompts.** Gives everything away: the supervisor's parsing and the
  gate's guarantees would depend on each project's copy, and core fixes would no longer reach it.
- **More slots in the core prompts.** Keeps the methodology in the core and only adds places to
  append text.
- **A project skill per task, the core prompt as the frame** (chosen).

## Decision

- **The core prompt keeps the hand-over and the rules**; everything about how to work moves into
  the project's skills, including how a ticket is built and judged. A contract strategy keeps only
  the parsing of tickets and the names of their deliverables (REQ-IDs or acceptance criteria) in the
  prompts. Every ticket type needs an `implement` and a `review` skill; the core has no criteria of
  its own, so implementer and reviewer follow the same project's rules.
- **`project.yaml` `skills` names a skill per agent task** (`implement`, `review`, `review-fix`,
  `resolve`, `fix`, `pr-fix`, `branch-review`, `pr-describe`, `live-verify`), for `implement` and
  `review` also per ticket type. A skill is any repository path: a directory with a `SKILL.md`,
  or one Markdown file. The core tells the agent to read it, so it works the same for opencode and
  Claude Code and for any model. The former fixed paths stay the defaults; `live.skill` is
  deprecated.
- **Skills come from the integration branch.** The supervisor resolves each path (symlinks
  included) on the integration branch and rejects a missing one; the runner copies the skill from
  `/mirror` into the workspace's git directory, outside the commit, and the prompt points there.
  Commands a skill names still run in the checkout.
- **No prompt slots.** The prompts carry no project text: what an agent needs to know about the
  project (commands, conventions, domain documents) it reads in `AGENTS.md` and the app guides,
  as a developer would, and the skill for its task covers the rest. `.ticketloop/prompts/` is no
  longer read.
- ADR-0005's "replacing a whole prompt is allowed and logged" is withdrawn; it was never built.

## Consequences

- A project chooses how its agents work, task by task, without a core change.
- A branch cannot change the instructions it is built, judged or verified by. The other side: a
  skill change on a branch, for example a new feature recipe for the verify skill, takes effect
  only after it is merged. The verifier proposes what it missed in `skill-proposals.md`.
- What moved into a project is no longer covered by the core's tests, and a core improvement to
  it no longer reaches every project. A project whose implement and review skills disagree sends
  tickets back and forth until `limits.comment_rounds` is spent.
- The core must be deployed before a project uses `skills` (an unknown key is an error). A project
  without implement and review skills does not load on the new core and pauses until its
  configuration names them.
