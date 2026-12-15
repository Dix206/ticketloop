# Ticket types

What an issue is for the loop is decided by its **GitHub issue type**, not by its text and not by a
label ([ADR-0015](adr/0015-the-issue-type-says-what-a-ticket-is.md)). The type is visible in
every issue list and on project boards, and anyone can filter or group by it. Changing the type on
the board changes how the loop runs the ticket.

```mermaid
flowchart TB
    subgraph E["Epic: a large feature"]
        direction LR
        T1["Task"] --> T2["Task"] --> TJ["Task + label journey<br/>writes the epic's journeys"]
    end
    F["Feature: a small feature<br/>in one ticket"]
    B["Bug: a defect<br/>(by hand or from Sentry)"]
    R["Refactor: structure changes,<br/>behaviour stays"]
    M["Maintenance: upgrade,<br/>upkeep, security finding"]
    E -->|"epic/&lt;slug&gt;"| I["integration branch"]
    F -->|"feature/&lt;nr&gt;-… (prepared)"| I
    B -->|"fix/&lt;nr&gt;-…"| I
    R -->|"feature/&lt;nr&gt;-…"| I
    M -->|"fix/&lt;nr&gt;-…, urgent: hotfix base"| I
```

| Issue type    | What it is for                                                                 | Loop type  | Parent        | Branch → pull request into                             | Project skills (`skills.implement` / `skills.review`) |
| ------------- | ------------------------------------------------------------------------------ | ---------- | ------------- | ------------------------------------------------------ | ------------------------------------------------------ |
| `Epic`        | A large feature: the container of its tasks; never pulled itself              | none       | none          | `epic/<slug>` → integration branch, once all tasks are closed | none (`branch-review` and live verification at the end) |
| `Task`        | A slice of an epic                                                             | `impl`     | an `Epic`     | `task/<nr>-<slug>` → the epic's branch                 | `impl`                                                 |
| `Task` + label `journey` | The epic's last task: writes its journeys                           | `journey`  | an `Epic`     | `task/<nr>-<slug>` → the epic's branch                 | `journey`                                              |
| `Feature`     | A small feature in one ticket; its spec change may be prepared on its branch   | `impl`     | none          | `feature/<nr>-<slug>`, or the prepared `- branch:` → integration branch | `impl`                                |
| `Bug`         | A defect, reported by a person or coming in from Sentry                        | `fix`      | none or Epic  | `fix/<nr>-<slug>` → integration branch                 | `fix`                                                  |
| `Refactor`    | A restructuring that keeps the behaviour                                       | `refactor` | none or Epic  | `feature/<nr>-<slug>` → integration branch             | `refactor`                                             |
| `Maintenance` | An upgrade, upkeep, or a security finding                                      | `security` | none or Epic  | `fix/<nr>-<slug>` → integration branch, or a hotfix base with `- base:` | `security`                            |

- The **loop type** is the core's internal name. It picks the project's skill pair, the gate's
  inputs and what the reviewer judges against. A project accepts the loop types it lists in
  `ticket_types`. `security` is the core's name for any upkeep, not a statement about the content.
- A ticket that breaks these rules gets `needs-human` and a comment with the reason. That covers a
  missing or unknown type, a `Task` outside an `Epic`, a `Feature` inside one, a parent that is no
  `Epic`, and a body that still names `- type:` or `- epic:`.
- **Labels** carry only state (`agent:*`, `needs-human`, `sentry:*`) and steering. Steering means
  the label `journey`, and the project's own labels for priority (`priority_labels`), models
  (`models.by_label`) and the live review (`live.skip_labels`).
- What each type's body holds: [Ticket format](project-config.md#ticket-format).

## Creating the types

Issue types belong to the GitHub **organization**, not to the repository. Only an organization
owner can create them, and the loop's token cannot. In the organization, go to **Settings →
Planning → Issue types → Create new type**
(`https://github.com/organizations/<org>/settings/issue-types`). Use exactly the names above;
description and colour are free. GitHub ships `Task`, `Bug` and `Feature`. `bootstrap` fails and
names the missing types, and a deploy then pauses the loop. Steps: [setup](setup.md), section 3.

## Moving a repository over

A repository whose tickets name `- type:` and `- epic:` moves over once:

```bash
uv run python -m ticketloop migrate-issue-types --repo <owner/name>          # shows what would change
uv run python -m ticketloop migrate-issue-types --repo <owner/name> --apply  # changes it
```

It sets the issue type of every open ticket. It removes the `- type:` line, turns `- epic:` into
`- branch:`, and adds the label `journey` to journey tickets. An issue whose type a human already
set differently is left alone and reported.
