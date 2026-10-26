# ADR-0011: Workflows as drawings the tick runs

## Status

Accepted · 2026-10-26. Replaces the lifecycle model of ADR-0002 for the decisions across jobs;
the flows inside a job (ADR-0002) stay.

## Context

The lifecycles declared what happens next as states with guards and transitions. They were
correct, but nobody could read what a tick does from the pictures generated from them: the
questions were grouped by the kind of item, "waiting" stood in for "nothing to do", the type of an
issue (epic, sub-issue, standalone task) was hidden in the result of a job, and the order of the
loop's priorities was a property of the code, not of the picture. The owner of the loop could not
say "the loop should work like this" and have the code follow.

## Considered options

- **The drawings are the program** (chosen): Mermaid flowcharts the tick runs, with a table of the
  conditions of their questions; the code binds a function to every node.
- Python data in the shape of the drawing (like `tickflow.py`), rendered to Mermaid: typed, but
  every change to the picture is a change to Python.
- Hand-written pictures next to unchanged lifecycles, kept in line by a test: two truths.

## Decision

- The workflows (`ticketloop/workflows/tick.md`, `cleanup.md`, `pull-request.md`) are the
  specification. A small dialect (questions with `ja` and `nein`, actions and jobs, steps that are
  workflows, ends) is checked on load; the text of a node is documentation, the edges are
  behaviour. `rules.py` binds a function to every node id, `engine.py` walks the graph (design §4.1).
- Fixed rules of the engine, written once: a question about several items runs its `ja` path once
  for each, smallest number first; an action or a step ends the path of its item; actions without a
  slot are always taken; a job takes a slot, with none free it counts as "nothing to do".
- Tests derive from the drawings: every path of the PR workflow is built as a PR, run through the
  engine and compared with the drawn action.
- Behaviour that changed with the redraw: the review belongs to the head for every PR; fix attempts
  are counted per red check (`check_fix_attempts`, 2); open review threads are worked off by one
  job (`fix-comments`, `comment_rounds`, 4); a failed live review is a red check; the epic's own PR
  runs through the PR workflow like a standalone PR (the epic-specific jobs `epic-sync`, `epic-fix`,
  `epic-describe`, `live-verify` are gone: the protected epic branch is updated by the supervisor
  with git plumbing, `merge-tree`); a PR the loop is done with gets `ready-for-merge`; the label
  `agent:blocked` is gone, `needs-human` is the one label for "a human has to step in"; a standalone
  task is refactored (branch-review and the hard gate) before its PR is opened; a sub-issue and a
  standalone issue are two jobs (`implement-subissue`, `implement-issue`).

## Consequences

- To change what the loop does, change the drawing and the function behind a question; the pictures
  cannot differ from the loop.
- A drawing can lie only in the words of a node: tests check that a node that names a job starts
  that job, and that every question has its conditions.
- Project configuration changed: `limits.review_rounds` and `limits.pr_fix_rounds` are replaced by
  `limits.comment_rounds` and `limits.check_fix_attempts`; a `project.yaml` that still sets the old
  keys fails validation and must be updated.
- The protected epic branch is merged with `git merge-tree --write-tree` (git 2.38 or newer on the
  agent server).
