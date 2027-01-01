# Jobs

For every job the tick starts (see Tick and Handle PR), this file shows what happens in it: on the supervisor side (reading and writing GitHub) and in the container (agent, checks). Diamond = question, rectangle = step, double frame = sub-workflow. The box "In container" groups the steps that run in the isolated container; everything outside it runs on the supervisor.

The diagrams show the **functional** flow. Technical errors and bookkeeping (counters, markers, clone and installation, status during the run) are not drawn. They are in tables under "Frame".

| Job | Started by | Changes code? |
|---|---|---|
| `implement-issue` | Tick: main issue | yes (branch, PR) |
| `implement-subissue` | Tick: sub-issue | yes (branch, PR) |
| `epic-finish` | Tick: finish epic | yes (refactoring) |
| `resolve` | Handle PR: Merge conflict | yes |
| `pipeline-error-fix` | Handle PR: Pipeline error | yes |
| `fix-comments` | Handle PR: Open review threads | yes |
| `review` | Handle PR: Agent review | no (read only) |
| `pr-describe` | Handle PR: PR description missing | no (only writes the PR text) |
| `live-review` | Handle PR: Live review | no (read only) |
| `sentry-triage` | Tick: Sentry triage | no (read only; edits the ticket and Sentry) |

Also: the **Frame** that every job shares, the **Hard gate** that all jobs that change code use, and at the end the **actions** without a slot.

## Frame

Everything here happens in every job, so it is not repeated in the individual flows.

```mermaid
flowchart TB
    start(("Job starts"))
    container("Start container")
    run("Flow of the job")
    result("Write result to GitHub: push, labels, status, comment")
    start --> container
    container --> run
    run --> result
```

### Technical errors: not drawn

Technical errors can occur at any step of any job and are therefore drawn nowhere. The implementation handles them like this:

| Error | What happens |
|---|---|
| Container or infrastructure failed (container gone, services not ready) | New container, up to `infra_retries` times. The counter from the frame is given back, so that a pure infrastructure error does not use up a round. After that: error as below. |
| Model limit reached | The model is paused for **all** projects (`rate_limit_pause_sec`), the item goes back into the queue (`retry_after` in the marker, for issues `agent:ready` again), comment with the earliest next attempt. No `needs-human`. |
| Time budget used up (`gate_timeout_sec`) | Counts as "hard gate not green". |
| Crash in the job (unexpected exception) | Like any failed job: push the state of the branch, label `needs-human`, postmortem comment with log and output. |

Anything listed as "failed" in the functional branches below (gate red, nothing committed) also counts as failed. The result there is the same postmortem.

### Implementation details: bookkeeping of the jobs, not drawn

Applies to **all** jobs: in the container, the respective state is cloned and the dependencies are installed (`review` without installation, `live-review` with). Counters are incremented **before** the run, so that a job that was ended from outside has used up its round.

| Job | Before the run | After the run |
|---|---|---|
| `implement-issue` | Remove label `agent:ready`, set `agent:running`, comment "Run started" with branch, log and container. Clone at the ticket's base (the integration branch, or the hotfix base it names). | Marker on the PR (`run_id`, `restarts`). Remove `agent:running`. |
| `implement-subissue` | As above. Clone at the epic branch. | As above. |
| `epic-finish` | Marker on the epic: `finish_attempts` + 1. Clone at the epic branch. | Marker on the epic: `pr` = number (a merged epic PR closes the epic). Marker on the PR: `epic` = number of the epic. |
| `resolve` | Marker: `resolver_attempts` + 1. Clone at the PR head. | nothing |
| `pipeline-error-fix` | Marker: per red check `fix_attempts` + 1, the round in `fix_rounds`. Collect logs and reports of the red checks and turn them into findings. Clone at the PR head. | Marker: remember the findings digest and the commit range (`last_fix_range`). |
| `fix-comments` | Marker: comment rounds + 1. Clone at the PR head. | nothing |
| `review` | Status `agent-review: pending` ("Reviewer running"). Checkout of the head. | nothing; the status on the head is the result |
| `pr-describe` | Checkout of the head, without installation. | Marker: `described` = `true`. The header line `Closes #n` or `Epic #n` and the provenance block stay in the new text. |
| `live-review` | Marker: `live[Head]` = `running`, `live_attempts[Head]` + 1. Checkout of the head. | Marker: `live[Head]` = `pass` or `fail`. |
| `sentry-triage` | Read the Sentry issue and its latest event, scrubbed of personal data. Checkout of the integration branch, without installation. | Remove `sentry:noise` and `sentry:synced` (a ticket triaged again). |

