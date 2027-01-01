# Handle PR

Applies to every open PR the tick asks about (see Tick). There are three kinds: a **sub-PR** (a task of an epic, goes into the epic branch) and two **main PRs** that go into the integration branch, the **standalone PR** (a task without an epic) and the **epic PR** (all sub-issues of an epic together). A **hotfix PR** is a standalone PR whose ticket names another base (`- base: main`, a `branches.hotfix_bases` branch): everything is the same, only its base is not the integration branch. A **back-merge PR** is the supervisor's branch `backmerge/<base>-<pr>` carrying a merged hotfix base into the integration branch; it runs like a standalone PR. An **adopted PR** is a bot's PR (e.g. Renovate) from `adopt.authors`, with no ticket behind it; it runs like a standalone PR except where the table below says otherwise. Everything is the same up to the review; after it, the sub-PR parts ways with the main PRs.

A job ends the PR's path, and so does every action. "Nothing to do" means: nothing happens for this PR in this tick, and the tick checks the next one. `Set needs-human` appears several times in the drawing; the reason hangs on the question before it (see table).

```mermaid
flowchart LR
    idle(("nothing to do"))
    conflict{"Merge conflict with the integration branch?"}
    adoptConflict{"Adopted PR the loop has not touched?"}
    requestRebase("Request rebase: set the bot's rebase label")
    resolverLeft{"Resolver attempts left?"}
    resolve("Resolve conflict: Job resolve")
    conflict -. yes .-> adoptConflict
    adoptConflict -. yes .-> requestRebase
    requestRebase --> idle
    adoptConflict -. no .-> resolverLeft
    resolverLeft -. yes .-> resolve
    restartsLeft{"Restarts left?"}
    resolverLeft -. no .-> restartsLeft
    discard("Discard branch, issue ready again")
    discard --> idle
    restartsLeft -. yes .-> discard
    human("Set needs-human + comment why")
    human --> idle
    restartsLeft -. no .-> human
    conflict -. no .-> behind

    behind{"Behind the integration branch?"}
    adoptBehind{"Adopted PR the loop has not touched?"}
    updateBranch("Update branch")
    updateBranch --> idle
    behind -. yes .-> adoptBehind
    adoptBehind -. yes .-> requestRebase
    adoptBehind -. no .-> updateBranch
    behind -. no .-> openComments

    openComments{"Does the PR still have open (unresolved) review threads?"}
    openComments -. yes .-> commentRoundsLeft
    openComments -. no .-> isPipelineRunning
    commentRoundsLeft{"Comment rounds left?"}
    fixComments("Fix open threads and mark them as resolved: Job fix-comments")
    commentRoundsLeft -. yes .-> fixComments
    commentRoundsLeft -. no .-> human

    isPipelineRunning{"Is the pipeline still running?"}
    isPipelineRunning -. yes .-> idle
    isPipelineRunning -. no .-> pipelineError

    pipelineError{"Does the pipeline/actions have errors?"}
    pipelineError -. yes .-> pipelineFixable
    pipelineError -. no .-> noReview
    pipelineFixable{"Can a pipeline fix help? (not a cancelled run, the review or the live verification)"}
    pipelineFixable -. no .-> human
    pipelineFixable -. yes .-> pipelineFixesSpent
    pipelineFixesSpent{"Are the fix attempts of a red check used up?"}
    pipelineErrorFix("Fix pipeline error: Job pipeline-error-fix")
    pipelineFixesSpent -. no .-> pipelineErrorFix
    pipelineFixesSpent -. yes .-> human

    noReview{"Does the PR still need an agent review?"}
    review("Review, findings as comments on the PR: Job review")
    noReview -. yes .-> review
    noReview -. no .-> isSubPr

    isSubPr{"Does the PR go into an epic branch? (sub-PR)"}
    isSubPr -. yes .-> subMergeable
    isSubPr -. no .-> undescribed

    subMergeable{"Should the supervisor merge and is the PR mergeable?"}
    mergeSub("Merge sub-PR into the epic")
    mergeSub --> idle
    subMergeable -. yes .-> mergeSub
    subMergeable -. no .-> idle

    undescribed{"Is the PR description missing?"}
    prDescribe("Write description: Job pr-describe")
    undescribed -. yes .-> prDescribe
    undescribed -. no .-> hasLiveReview

    hasLiveReview{"Has a live review already run on the head?"}
    startLiveReview("Live review, comments on the PR itself: Job live-review")
    hasLiveReview -. no .-> startLiveReview
    markAsReady4Merge("Mark PR as ready-for-merge")
    markAsReady4Merge --> idle
    hasLiveReview -. yes .-> markAsReady4Merge
```

