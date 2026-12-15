# Cleanup

Runs at the start of every tick, **without a slot**, and never ends the tick. Each point applies to every matching item, not just the first. The conditions for "ready for the agent" in the tick's questions assume that this flow has already run.

```mermaid
flowchart LR
    crashed{"Issue with label agent:running but no running job?"}
    recover("Discard branch, issue ready again")
    crashed -. yes .-> recover
    crashed -. no .-> contractInvalid
    recover --> contractInvalid

    contractInvalid{"Ready issue with a violated contract?"}
    reject("Reject issue: label and comment with reason")
    contractInvalid -. yes .-> reject
    contractInvalid -. no .-> epicNameInvalid
    reject --> epicNameInvalid

    epicNameInvalid{"Epic without a valid branch name?"}
    epicHuman("Set needs-human + comment why")
    epicNameInvalid -. yes .-> epicHuman
    epicNameInvalid -. no .-> mergedIssue
    epicHuman --> mergedIssue

    mergedIssue{"Open issue whose task PR or epic PR was merged?"}
    closeIssue("Close issue")
    mergedIssue -. yes .-> closeIssue
    mergedIssue -. no .-> hotfixMerged
    closeIssue --> hotfixMerged

    hotfixMerged{"Urgent fix merged into a hotfix base with no back-merge PR yet?"}
    backMerge("Open back-merge PR into the integration branch, close the issue")
    hotfixMerged -. yes .-> backMerge
    hotfixMerged -. no .-> readyStale
    backMerge --> readyStale

    readyStale{"PR with ready-for-merge whose head has changed since?"}
    unmarkReady("Remove ready-for-merge")
    readyStale -. yes .-> unmarkReady
    readyStale -. no .-> adoptedStale
    unmarkReady --> adoptedStale

    adoptedStale{"Adopted PR older than the allowed days?"}
    closeAdoptedStale("Close adopted PR; the bot recreates it")
    adoptedStale -. yes .-> closeAdoptedStale
    closeAdoptedStale --> flowsForeign
    adoptedStale -. no .-> flowsForeign

    flowsForeign{"Flows PR that changes more than the picture files?"}
    flowsHuman("Set needs-human + comment why")
    flowsForeign -. yes .-> flowsHuman
    flowsForeign -. no .-> flowsUnmarked
    flowsHuman --> flowsUnmarked

    flowsUnmarked{"Flows PR that changes only picture files and has no live-verification status yet?"}
    markFlowsPr("Status live-verification: success (not applicable)")
    flowsUnmarked -. yes .-> markFlowsPr
    flowsUnmarked -. no .-> ende
    markFlowsPr --> ende
    ende(("Continue with the tick"))
```

## Conditions of the questions

| Node | Conditions |
|---|---|
| `crashed` | The issue has the label `agent:running`, but no job is running on it (the run crashed: crash, OOM, restart). The action discards the ticket's branch if there is no open PR for it, removes `agent:running`, sets `agent:ready` and comments. |
| `contractInvalid` | The issue has `agent:ready`, but it violates the project's contract: no issue type the loop knows, a type that does not fit its parent (a Task outside an Epic, a Feature inside one), or a text without what its type needs (depending on the strategy `reqs` or acceptance criteria). The action removes `agent:ready`, sets `needs-human` and comments the reason and format. A human corrects it, removes `needs-human` and sets `agent:ready`. |
| `epicNameInvalid` | An epic (issue of the type `Epic`) that has no valid branch name `- branch: epic/<slug>` and is not yet `needs-human`. |
| `mergedIssue` | An open issue whose task PR was recently merged into the integration branch and for which no PR is open any more, or an epic whose epic PR was merged. A ticket that names a hotfix base (`- base: main`) is closed only once the merged PR is contained in that base; a PR that only reached the integration branch leaves it open. The action removes `agent:running` and `agent:ready` and closes the issue with a comment. |
| `hotfixMerged` | A task PR recently merged into a `branches.hotfix_bases` branch (e.g. `main`) whose branch names an issue, with no PR open for that issue any more, and no PR (open, merged or closed) on the back-merge branch carrying it. A failed attempt is retried on the next tick. |
| `readyStale` | An open PR has the label `ready-for-merge`, but its head is a different one from the head at which it was set (marker `ready_sha`). The label then no longer applies. |
| `adoptedStale` | An adopted PR (`adopt.authors`) older than `adopt.max_age_days`, with no job running on it, not `needs-human` and not `ready-for-merge`. The bot recreates it on the current base. `adopt.max_age_days: 0` turns this off. |
| `flowsForeign` | The PR from branch `ticketloop/flows` to the integration branch changes more than `FLOWS.md`, `FLOWS.html` and `mermaid.min.js`, and is not yet `needs-human`. The supervisor proposes only these files; other changes come from someone else. |
| `flowsUnmarked` | The flows PR changes only the picture files, is not `needs-human` and has no status `live-verification: success` on its head yet. Setting it keeps a required live verification from blocking a PR that only changes the picture. |

## Effect of actions and jobs

| Node | Effect |
|---|---|
| `recover` | Deletes the ticket's branch (if no PR is open), removes `agent:running`, sets `agent:ready` and comments. |
| `reject` | Removes `agent:ready`, sets `needs-human` and comments the reason and format of the contract. A human corrects the issue, removes `needs-human` and sets `agent:ready`. |
| `epicHuman` | Sets `needs-human` on the epic and comments that the branch name `- branch: epic/<slug>` is missing or invalid. |
| `closeIssue` | Removes `agent:running` and `agent:ready`, comments and closes the issue. For an epic it remembers `merged` in the marker. |
| `backMerge` | Creates the supervisor's branch `backmerge/<base>-<pr>` at the tip of the hotfix base, opens the PR into the integration branch (a standalone PR from then on: CI, review, description, live verification, `ready-for-merge`), comments the PR on the issue and closes the issue. Then removes `agent:running` and `agent:ready`. If opening it fails, nothing is recorded and the next tick tries again. |
| `unmarkReady` | Removes `ready-for-merge` and forgets the remembered head (`ready_sha`). |
| `closeAdoptedStale` | Closes the adopted PR with a comment and keeps its branch: the bot owns it and recreates the update. |
| `flowsHuman` | Sets `needs-human` on the flows PR and comments that it changes more than the picture files. |
| `markFlowsPr` | Sets the status `live-verification: success` on the head of the flows PR with the note "not applicable". |