## Hard gate

The loop that every job with a code change goes through before the push (in code `GATE` in `jobflows.py`). Technical branches (services not ready, time budget, stack died) are left out, see Frame.

The gate is the same for every ticket type. `security` turns `specs-coverage` off; `journey` adds the epic's journey files as E2E and doubles the time budget. `journey` needs REQ-IDs; `impl` needs REQ-IDs or, without them, acceptance criteria; `fix`/`security`/`refactor` need neither.

```mermaid
flowchart TB
    autofix("Autofix")
    autofix --> verify

    verify("Verify")
    verify --> red

    red{"Is anything red?"}
    red -. no .-> green(("Result: green"))
    red -. yes .-> roundsLeft

    roundsLeft{"Rounds left?"}
    roundsLeft -. yes .-> fix
    roundsLeft -. no .-> redEnd(("Result: red"))

    fix{{"Fixer agent"}}
    fix --> recheck
    recheck("Verify again")
    recheck --> red
```

| Node | Conditions |
|---|---|
| `roundsLeft` | Fewer rounds have run than the setting `gate_rounds` allows. The loop also stops without progress: if the same finding has persisted three times, it is over. |

| Node | Effect |
|---|---|
| `autofix` | prettier and eslint --fix run over the code, changes are committed. |
| `verify` | Static checks, affected tests and coverage run; the apps of one phase run side by side. |
| `fix` | The fixer gets all findings and fixes them, the changes are committed. If it changed nothing, it still costs a round. |
| `recheck` | Autofix, then the red and the changed files are checked again. Red files run once more (flaky). If only flaky is red afterwards, the gate counts as green. |

## implement-issue

For an issue without a parent and without sub-issues. The branch review (refactoring) runs **in the same job before the PR is opened**, because no epic takes it over later. The ticket's base is the integration branch, or the base the ticket names (`- base: main`): the branch, the merge and the gate use it.

```mermaid
flowchart TB
    start(("Job starts"))
    labels("Start run")
    start --> labels

    subgraph container["In container"]
        implementer{{"Implementer agent"}}
        commit("Commit")
        implementer --> commit
        commit --> committed{"Did the agent commit anything?"}
        committed -. yes .-> gate[["Hard gate"]]
        gate --> gateOk{"Gate green?"}
        gateOk -. yes .-> suspected
        suspected{"A fix whose defect was not reproduced, and not released yet?"}
        suspected -. no .-> merge
        merge{"Can the ticket's base be merged?"}
        merge -. yes .-> refactor
        refactor{{"Refactoring agent"}}
        refactor --> gate2[["Hard gate"]]
        gate2 --> gate2Ok{"Gate green?"}
    end
    labels --> implementer

    committed -. no .-> failed
    gateOk -. no .-> failed
    gate2Ok -. no .-> failed
    merge -. no .-> conflict
    conflict("Set needs-human")
    suspected -. yes .-> hold("Push branch, comment diagnosis, set needs-human")

    failed("Set needs-human")
    gate2Ok -. yes .-> openPr("Open PR")
    openPr --> done("Remove agent:running")
```

| Node | Effect |
|---|---|
| `labels` | Removes the label `agent:ready`, sets `agent:running` and comments that the run has started. |
| `implementer` | The agent gets the issue text and implements the task. The skill is the project's `skills.implement.<type>`, else `skills.implement`. |
| `refactor` | Branch review: the agent revises the diff of the branch, the changes are committed. |
| `conflict` | Sets `needs-human` and comments that the ticket's base cannot be merged. |
| `failed` | Sets `needs-human`, removes `agent:running` and comments the reason. |
| `hold` | A `fix` ticket whose diagnosis says `Evidence: suspected`: pushes the branch without a PR, comments the diagnosis with the diff, notes the branch in the marker (`diagnosis`) and sets `needs-human`. |
| `openPr` | Pushes the branch and opens the PR into the ticket's base (the integration branch, or the hotfix base it names): title with issue number, body with `Closes #n` and, for a `fix`, its evidence. A `fix` also gets its diagnosis as a comment; a released suspected fix gets the label `bug:unverified`. |