A sub-PR is done after the review, and the supervisor merges it (there is no live review there). Main PRs (standalone PR and epic PR) are **never** merged by the supervisor: after the live review they sit at `ready-for-merge`, and a human decides. A failed live review appears as a red check and is caught earlier by the pipeline question. When an epic PR is merged, "Cleanup" closes the epic issue.

## Conditions of the questions

Counters on the PR (in the marker): resolver attempts (`resolver_attempts`), restarts (`restarts`), fix attempts **per check** (`fix_attempts`), comment rounds (`comment_rounds`). A review without a result is caught by the review job itself (try twice, then `needs-human`), so there is no question for it.

The reason for `Set needs-human` (node `human`) hangs on the question the path came from: `restartsLeft` "The conflict cannot be resolved even after the restarts", `pipelineFixable` "The red check is a cancelled run, the agent's review or the live verification", `pipelineFixesSpent` "A red check is still red after the allowed fix attempts", `commentRoundsLeft` "The review comments are not worked off after the allowed rounds".

| Node | Conditions |
|---|---|
| `conflict` | GitHub reports the PR's merge state as `dirty` (conflict with the base). |
| `adoptConflict` | An adopted PR (`adopt.authors`) the loop has not pushed to yet (marker `adopted_pushed`). The bot maintains its own branch: the loop asks it to rebase instead of resolving. |
| `resolverLeft` | The PR has fewer resolver attempts stored than the setting `limits.resolver_attempts` allows. |
| `restartsLeft` | A sub-PR or standalone PR of an issue, and the PR has fewer restarts stored than `limits.restarts` allows. An epic PR is never discarded (it carries the work of all sub-issues); it goes to `needs-human`. |
| `behind` | The PR goes into the integration branch or a hotfix base (standalone, hotfix or epic PR) and its branch is behind it (the project's rules require the current state). The action updates the branch via GitHub, merging that base into the PR's head. For the epic PR (protected branch), the supervisor merges the integration branch into the epic branch itself. A conflict there shows up in the next tick as `conflict`. |
| `adoptBehind` | An adopted PR (`adopt.authors`) that is behind the integration branch and the loop has not pushed to yet (marker `adopted_pushed`). The bot rebases its own branch instead of the loop updating it. |
| `isPipelineRunning` | At least one check of the head is running (`pending`). For a PR into the integration branch or a hotfix base, "no check reported yet" also counts as running. For a sub-PR it does not (there are projects without checks there). The `live-verification` status does not count, and neither does a pending `agent-review`, which asks for a review (`noReview`). |
| `pipelineError` | At least one check is red (`failure`, `cancelled`, `timed_out`, `action_required`, `error`, `startup_failure`), or the head's live review failed (status `live-verification` is `failure` or `error`). A failed live review is thus a red check named `live-verification`. |
| `pipelineFixable` | At least one red check is a real CI failure a fixer can work on. A cancelled run, the agent's review (`agent-review`) and the live review are red checks but no pipeline findings: no fixer runs for them. |
| `pipelineFixesSpent` | At least one fixable red check has already had as many fix attempts as `limits.check_fix_attempts` allows. The counter runs per check; fix attempts are counted in the marker under the check's name. |
| `openComments` | The PR has open (unresolved) review threads, or the head's agent review is red (`agent-review: failure`), whose findings are then in the review text because GitHub could not accept them as threads. |
| `commentRoundsLeft` | The PR has fewer comment rounds stored than `limits.comment_rounds` allows. |
| `noReview` | The head has no `agent-review` status yet (neither `success` nor `failure`), or a `pending` one: `fix-comments` sets it back when the fixer declined every finding and pushed nothing. This applies to **all** PRs: the verdict belongs to the head, every new head is reviewed again, also after pipeline fixes, comment fixes and resolved conflicts. A head that only merged the base into the PR (branch update) inherits a green `agent-review` and `live-verification` from the previous head when the PR's files are byte-identical on both (blob SHAs against the base); the snapshot sets the statuses on the new head. |
| `isSubPr` | The PR goes into an epic branch (`epic/…`). |
| `subMergeable` | Only with `merge.sub_pr: supervisor`: the head's review is green (`agent-review: success`) and GitHub reports the PR as mergeable (`clean`, `unstable`, `has_hooks` or `behind`). With `auto-merge`, GitHub merges by itself. |
| `undescribed` | Main PRs only. Pipeline green and review passed (the questions before), and the PR text has not yet been written by the project's PR skill (once per PR, not per head). The header line `Closes #n` or `Epic #n` and the provenance block are kept in the new text. |
| `hasLiveReview` | The head has the status `live-verification: success`, or the PR is adopted and `adopt.live_review` is `false`, or its ticket carries a label of `live.skip_labels`. A failed live review is a red check and was already caught at `pipelineFixable`. The action sets the label `ready-for-merge` only if it is still missing (otherwise nothing happens), and remembers the head (`ready_sha`). When the live review is skipped, it also sets `live-verification: success` ("not applicable"), because a ruleset may require that status. |

## Effect of actions and jobs

| Node | Effect |
|---|---|
| `discard` | Closes the PR with a comment, deletes its branch, increases `restarts` on the issue, removes `agent:running` and `needs-human` and sets `agent:ready`: the ticket starts over from the base. |
| `human` | Sets `needs-human` on the PR and on what it belongs to (issue, for the epic PR the epic), and comments the reason. The reason hangs on the question before. |
| `resolve` | Starts `resolve`: the base is merged into the head, the resolver resolves the conflicts, the hard gate checks, then the push (for the epic branch via the protected route). The counter increases before the run. If an attempt fails, the job only comments; the next tick asks again. |
| `updateBranch` | Brings the branch up to the state of the integration branch: task branches via the GitHub API, the protected epic branch by a merge by the supervisor. A conflict shows up in the next tick as a merge conflict. |
| `requestRebase` | Sets the bot's rebase label (`adopt.rebase_label`, Renovate: `rebase`) and one comment that says why; nothing happens while the label is already set. The bot rebases its branch. |
| `pipelineErrorFix` | Starts `pipeline-error-fix`: increases `fix_attempts` for every fixable red check, collects their logs and reports, the fixer repairs, then the push. After that CI decides again. |
| `fixComments` | Starts `fix-comments`: increases `comment_rounds`, the fixer works off the open threads, then the supervisor replies on every thread and resolves every thread it answered, fixed or left alone on purpose. |
| `review` | Starts `review`: sets the status `agent-review` (`pending`, then `success` or `failure`) and posts the verdict as a review. The findings appear as threads on file and line. |
| `mergeSub` | Squash-merges the sub-PR into the epic branch, only if the head is still the one that was checked. A new head or a conflict: the next tick decides again. |
| `prDescribe` | Starts `pr-describe`: the agent writes the PR text; the header line `Closes #n` or `Epic #n` and the provenance block stay. The marker then says `described`. |
| `startLiveReview` | Starts `live-review`: the verifier drives through the app, a comment shows verdict, steps and screenshots, and the status `live-verification` is set. A failure is a red check. The counter `live_attempts` runs per head. |
| `markAsReady4Merge` | Sets the label `ready-for-merge`, remembers the head (`ready_sha`) and comments. If the label is already set for this head, nothing happens. |

## Adopted PRs

A PR from one of the `adopt.authors` bots (Renovate, Dependabot, …) into the integration branch has no ticket. The tick adopts it and runs the standalone-PR path with these differences:

- **Conflict or behind the base before the loop's first push**: the loop sets the bot's rebase label (`adopt.rebase_label`) and comments, instead of resolving or updating the branch. Lockfiles are regenerated, not hand-merged, and a foreign commit makes Renovate stop maintaining the branch. After the loop's first push (marker `adopted_pushed`) the PR is treated like any standalone PR.
- **Red CI**: `pipeline-error-fix` as for any PR.
- **Review**: the project's `skills.review_adopted` (one path, or per adopted author) instead of the ticket review. It runs on `models.reviewer_adopted` (default: `models.reviewer`), so a Claude Code model such as `opus` judges the dependency update and the fixer's commits. It checks, for example, weakened checks (new `eslint-disable`, deleted or softened tests, blindly updated snapshots), changelogs against the actual usage, new transitive packages and install scripts.
- **Description**: the `pr` skill writes it, but the supervisor posts it as a **comment**, never into the PR body, which the bot owns.
- **Live review**: runs with the project's `skills.live-verify_adopted` smoke flow (falling back to `skills.live-verify`), since there is no ticket. `adopt.live_review: false` skips it.
- **Branch review / refactoring**: skipped (no ticket, and the adopted branch is the bot's).
- **Discard and restart**: not possible (there is no issue); the PR goes to `needs-human`.
- **Staleness**: an adopted PR older than `adopt.max_age_days` is closed with a comment in Cleanup; the bot recreates it.
