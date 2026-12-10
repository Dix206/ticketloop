# Tick

What the tick does for a project, from top to bottom. The diagram is the specification: the questions, their order and where `yes` and `no` lead are determined by this picture. What a question checks exactly is in the table below and in the code (`ticketloop/rules.py`); a test keeps the two together.

Rules of the machine (`ticketloop/engine.py`):

- A question that concerns several items (open PRs, epics, issues) applies to **every** matching item in turn, smallest number first. The item's path ends at its action or its job. Only then does the tick go on with `no`.
- Priority work comes first: a PR of a ticket whose labels include one of `priority_labels`, and such a ticket itself, are asked before every other PR, epic and issue; among themselves the same order holds. A running job is not interrupted: with every slot busy, the priority item takes the next free slot.
- An action without a slot (orange in the picture) always runs. A job starts only if a slot is free; otherwise it counts as "nothing to do". With one slot (the default) the tick ends with the first job.
- A sub-workflow (double frame) is a diagram of its own. If it ends with "nothing to do", the tick goes on with the next question.

```mermaid
flowchart LR
    workflowChanges{"Were there changes to the workflow?"}
    updateWorkflowChart("Create workflow chart update PR in the projects")
    workflowChanges -. yes .-> updateWorkflowChart
    workflowChanges -. no .-> cleanup
    updateWorkflowChart --> cleanup

    cleanup[["Cleanup"]]
    cleanup --> sentryTriage

    sentryTriage{"Open issue from Sentry waiting for triage?"}
    triageSentry("Triage Sentry issue: Job sentry-triage")
    sentryTriage -. yes .-> triageSentry
    sentryTriage -. no .-> priorityPR

    priorityPR{"Open PR of a ticket with a priority label?"}
    workPriorityPR[["Handle PR"]]
    priorityPR -. yes .-> workPriorityPR
    priorityPR -. no .-> prioritySubissue
    workPriorityPR -. nothing to do .-> prioritySubissue

    prioritySubissue{"Open priority sub-issue of an epic that is ready for agent?"}
    implementPrioritySubissue("Implement priority sub-issue: Job implement-subissue")
    prioritySubissue -. yes .-> implementPrioritySubissue
    prioritySubissue -. no .-> priorityMainIssue

    priorityMainIssue{"Open priority issue without parent and without sub-issues that is ready for agent?"}
    implementPriorityMainIssue("Implement priority main issue: Job implement-issue")
    priorityMainIssue -. yes .-> implementPriorityMainIssue
    priorityMainIssue -. no .-> openPR

    openPR{"Open PR without needs-human and without an active runner?"}
    workPR[["Handle PR"]]
    openPR -. yes .-> workPR
    openPR -. no .-> epicToFinish
    workPR -. nothing to do .-> epicToFinish

    epicToFinish{"Epic whose sub-issues are all done and which has no PR yet?"}
    finishEpic("Create epic PR and refactor: Job epic-finish")
    epicToFinish -. yes .-> finishEpic
    epicToFinish -. no .-> openSubissues

    openSubissues{"Open sub-issue of an epic that is ready for agent?"}
    implementSubissue("Implement sub-issue: Job implement-subissue")
    openSubissues -. yes .-> implementSubissue
    openSubissues -. no .-> openMainIssue

    openMainIssue{"Open issue without parent and without sub-issues that is ready for agent?"}
    implementMainIssue("Implement main issue: Job implement-issue")
    openMainIssue -. yes .-> implementMainIssue
    openMainIssue -. no .-> nothing
    nothing(("Nothing to do"))
```

The jobs take care of everything else themselves:

- `epic-finish`: creates the epic PR and reworks the code. If it has tried twice without a PR, it sets `needs-human`.
- `implement-subissue`: creates the epic branch from the integration branch if it is missing, implements from the epic branch and opens the PR into the epic. There is no branch review here; the epic PR does that later.
- `implement-issue`: implements from the integration branch (or the ticket's `- base:`, a hotfix base), then does branch review and refactoring, and only then opens the PR into that base.

## Conditions of the questions

"Ready for the agent" means in the issue questions: label `agent:ready`, contract valid (Cleanup has checked it), no open blocker (no open "blocked by" dependency), no open PR for the issue, no `needs-human`, no job on it, the model not paused (rate limit) and the latest retry time (`retry_after`) reached.

| Node | Conditions |
|---|---|
| `workflowChanges` | The workflow picture that the core draws with the project's configuration differs from the one on the integration branch, or an outdated proposal (branch and PR) is still open. |
| `sentryTriage` | The project has a `sentry` section and a Sentry token. The issue is open, carries `sentry:triage` (the Sentry intake opened it, `ticketloop/sentry_sync.py`), is not `agent:running` or `needs-human`, no job is running on it, and its `retry_after` is reached. Several matches: smallest number first. |
| `priorityPR` | The PR is open, belongs to a ticket whose labels include one of `priority_labels`, has no label `needs-human`, and no job is running for it. Several matches: in turn, smallest PR number first. |
| `prioritySubissue` | Ready for the agent, has a parent issue (an epic) with a valid branch name and not `needs-human`, and the ticket carries one of `priority_labels`. Several matches: smallest number first. |
| `priorityMainIssue` | Ready for the agent, has neither parent nor sub-issues, and carries one of `priority_labels`. Several matches: smallest number first. |
| `openPR` | The PR is open, belongs to an issue (task branch, standalone branch or epic branch), and is not priority work. It has no label `needs-human`, and no job is running for it. Several matches: in turn, smallest PR number first. |
| `epicToFinish` | The issue has sub-issues and **all** are closed. There is no PR from the epic branch to the integration branch yet and no merged one. It has a valid branch name, is not `needs-human`, has no open "blocked by" dependency, and no job is running on it. Several matches: smallest number first. |
| `openSubissues` | Ready for the agent, has a parent issue (an epic), and this epic has a valid branch name and is not `needs-human`; not priority work. Whether the epic branch already exists does not matter: the job creates it. Several matches: smallest number first. |
| `openMainIssue` | Ready for the agent, has neither parent nor sub-issues; not priority work. Several matches: smallest number first. |

## Effect of actions and jobs

| Node | Effect |
|---|---|
| `updateWorkflowChart` | Proposes the drawn workflow picture on the branch `ticketloop/flows` (`FLOWS.md`, `FLOWS.html`, `mermaid.min.js`) and keeps exactly one PR open for it, which a human merges. If the picture on the integration branch is already current, PR and branch are removed again. |
| `triageSentry` | Starts `sentry-triage`: the triager reads the Sentry issue's latest event, scrubbed of personal data, and the code. A defect becomes a fix ticket (`## Observed`, `## Expected`, the Sentry data, `type: fix`) with `sentry.labels` and `agent:ready`; noise is archived in Sentry until it escalates, and the ticket is closed as not planned with `sentry:noise`. Without a verdict the ticket gets `needs-human`. |
| `implementPrioritySubissue` | Starts `implement-subissue`, as for a non-priority sub-issue; the job takes the next free slot before all other work. |
| `implementPriorityMainIssue` | Starts `implement-issue`, as for a non-priority main issue; the job takes the next free slot before all other work. |
| `finishEpic` | Starts `epic-finish`: the epic PR is opened only after refactoring and the hard gate. On the epic, `finish_attempts` goes up; after two attempts without a PR it gets `needs-human`. |
| `implementSubissue` | Starts `implement-subissue`: removes `agent:ready`, sets `agent:running` and comments on the run. The branch comes from the epic branch (created if needed), the result is a PR into the epic. If the run fails, the issue gets `needs-human` and a postmortem comment; if it hits the model limit, it goes back into the queue (`agent:ready`, `retry_after`). |
| `implementMainIssue` | Starts `implement-issue`: like the sub-issue, but the branch comes from the integration branch, or from the base the ticket names (`- base: main`, only a `branches.hotfix_bases` branch). The branch is refactored and checked before the PR, and the PR goes into that base. After a hotfix PR is merged, Cleanup opens its back-merge into the integration branch. |