A `fix` ticket's implementer writes a diagnosis (`diagnosis.md` in the job directory) that names its evidence: `reproduced` (in the running app, and a test red before the fix), `test` (a test red before the fix) or `suspected` (neither). When a human sets `agent:ready` on a held fix, the next run starts from its pushed branch instead of the base and gets the diagnosis and the answers of people with write access below it ([diagnosis.py](../diagnosis.py)).

After the refactoring the hard gate runs once more: the refactoring changes code, and a red pipeline costs more fix rounds than a gate run.

## implement-subissue

For a sub-issue of an epic. The epic branch is created if needed, and the integration branch is merged into the epic before every ticket.

```mermaid
flowchart TB
    start(("Job starts"))
    labels("Start run")
    start --> labels
    labels --> exists

    exists{"Does the epic branch exist on GitHub?"}
    create("Create epic branch from the integration branch")
    exists -. no .-> create
    exists -. yes .-> sync
    create --> sync

    subgraph container["In container"]
        sync("Merge the integration branch into the epic")
        syncOk{"Can the integration branch be merged?"}
        sync --> syncOk
        syncOk -. no .-> skip("Skip sync")
        syncOk -. yes .-> pushEpic("Push epic branch")
        implementer{{"Implementer agent"}}
        commit("Commit")
        skip --> implementer
        pushEpic --> implementer
        implementer --> commit
        commit --> committed{"Did the agent commit anything?"}
        committed -. yes .-> gate[["Hard gate"]]
        gate --> gateOk{"Gate green?"}
    end

    committed -. no .-> failed
    gateOk -. no .-> failed
    failed("Set needs-human")

    gateOk -. yes .-> suspected
    suspected{"A fix whose defect was not reproduced, and not released yet?"}
    suspected -. yes .-> hold("Push branch, comment diagnosis, set needs-human")
    suspected -. no .-> openPr("Open PR")
    openPr --> done("Remove agent:running")
```

| Node | Effect |
|---|---|
| `labels` | Removes the label `agent:ready`, sets `agent:running` and comments that the run has started. |
| `sync` | `git merge` of the integration branch into the epic branch, no agent. |
| `skip` | The merge failed. The conflicts are left for the epic PR, the job continues without the sync. |
| `implementer` | The agent gets the issue text and the epic text and implements the task. The skill is the project's `skills.implement.<type>`, else `skills.implement`. |
| `failed` | Sets `needs-human`, removes `agent:running` and comments the reason. |
| `hold` | As in `implement-issue`: a suspected fix goes to a human without a PR. |
| `openPr` | Pushes the branch and opens the PR into the epic branch. |

Notes:
- There is no branch review here; `epic-finish` does that later over the whole epic.
- Depending on the project (`merge.sub_pr`), the job turns on auto-merge when opening the PR (GitHub merges), or the supervisor merges later itself (action `merge-sub-pr` in the PR flow).

## epic-finish

All sub-issues of an epic are done. The job brings them together, revises the code as a whole and opens the epic PR.

```mermaid
flowchart TB
    start(("Job starts"))

    subgraph container["In container"]
        merge{"Can the ticket's base be merged?"}
        merge -. yes .-> refactor
        refactor{{"Refactoring agent"}}
        refactor --> gate[["Hard gate"]]
        gate --> gateOk{"Gate green?"}
    end
    start --> merge

    merge -. no .-> conflict
    conflict("Set needs-human")
    gateOk -. no .-> gateRed
    gateRed("Set needs-human")

    gateOk -. yes .-> openPr("Open epic PR")
```

| Node | Effect |
|---|---|
| `refactor` | Branch review: the agent revises the diff of the whole epic, the changes are committed. |
| `conflict` | Sets `needs-human` and comments that the integration branch cannot be merged. |
| `gateRed` | Sets `needs-human` and comments that the gate is red after the refactoring. |
| `openPr` | Pushes the epic branch and opens the epic PR into the integration branch: list of sub-issues, journeys or live verification, note that it is not merged automatically. |

The limit applies in the job: if `epic-finish` has already ended twice without a PR (marker `finish_attempts`), it sets `needs-human` instead of starting again. If the epic PR already exists, it is reused instead of created anew.

## resolve

The PR has a merge conflict with its base.

```mermaid
flowchart TB
    start(("Job starts"))

    subgraph container["In container"]
        merge{"Can the base be merged without conflict?"}
        merge -. yes .-> gate
        merge -. no .-> resolver
        resolver{{"Resolver agent"}}
        resolver --> check{"Merge clean?"}
        check -. yes .-> gate
        gate[["Hard gate"]]
    end
    start --> merge

    check -. no .-> failed
    gate --> gateOk{"Gate green?"}
    gateOk -. no .-> failed
    gateOk -. yes .-> push("Push branch")
    failed("Attempt failed")
```

| Node | Conditions |
|---|---|
| `check` | The merge is complete, there are no conflict markers left, and no commits of the base were lost. |

| Node | Effect |
|---|---|
| `resolver` | The agent resolves the merge conflicts. |
| `failed` | Comments on the PR that the attempt failed, with the reason. |

On failure nothing else happens: the counter has gone up, and the next tick still sees the conflict and asks "Resolver attempts left?". After a successful `resolve` the head is new, so a new review runs too.

## pipeline-error-fix

One job for **every** red check, no matter which pipeline job failed. The fix counter runs per check (`limits.check_fix_attempts`, default 2).

```mermaid
flowchart TB
    start(("Job starts"))
    start --> stuck
    stuck{"Same findings as in the two rounds before?"}
    stuck -. yes .-> noProgress
    noProgress("Set needs-human")
    stuck -. no .-> pre

    subgraph container["In container"]
        pre{"Are the same errors also red on the integration branch?"}
        pre -. yes .-> preexisting(("Result: preexisting"))
        pre -. no .-> fixer
        fixer{{"Implementer agent"}}
        fixer --> commit("Commit")
        commit --> committed{"Did the agent commit anything?"}
        committed -. no .-> empty(("Result: empty"))
    end

    preexisting --> humanPre
    humanPre("Set needs-human")
    empty --> noChange
    noChange("Comment: nothing changed")
    committed -. yes .-> push("Push branch")
```

| Node | Effect |
|---|---|
| `noProgress` | Sets `needs-human` and comments that there is no progress. |
| `fixer` | The agent gets the red checks (logs, for a live review the verifier's report). Then it checks locally whatever can be checked locally. |
| `humanPre` | Sets `needs-human` and comments that the errors are also red on the integration branch and do not belong in this PR. |
| `noChange` | Comments on the PR that this round changed nothing. |
| `push` | Pushes the branch. The CI on the PR decides afterwards. |

Notes:
- The limit on fix attempts per fixable red check (`limits.check_fix_attempts`) is in the question `pipelineFixesSpent` in the workflow Handle PR. The counter runs per check (`fix_attempts` in the marker).
- A failed live review is a red check without CI logs. It never goes to the pipeline fixer: the PR gets `needs-human` instead.

## fix-comments

Works through **all** open review threads of the PR, whether they come from the agent review or from humans.

```mermaid
flowchart TB
    start(("Job starts"))
    start --> threads
    threads("Read open threads")

    subgraph container["In container"]
        implementer{{"Implementer agent"}}
        commit("Commit")
        implementer --> commit
        commit --> gate[["Hard gate"]]
        gate --> gateOk{"Gate green?"}
    end
    threads --> implementer

    gateOk -. no .-> human
    human("Set needs-human")
    gateOk -. yes .-> push("Push branch")
    push --> reply("Reply to threads")
    reply --> next("Next tick")
```

| Node | Effect |
|---|---|
| `threads` | Reads the open (unresolved) review threads of the PR: file, line, text. |
| `implementer` | The agent gets all open threads and decides per thread: fixed, or not fixed with a reason. It returns its answers as JSON. |
| `human` | Sets `needs-human` (on the issue too) and comments that the gate is red. |
| `reply` | The supervisor replies on every thread. It also resolves every thread it answered, including one the fixer left alone on purpose; an unanswered thread stays open. |
| `next` | The push produces a new head, so the review runs again in the next tick. When the fixer declined every finding of a red review, there is no new head: the supervisor sets `agent-review` back to `pending`, and the review runs again on the same head, knowing the reasons. |

## review

The agent reads the PR without changing anything. The result is comments on the PR, not a fix round of its own. The skill is `skills.review.<type>`, or `skills.review_adopted` for an adopted bot PR; the flow itself is the same for every type.

```mermaid
flowchart TB
    start(("Job starts"))

    subgraph container["In container"]
        reviewer{{"Reviewer agent"}}
        reviewer --> verdict{"Usable verdict?"}
        verdict -. no .-> again{"Second attempt?"}
        again -. yes .-> reviewer
    end
    start --> reviewer

    again -. no .-> noVerdict
    noVerdict("Set needs-human")

    verdict -. yes .-> pass{"Verdict pass?"}
    pass -. yes .-> green
    green("Review green")
    pass -. no .-> red
    red("Review red")
```

| Node | Conditions |
|---|---|
| `again` | Only one attempt has run so far, two are allowed. |

| Node | Effect |
|---|---|
| `reviewer` | The agent only reads the PR and returns a JSON verdict with findings. It also gets the PR's resolved threads with what became of each (fixed, declined with a reason, closed by a human), so it does not report a settled point again. The skill is the project's `skills.review.<type>`, else `skills.review`. |
| `noVerdict` | Sets the status `agent-review: error` and `needs-human` and comments that no verdict came twice. |
| `green` | Sets the status `agent-review: success` and posts the review `green` with a summary. |
| `red` | Sets the status `agent-review: failure`, creates the findings as review threads on file and line and posts the summary. |

Notes:
- The status `agent-review` on the head is the machine-readable sign: the question "Does the PR still need an agent review?" is `yes` as long as it is missing on the head. This applies to all PRs, every new head is reviewed anew.
- A review without a result is caught by the job itself (two attempts, then `needs-human`). There is no question of its own for it in the PR flow.
- In the same container, after a review with open comments, `fix-comments` runs right away if the tick would start it next and rounds are still left (chaining, an implementation detail).

## pr-describe

The project's PR skill (`skills.pr-describe`) writes the PR text for the human who decides whether to merge. It runs only for main PRs, after pipeline and review are green.

```mermaid
flowchart TB
    start(("Job starts"))

    subgraph container["In container"]
        describer{{"Describer agent"}}
    end
    start --> describer

    describer --> written{"PR text written?"}
    written -. no .-> failed("Error: no PR text")
    written -. yes .-> body("Set PR text")
    body --> recommendation("Note recommendation")
```

| Node | Effect |
|---|---|
| `describer` | Claude Code writes the PR text with the project's PR skill from the diff, commits, deliverables and the checks. |
| `failed` | The job fails and comments the output. |
| `body` | Sets the new PR text. The header line `Closes #n` or `Epic #n` and the provenance block are kept. |
| `recommendation` | Notes the skill's recommendation (for example merge) in the result of the job. |

The text has no influence on the tick's decision, it only provides reading material. In the same container, if the PR has no live review yet, `live-review` runs right afterwards (chaining, an implementation detail).

## live-review

The independent verifier runs the app in the browser and judges whether the PR delivers what the ticket promises.

```mermaid
flowchart TB
    start(("Job starts"))

    subgraph container["In container"]
        verifier{{"Verifier agent"}}
    end
    start --> verifier

    verifier --> verdict{"Usable verdict?"}
    verdict -. yes .-> evidence
    verdict -. no .-> noVerdict
    noVerdict("Comment: no verdict")
    evidence("Upload screenshots")
    evidence --> comment("Comment on the PR")
    comment --> body("Extend PR body")
    body --> passed
    noVerdict --> passed

    passed{"PASS or PASS+NOTES?"}
    passed -. yes .-> ok("Status live-verification: success")
    passed -. no .-> fail("Status failure")
```

| Node | Effect |
|---|---|
| `verifier` | Claude Code runs the app with Playwright and the project's verify skill (`skills.live-verify`). |
| `noVerdict` | Comments that the verifier gave no verdict, with its output. |
| `evidence` | Uploads the screenshots to the evidence repo. |
| `comment` | Comment with the verdict, table of the steps, coverage and screenshots. |
| `body` | Adds a section with the live verification to the PR body. |
| `fail` | Sets the status `live-verification: failure` with a reason. This is a red check. |

Notes:
- A live review without a result or without PASS only sets the red check (`live-verification: failure`). `pipeline-error-fix` takes over the rest up to `needs-human`.
- `pr-describe` and `live-review` are two jobs. The description comes before the live review, so that the human sees both when deciding on the merge. Because of the chaining (`CHAINS`), they run one after the other in the same container.

## sentry-triage

The triager sorts a Sentry issue that the intake turned into a ticket (`sentry:triage`) into a defect or noise. The project's triage skill (`skills.sentry-triage`) says how.

```mermaid
flowchart TB
    start(("Job starts"))

    subgraph container["In container"]
        triager{{"Triager agent"}}
    end
    start --> triager

    triager --> verdictGiven{"Defect or noise?"}
    verdictGiven -. no .-> failed("Error: no verdict")
    verdictGiven -. yes .-> isDefect{"Defect?"}
    isDefect -. yes .-> fixTicket("Make it a fix ticket")
    isDefect -. no .-> archive("Archive in Sentry, close the ticket")
```

| Node | Effect |
|---|---|
| `triager` | Claude Code, read only, reads the scrubbed event, the Sentry data and the code of the integration branch. When in doubt, it is a defect. |
| `failed` | The job fails: `needs-human` with the output. |
| `fixTicket` | Rewrites the ticket as a fix ticket (`## Observed`, `## Expected`, optional `## Steps to reproduce`, the Sentry data, `type: fix`), redacted once more. Comments the reason, removes `sentry:triage`, sets `sentry.labels` and `agent:ready`. |
| `archive` | Archives the Sentry issue until it escalates, comments the reason, sets `sentry:noise` and `sentry:synced`, closes the ticket as not planned. The weekly digest lists it. |

## Actions

No container, only GitHub calls by the supervisor. All of them always run, whether or not a slot is free.

| Action | Started by | What exactly happens |
|---|---|---|
| Workflow chart update PR | Main diagram | Propose the picture of the workflow (`FLOWS.md`, `FLOWS.html`, `mermaid.min.js`) on its own branch. The flows PR gets the status `live-verification: success` ("not applicable"). |
| Clean up crashed agent | Cleanup | If the issue has no open PR: delete branch. Remove `agent:running`, set `agent:ready`, comment. |
| Reject violated contract | Cleanup | Remove `agent:ready`, set `needs-human`, comment with the reason and the format. Afterwards a human has to correct it, remove `needs-human` and set `agent:ready`. |
| Epic without a valid branch name | Cleanup | `needs-human` on the epic, comment why. |
| Close issue | Cleanup | Remove labels `agent:running` and `agent:ready`, close the issue with a comment. For an epic PR additionally marker `merged = true`. |
| Update branch (`update-branch`) | Handle PR | GitHub API "update branch" with the head state. If it fails on a conflict, the PR becomes `dirty` in the next tick and goes to `resolve`. |
| Discard branch (`discard`) | Handle PR | Close the PR with a comment, delete the branch. On the issue: `restarts` + 1, remove `agent:running` and `needs-human`, set `agent:ready`. |
| Set `needs-human` | Handle PR | Label on the PR and on the issue (for an epic PR on the epic issue), comment with the reason. |
| Merge sub-PR (`merge-sub-pr`) | Handle PR | Squash merge into the epic, **only if the head is still the checked one** (`sha` as guard). A new head or a conflict: the next tick decides anew. |
| Mark as `ready-for-merge` | Handle PR | Label on the PR so that a human merges. The head is remembered in the marker (`ready_sha`), a comment names it. |
| Remove `ready-for-merge` | Cleanup | If the head has changed since marking, the label no longer applies: it is removed. |
