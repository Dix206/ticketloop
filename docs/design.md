# ticketloop — design

ticketloop turns GitHub issues into reviewed, verified pull requests. A supervisor on a
dedicated server pulls labelled issues, runs coding agents in isolated containers, enforces
hard checks, has a second agent judge the result, verifies the running app, and hands every
pull request into the integration branch to a human. GitHub is the queue and the only state.

This document is the plan for building ticketloop out of an existing single-project
supervisor that two projects run as diverging copies today. It is written for whoever
implements it; decisions are stated, not argued, except where the reason matters for later
changes.

## 1. Scope

**This build, in three steps:**

1. **Extract** the supervisor and the job runner into this repo, project-agnostic, behaviour
   unchanged. Both existing projects switch over at once.
2. **Draw the workflows**: the rules that decide what happens next are drawings (Mermaid
   flowcharts with a table of conditions) that the tick runs; the flow pictures are the same
   files, coloured.
3. **Run jobs through an executor**: each job becomes a declared flow of steps run by a small
   executor on the host; the container only executes single steps.

**Not in this build, but the design must leave room for it (§13):** new flows (bugfix with a
red-green proof, vulnerability fix), other toolchains (e.g. Flutter), tracing to
OpenTelemetry/Langfuse, golden tests for the apps, publishing the repo.

**Non-goals:** a web UI, webhooks or any inbound port, an LLM framework. The agents remain
CLI processes (opencode, Claude Code).

## 2. Principles

1. **GitHub is the only state.** Labels, a marker comment per issue/PR, commit statuses and
   the provenance block in the PR description hold everything. Each tick derives the state of every item from a
   fresh snapshot. A supervisor restart loses nothing; a crashed job is cleaned up and redone.
2. **Trusted host, untrusted container.** The supervisor alone talks to GitHub and pushes.
   Everything that executes repository code runs in a Sysbox run container without a GitHub
   token. Orchestration logic lives on the host; a run cannot change what judges it.
3. **One definition, four uses.** Workflows and flows are written once. From that one
   definition come the decisions, the job execution, the pictures and the structural tests.
4. **The core knows no project.** No project, organisation, bot or host name in this repo.
   Everything project-specific comes from the server registry or from the project's
   `.ticketloop/` directory.
5. **Variants are core strategies.** A project selects and parametrises; it does not replace
   core code. A new variant lands in the core as a strategy and is available to every project.
   Project code that overrides core behaviour is an escape hatch that needs a written reason.
6. **One version for all.** Every project runs the core version on `main`. Improvements apply
   everywhere at once; new behavioural variants are opt-in with the old behaviour as default.
7. **A human merges into the integration branch.** The loop merges only sub-PRs into epic
   branches.

## 3. Architecture

```mermaid
flowchart LR
    subgraph GH["GitHub (per project)"]
        I["Issues, labels,<br/>markers, statuses"]
        P["Pull requests,<br/>CI checks"]
    end
    subgraph Host["Agent server (trusted)"]
        T["tick (systemd timer<br/>+ after every job)"]
        R["Registry<br/>projects.d/*.yaml"]
        D["engine<br/>(workflows)"]
        X["executor<br/>(flows)"]
        C["Trusted clone<br/>per project"]
    end
    subgraph Box["Run container (Sysbox, untrusted)"]
        RU["runner primitives"]
        A["opencode / Claude Code"]
        S["inner dockerd<br/>(test stacks)"]
    end
    R --> T
    I --> T --> D
    D -->|"non-job actions"| I
    D -->|"job (systemd unit)"| X
    X -->|"docker exec"| RU --> A
    RU --> S
    C -->|"read-only /mirror"| Box
    X -->|"bundle in, push out"| C --> P
    X --> I
```

- **Tick:** one process for all registered projects. Reads each project's snapshot, runs
  the workflows, applies non-job actions, launches jobs as transient systemd units within the
  server-wide slot pool. Runs every 5 minutes and right after every job; `flock` prevents
  overlap.
- **Job:** one systemd unit per job (`ticketloop-job-<project>-<kind>.<target>`). Runs one
  flow through the executor; each step that needs repository code is a `docker exec` into the
  job's run container.
- **Runner:** a library of single steps inside the run image (§6.3). It holds no control flow
  beyond a single step.

## 4. The model

Two levels of statecharts.

### 4.1 Workflow (across jobs)

What the tick does for a project is a set of **workflows**: Markdown files in
`ticketloop/workflows/` (`tick.md`, `cleanup.md`, `pull-request.md`). Each holds one Mermaid
flowchart, the specification the tick runs, and a table `| Knoten | Bedingungen |` with what
each question asks. Nothing is stored about an item: each tick derives everything from a fresh
snapshot (§2).

```mermaid
flowchart LR
    openPR{"Offener PR ohne needs-human und ohne aktiven Runner?"}
    workPR[["PR bearbeiten"]]
    openPR -. ja .-> workPR
    openPR -. nein .-> epicToFinish
```

The dialect is small and checked on load (`ticketloop/workflow.py`):

- `id{"text"}` a **question**, with one `ja` and one `nein` edge;
- `id("text")` an **action** or a **job** (a node whose text says `Job <kind>` starts that job);
- `id[["text"]]` another **workflow**, run as a step; `id(("text"))` an **end**;
- `a -. ja .-> b` an outcome of a question, `a --> b` the way on after an action or a step,
  `a -. nichts zu tun .-> b` the way on after a step that found nothing to do.

The drawing fixes the structure: which questions, in which order, where `ja` and `nein` lead.
`ticketloop/rules.py` binds a function to every node id: for a question the condition over the
snapshot (the text of the node is documentation and changes nothing), for an action the
`Action` it yields. `ticketloop/engine.py` walks the graph and has fixed rules, written down
once and not drawn in each picture:

- A question about **several items** (`rules.each`: open PRs, epics, issues) runs its `ja` path
  once for each matching item, in order (smallest number first); then the walk goes on along
  `nein`. A yes/no question (`rules.when`) takes one item inside a workflow run for it.
- An **action** or **step** ends the path of the item it ran for. Outside an item an action
  goes on along its `-->` edge. An end ends the path.
- The result is sorted: **actions without a slot** (always taken), **jobs on work under way**
  (in the order asked), **jobs on new work** (implementing a ticket, smallest first). The slot
  pool (§8) decides which jobs start; with one slot the tick ends with the first.
- **Chains** (a job running the next step in its own container) stay: the job asks the engine
  whether the next tick would start exactly that step (`engine.next_step`: the PR workflow run on
  the PR read afresh), and runs it if so.

Every question has a function and a row in its table, every function a node; both are checked
(`structure.workflow_problems`, tests derived from the drawings: every path of the PR workflow
is run through the engine). To change what the loop does, change the drawing and the function
that answers a question; to change a limit, the project's `limits`.

### 4.2 Flow (inside a job)

A **flow** is a set of named **steps** with transitions on the step's outcome, run by the
**executor** (`ticketloop/flow.py`) on the host. A step returns an outcome; its transitions
name the next step or an end of the flow (`end("green")`). State lives in a plain object the
steps share, for the duration of the job only; there is no checkpointer. The declarations are
`ticketloop/jobflows.py`:

```python
GATE = flow(
    "gate",
    "Hard gate",
    [
        step("preflight", _gate_preflight, {"ok": "autofix", "broken": end("infra")}, label="services and tools up"),
        step("autofix", _gate_autofix, {"done": "verify", "timeout": "timed-out"}, label="prettier and eslint --fix, committed"),
        step("verify", _gate_verify, {"green": "clean", "red": "round", "timeout": "timed-out"}, label="static checks, related tests, …"),
        step("round", _gate_round, {"fix": "fix", "stop": "verdict"}, does=HOST, label="rounds left, progress made?"),
        step(
            "fix",
            _gate_fix,
            {"changed": "recheck", "unchanged": "round", "rate-limit": end("rate-limit")},
            does=AGENT,
            label="fixer with every finding, committed",
            limit="gate_rounds",
        ),
        step("recheck", _gate_recheck, {"green": "clean", "red": "round", "timeout": "timed-out"}, label="…"),
        step("verdict", _gate_verdict, {"green": end("green"), "red": "postflight"}, label="only flaky left: green"),
        ...,
    ],
)
```

- A step `does` one of three things: a **runner primitive** in the container (`BOX`), an
  **agent** in the container (`AGENT`, the primitive `agent`), or a decision of the supervisor's
  own (`HOST`). Every step that needs the workspace is a `docker exec` of a primitive whose input
  and output are JSON files under `/job/steps` (`ticketloop/segment.py`).
- Flows nest: `implement`, `review-fix` and `resolve` run `GATE` as a step (`sub(GATE, enter=…,
  leave=…)`); its end outcomes are that step's outcomes. `pr-fix` runs `pr-fix-recheck`, the
  gate's loop after a CI fix.
- `limit` names what bounds a loop; the step checks it (the round
  counter, the budget), the pictures and the structural tests read it.
- One flow per kind of container run; a job runs one or two of them (`JOB_FLOWS`: `implement`
  runs `sync`, then `implement`, in one container). What a job writes to GitHub before and after
  stays in `ticketloop/flows.py`.
- What must survive from one primitive to the next lives on disk in the container: the
  workspace, and the gate's measured coverage and output numbering (`/job/gate/gate.state.json`).

### 4.3 Strategies

A strategy is a named choice with a fixed set of values, each contributing transitions, flow
steps, prompt texts or parsers. Initial set (from the inventory of the two current projects):

| Strategy                   | Values                                                             | What it switches                                                                                   |
| -------------------------- | ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------- |
| `contract`                 | `req-ids`, `acceptance-criteria`                                   | ticket parser and checks, type and review instructions, PR body, reviewer/live/describe inputs, live table column |
| `ticket_types`             | subset of `impl`, `fix`, `journey`                                 | which types the contract accepts; `journey` requires `req-ids` and enables the gate's e2e part      |
| `merge.sub_pr`             | `auto-merge`, `supervisor`                                         | auto-merge armed at PR creation, or action `merge-sub-pr` (squash bound to the reviewed head SHA, mergeable states `clean`, `unstable`, `has_hooks`, `behind`) |
| `gate.checks`              | `static`, `related-tests`, `diff-coverage`, `specs-coverage`, `script-checks`, `e2e` | which checks the gate runs; `specs-coverage` skips epic bases; `e2e` runs only for `journey` and doubles the budget |
| `lint.warnings_fail`       | bool                                                               | ESLint warnings as findings (with `--max-warnings=0`) or only files with errors                    |

### 4.4 Observer

The tick, the jobs and the executor report events to observers (`ticketloop/observe.py`):
`tick.decided` (project, kind, target), `job.started`/`job.ended`, `segment.started`/`segment.ended`
(one container run), `step.started`/`step.ended` (path such as `implement › gate › fix`, outcome,
duration). One observer writes the log: steps into the job's log, jobs and container runs into
the supervisor log. An observer never fails the loop.

Monitoring ([ADR-0009](adr/0009-monitoring-as-a-side-channel.md)) is a side channel the loop
never reads. Two observers feed it: `ticketloop/metrics.py` writes what each job runs and its
current step as a Prometheus text file (the tick adds slots, pauses and items waiting for a
human), and `ticketloop/tracing.py` sends each job as an OpenTelemetry trace (job › container run ›
step › nested step; off without `OTEL_EXPORTER_OTLP_ENDPOINT`). A self-hosted Grafana stack under
`server/monitoring/` reads both and the job logs. The agent CLIs run with JSON output; the runner
reads it (`runner/telemetry.py`) into the job log, the verdict text, and a summary and transcript
per call. Each agent call becomes a span with model and tokens, each refused tool call one below
it, and `ticketloop/transcripts.py` writes the transcripts, redacted, for Loki. Grafana's "Now"
replaced the herdr job mirror. Provenance lives with the change: the host writes `Ticketloop-Run`,
`-Job`, `-Agent` and `-Core` trailers into every commit it imports from a run
(`workspace.add_trailers`), and each job's entry (run, agents and models, tokens, duration, result,
trace) goes into a block of the PR description (`ticketloop/provenance.py`), which replaced the
timeline comment.

### 4.5 Structural tests and pictures

**Structural tests** (`ticketloop/structure.py`, run in CI). For every workflow: the drawing
follows its dialect (questions with `ja` and `nein`, ends lead nowhere, one entry, every node
reachable, every question has a row in the conditions table); every node has a function in
`rules.py` and every function a node; the `ja` path of a question about items is one action or
step that leads on consistently.

For every flow inside a job: every step has a label and a unique name; every outcome leads to
an existing step or an end; every step is reachable from the start; every loop passes a step
with a `limit`; a step that runs a flow has a transition for each of that flow's ends; every job
kind names its flows, and every flow is run by a job or another flow.

**Pictures**, generated from the same declarations by `ticketloop graph`:

- **Core picture** ([`docs/flows/README.md`](flows/README.md)): a legend, then the workflows (the
  drawing as written, coloured by what its nodes are, a click on a job opens its drawing, a click
  on a workflow its section) each with the conditions of its questions, then under "Jobs" the
  hand-drawn flows inside the jobs (`ticketloop/workflows/jobs.md`: what the supervisor and the
  container do, the hard gate, the actions without a slot). The server-wide slot pool is left
  out. CI fails when the picture is not current.
- **Project picture**: the same, with a project's facts (contract, strategies, limits) in its
  header. The supervisor proposes it as
  `.ticketloop/FLOWS.md` plus an interactive `.ticketloop/FLOWS.html` (and vendored
  `mermaid.min.js`) via `ticketloop/picture.py`: each tick it draws the picture with the running
  core and the configuration from the integration branch; when that differs from the files there,
  the branch `ticketloop/flows` is reset to the integration tip with the new files as its only
  commit and one PR is kept open (also redone when the integration branch changed a picture file
  meanwhile). Nothing is stored, so a core deploy and a change to `.ticketloop/` both simply make
  the drawing differ. Once the integration branch carries the current picture, an open PR is
  closed and the branch removed. The cleanup workflow sets `live-verification` to `success`
  ("not applicable: generated flow diagram only") while the PR changes only those picture files,
  so rulesets that require it do not block, and hands a PR that changes more to a human. A human
  merges it. Off with `TICKETLOOP_FLOWS_PR=0`,
  and always off for a project whose registry entry sets `config_dir`.
- Locally: `ticketloop graph --config <project dir>` draws any configuration, also before it is
  merged.

Workflow shapes: diamond a question (yellow), box an action without a slot (orange), a job
(turquoise) or a hand-over to a human (violet, `needs-human`), double frame another workflow,
circle an end. Flow shapes (inside a job): rectangle a primitive, hexagon an agent, rounded box a
decision of the supervisor's, double-sided box a flow run as a step, stadium an end.

## 5. Workflows (current behaviour)

What the tick does, in the order it asks (`ticketloop/workflows/*.md`; the pictures are
generated from them).

**Tick**: the workflow chart (when the drawn picture differs from the one on the integration
branch: action `update-workflow-chart`) → **cleanup** → every open PR without `needs-human` and
without a live job runs the **PR workflow** → every epic whose sub-issues are all done and that
has no PR gets `epic-finish` → every ready sub-issue gets `implement-subissue` → every ready
issue without parent gets `implement-issue`. "Ready for the agent": `agent:ready`, valid
contract, no open "blocked by", no open PR, no `needs-human`, no live job, the model not paused,
`retry_after` reached; a sub-issue also needs an epic with a valid branch name that does not
need a human.

**Cleanup** (no slot, for every matching item): a ticket labelled `agent:running` without a live
job is recovered (branch discarded, back to `agent:ready`); a ready ticket with a broken contract
is rejected with the reason (`needs-human`); an epic without a valid branch name needs a human;
a merged task PR or epic PR closes its issue; `ready-for-merge` is removed when the head changed;
a flows-PR with foreign files needs a human, one with only the picture files gets its
`live-verification` status.

**PR workflow** (for every PR: a sub-PR into an epic branch, a standalone PR or the epic's own PR
into the integration branch): conflict → `resolve` (≤ `resolver_attempts`), then `discard`
(≤ `restarts`; never for the epic PR), then `needs-human` · behind the integration branch →
action `update-branch` (the protected epic branch is merged by the supervisor itself) · pipeline
running → nothing · a red check, the live review counted, → `pipeline-error-fix` (≤
`check_fix_attempts` per check), then `needs-human` · open review threads, or a red review →
`fix-comments` (≤ `comment_rounds`), then `needs-human` · no `agent-review` status on the head →
`review` (for every PR, every new head) · a sub-PR → action `merge-sub-pr` (strategy
`merge.sub_pr: supervisor`, review green and mergeable) · a main PR without description →
`pr-describe` · no live review on the head → `live-review` · else action `mark-ready`
(`ready-for-merge`, a human merges).

**Across all:** items with `needs-human` or a live job are skipped. A job killed from outside
counts as an attempt (counters rise before the run). A failed live review is a red check like
any other; the label for "a human has to step in" is `needs-human` alone, dependencies run through
GitHub's "blocked by". Counters live in the marker comment of the PR (`resolver_attempts`,
`restarts`, `fix_attempts` per check, `comment_rounds`) or of the epic (`finish_attempts`).

## 6. Jobs

### 6.1 Job kinds and chains

| Job              | Item          | Flow (summary)                                                                                              |
| ---------------- | ------------- | ----------------------------------------------------------------------------------------------------------- |
| `implement-subissue` | sub-issue | create the epic branch if missing → sync epic with integration branch → prepare → implementer → gate → push, open PR into the epic (+ strategy merge) |
| `implement-issue` | issue         | prepare → implementer → gate → push → branch-review (Claude) → gate → push, open PR into the integration branch |
| `epic-finish`    | epic          | merge integration branch → branch-review → gate → push → open the epic PR (≤ 2 attempts without a PR)       |
| `resolve`        | PR            | prepare → merge base → resolver → merge checks (no lost commits, no markers) → gate → push                   |
| `pipeline-error-fix` | PR        | collect every red check's log (the live review's report counts as one) and `*-test-report` artifacts → findings → pre-existing check on a develop worktree → implementer → local recheck (≤ `pr_fix_local_rounds`) → push |
| `fix-comments`   | PR            | open review threads (and a red review's text) → implementer → gate → push → reply on every thread, resolve the fixed ones |
| `review`         | PR            | prepare at head → reviewer (read-only) → parse verdict → status `agent-review` + PR review whose findings are review threads |
| `pr-describe`    | main PR       | Claude with the project's `pr` skill → PR body (link line and provenance block kept)                         |
| `live-review`    | main PR       | Claude + Playwright MCP with the project's verify skill → verdict table, UI coverage, screenshots to the evidence repo, status `live-verification` (failure is a red check) |

Chains (same container, only if the next tick would start exactly that step):
`review → fix-comments`, `pr-describe → live-review`; `review` never inherits a container (it is
the only job that does not execute the author's code). `implement-issue` always runs two agent
steps in its container.

### 6.2 The gate

As today (fix loop): autofix without an agent → one check pass without stopping at the first
failure (static checks of touched apps, related tests once, strategy checks) → re-run failed
test files to tell flakes apart → one fixer call with every finding → targeted re-check →
repeat. Exits: green; only flakes left (green with a note); round budget; same findings twice
(no progress); wall clock (timeout, no infra restart); infrastructure (restart the run, no
re-prompt). Test timeouts × `test_timeout_factor` in the container.

What the checks are comes from the project's configuration, handed to the runner in
`context.json` by the supervisor (read from the integration branch). Project scripts (diff and
spec coverage, script checks) are taken from the integration branch of the trusted clone
(`gate.trusted_paths`, exported from `/mirror` at job start), never from the branch under work
or the image.

### 6.3 Runner primitives

The run image offers single steps, each `docker exec <container> python3 -m runner <primitive>
--input /job/steps/<n>-<primitive>.json --output /job/steps/<n>-<primitive>.out.json`, with the
container run's context in `/job/context.json` (`runner/primitives.py`):

| Primitive                    | Does                                                                                   |
| ---------------------------- | -------------------------------------------------------------------------------------- |
| `setup`                      | once per container run: git identity, the core's roles with the project's models, the trusted paths |
| `prepare`                    | clone from `/mirror`, check out branch, copy untracked env files, install dependencies |
| `agent`                      | one agent task (`runner/tasks.py`: implement, review, review-fix, resolve, branch-review, pr-fix, fix, live-verify, pr-describe): renders its prompt, runs opencode or Claude Code; exit, rate-limit detection, verdict |
| `commit`, `ahead`, `head`, `merge-base`, `merge`, `merge-problem`, `changed`, `diff`, `epic-journeys` | git in the workspace |
| `preflight`                  | services and tools the gate needs                                                     |
| `autofix`, `verify`, `recheck` | the gate's passes (§6.2), findings as JSON                                          |
| `verdict`                    | how a gate ends: green with flaky notes, red with what is left, or out of time         |
| `ci-findings`, `preexisting` | red CI checks as findings; the same failures on the integration branch                 |

A primitive that fails writes `{"error": "infra" | "crash"}`; one that ends without an output is
an infra failure. A container run has the time one runner call had (`agent_timeout_sec * 3`);
each primitive gets what is left of it. The commits leave as a git bundle (`sandbox.export_bundle`).

The commands behind the checks come from the project's `project.yaml` (§7.2), run by the core's
gate primitives (`runner/checks.py`); the projects need no gate scripts of their own.

## 7. Project interface

### 7.1 Registry (server)

`/opt/ticketloop/projects.d/<name>.yaml`, written by the operator, never in a repo:

```yaml
name: shop                      # used in unit, container and label names
repo: example-org/shop
token_file: /opt/ticketloop/secrets/shop.token   # the project's bot PAT (GH_TOKEN)
git_identity: { name: shop-bot, email: shop-bot@users.noreply.github.com }
evidence_repo: example-org/shop-agent-evidence   # optional; screenshots stay on the server without it
enabled: true
```

### 7.2 `.ticketloop/` (project repo)

```
.ticketloop/
  project.yaml        # what the loop does in this project
  prompts/            # texts for named prompt slots
  Dockerfile          # FROM ticketloop-runner:<version> + the project's toolchain
  FLOWS.md            # generated Markdown picture, via bot PR
  FLOWS.html          # interactive view of the same picture (open locally)
  mermaid.min.js      # offline Mermaid for FLOWS.html
```

`project.yaml` (schema 1; every field except `apps` and `models` has a core default; an unknown
key is an error). The complete reference is `ticketloop/project.py`; two full configurations are
under [`examples/`](../examples). Shape:

```yaml
schema: 1
branches: {integration: develop, protected: [develop, main, "release/*"]}
contract: acceptance-criteria            # req-ids | acceptance-criteria
contract_doc: .agents/skills/to-tickets/TICKET_CONTRACT.md
ticket_types: [impl, fix]                # journey needs req-ids and `journeys`
merge: {sub_pr: supervisor}              # auto-merge | supervisor
gate:
  checks: [static, related-tests]        # + diff-coverage, specs-coverage, script-checks
  rounds: 4
  timeout_sec: 7200
  test_timeout_factor: 3
  services: {compose: docker-compose.local.yml, up: [backend_db_test]}
  env: {}                                # for the gate's checks and the agents' own test runs
  trusted_paths: [scripts]               # taken from the integration branch for the checks
  diff_coverage_script: ""               # required by diff-coverage
  specs_coverage_script: ""              # required by specs-coverage
lint: {warnings_fail: false}
apps:
  backend:
    dir: apps/backend                    # default apps/<name>
    static:                              # check → command, in order, run in the app directory
      eslint: pnpm exec eslint "{src,test}/**/*.ts"
      typecheck: pnpm typecheck
    format: ["src/*.ts", "test/*.ts"]    # fnmatch, relative to the app; prettier --write
    lint: ["src/*.ts", "test/*.ts"]      # the files eslint looks at in a change: eslint --fix, and the gate's eslint check (default: every js/ts file)
    autofix_extra: ["pnpm run openapi:export"]
    tests: {runner: jest, command: node ./node_modules/jest/bin/jest.js, args: [], env: {}, coverage: false, before: "", suites_per_process: 25, shards: 0}
    suite_wide: {paths: [src/test/], names: [package.json, pnpm-lock.yaml], tests: related, smoke: []}
script_checks: {}                        # name → script path (from trusted_paths)
ci: {check_apps: {backend: backend}, check_scripts: {}, test_step: '\btests?\b', ci_only: 'semgrep|vulnerab|jscpd|duplication|coverage'}
journeys: {app: "", glob: ""}            # the journey ticket's app and files
live: {skill: verify-shop, ui_paths: [apps/web-app/src]}
models: {implementer: …, reviewer: …, resolver: …, fixer: …, branch_reviewer: opus, verifier: opus, describer: opus}
limits: {comment_rounds: 4, resolver_attempts: 2, restarts: 1, check_fix_attempts: 2, pr_fix_local_rounds: 2, infra_retries: 1, agent_timeout_sec: 10800}
run: {memory: 4g, cpus: 3, pids: 4096}
image: {inputs: [.ticketloop, ":(glob)**/pnpm-lock.yaml"], build_args: []}
```

`examples/` holds complete configurations that together exercise every strategy value; the
core's tests run against them. `ticketloop validate` checks a project's config against the
current schema (locally or in the project's CI); the tick validates too and pauses only that
project when its config is invalid.

`models` names one model per role. Four roles run on opencode (`implementer`, `reviewer`,
`resolver`, `fixer`); Claude Code does three jobs, each with its own role and model:
`branch_reviewer` (the refactoring pass over a branch), `verifier` (the live check of the UI),
`describer` (the PR text). The role is also what the monitoring stack and the provenance block
report an agent call under. The former single `claude:` key is still read, as the default of
the three, so a project can move to the new keys after the core is deployed; it will be removed.

### 7.3 Prompts

Prompts belong to the core. Project-specific text goes into named slots, filled from
`.ticketloop/prompts/<slot>.md`; an empty slot renders nothing. Initial slots:
`test_commands`, `domain_docs`, `rules`, `seed_rule`, `review_notes`. Contract-specific text
comes from the `contract` strategy. A project may replace a whole prompt file; the tick logs
every replaced prompt.

### 7.4 What stays in the project

Skills (front half: grilling, spec, tickets; back half: `pr`, `branch-review`, verify skill and
its feature map, `journey`), `AGENTS.md`, project scripts referenced by name
(`diff-coverage-check.sh`, `specs_coverage_check.sh`, other script checks), CI workflows.

### 7.5 Contracts with the project's CI and GitHub

- CI uploads JSON test results as artifacts named `*-test-report` (Jest, Vitest or
  Playwright JSON); `pipeline-error-fix` reads them.
- CI ignores pushes to `supervisor-staging/**` (the staging push that lets the supervisor set
  `agent-review` before moving `epic/**`).
- Status contexts `agent-review` and `live-verification`; rulesets may require them.
- Labels `agent:ready`, `agent:running`, `needs-human`, `ready-for-merge`.
- The bot PAT needs Contents, Pull requests, Issues: write, Actions: read (and Contents:
  write on the evidence repo).

## 8. Multi-project runtime

- **Slots:** one pool for the server (`slots` in the core config). In-flight work goes before
  new tickets across projects; between projects with in-flight work, the one waiting longer
  wins; new tickets go round-robin. Replaces today's file protocol between supervisors.
- **Rate limits:** a run that hits a model quota pauses that **provider/model** for all
  projects (`rate_limit_pause_sec`), not just the ticket.
- **Prewarm:** at most one warm container per project, only for projects with queued or
  in-flight work; adopted only when its fingerprint (image, run arguments, run env) matches.
- **Slot volumes** (inner `/var/lib/docker`): one per project and slot.
- **Credentials:** one set of model credentials on the server (`run.env`, opencode
  `auth.json`); never a GitHub token in a container. Each GitHub call runs with the project's
  token (`GH_TOKEN`).
- **Language:** every text the bot writes to GitHub is English.

## 9. Images and deploy

- **Base image** `ticketloop-runner` (`runner/Dockerfile`, labelled with its core commit): Node 24
  (checksum-verified), corepack, Docker CE inside, opencode and Claude Code (pinnable by build
  args), Playwright Chromium in the version the pinned `@playwright/mcp` depends on, the runner,
  opencode base permissions (no tool reads `.env` files, `*.env.example` allowed). No project code.
- **Project image** `ticketloop-<project>` (labelled with core and project commit): the project's
  `.ticketloop/Dockerfile` (`ARG BASE_IMAGE` / `FROM ${BASE_IMAGE}`) on a clean export of its
  integration branch: pnpm pin if the project has no `packageManager`, the pnpm store seeded for
  its apps (`/opt/pnpm-store`), extra tooling. Builds go to `:next` and are switched to `:latest`.
- **Roles** are written into the container's global opencode config per job
  (`~/.config/opencode/agents/ticketloop-<role>.md`) with the project's models.
- **Core deploy:** a merge to `main` → build base → build every project image → switch the
  core checkout and all images together once no job of any project is live. New jobs are held
  while switched images wait.
- **Project deploy:** a change on a project's integration branch to `image.inputs` (default
  `.ticketloop` and every `pnpm-lock.yaml`) → rebuild and switch that project only.
- After moving the core checkout the supervisor runs `uv sync --frozen --no-dev` and
  `ticketloop bootstrap`; if either fails, the timer is stopped and the loop stays paused.
- A failed build is not retried for the same commit; the old images keep running.

## 10. Server layout and identifiers

```
/opt/ticketloop/
  core/                 checkout of this repo (deployed from main)
  config.env            core settings (slots, prewarm, auto-deploy, monitoring)
  projects.d/*.yaml     registry
  secrets/              bot tokens (0600)
  run.env               model credentials for containers
  state/                tick lock, rate-limit pauses, deploy state
  projects/<name>/
    repo/               trusted clone (read-only /mirror)
    runs/  logs/  state/
```

| Thing                | Name                                              |
| -------------------- | ------------------------------------------------- |
| systemd              | `ticketloop.{service,timer}`, `ticketloop-deploy`, `ticketloop-job-<project>-<kind>.<target>`, `ticketloop-tick-after-<job>` |
| containers           | `ticketloop-<project>-run-<job>`, `ticketloop-<project>-run-warm` |
| Docker labels        | `ticketloop.project`, `ticketloop.job`, `ticketloop.slot`, `ticketloop.warm` |
| network              | `ticketloop-runs` (no inter-container traffic; private ranges, VPN overlays, link-local and host blocked) |
| marker / tags        | `<!-- ticketloop {…} -->`, `<!-- ticketloop-provenance -->` (PR description), `<!-- ticketloop-ui-screenshots -->` |
| CLI                  | `ticketloop tick \| status \| snapshot \| validate \| graph \| bootstrap \| build-image \| job` |

Server provisioning (`server/provision.sh`, firewall, isolation check, systemd units) lives in
this repo, free of host-specific values; how to use it: [operations.md](operations.md).

## 11. Repo layout

```
ticketloop/
  ticketloop/           supervisor: tick, snapshot, engine + rules (the workflows' functions), workflow (parser),
                        workflows/ (the drawings the tick runs), jobflows, flow (executor), observe,
                        strategies, github, sandbox, deploy, registry, config schema, graph
  runner/               job runner, gate primitives, prompts, roles, contract texts, base Dockerfile
  server/               provisioning, firewall, isolation check, systemd units
  examples/             project configurations covering every strategy value
  docs/                 design (this file), flows/ (generated), operations, adr/, glossary
  tests/
```

Python 3.12, dependencies allowed and pinned with `uv` (lockfile). CI: lint, type check, tests,
structural tests, `ticketloop graph --check` (generated pictures are current).

## 12. Build plan and acceptance

**Step 1 — extract, behaviour unchanged.**
Move supervisor and runner here, replace every project constant by registry/`project.yaml`
values and the strategies of §4.3, one process for all projects, slot pool in process, English
texts, `ticketloop` identifiers. Gate primitives replace the projects' `check.sh`/`app-checks.sh`.
*Accepted when:* the existing supervisor and runner tests pass against the example configs of
both strategy sets; a dry-run tick on each project's real GitHub state lists the same actions
as the old supervisor (names aside); one real ticket per project runs end to end.

**Cutover** (both projects at once): wait until nothing is in flight, record snapshots of both
projects (input for step 2), stop the old timers, install the core, write the registry, build
images, merge each project's prepared switch PR (adds `.ticketloop/`, removes the old
supervisor, runner, gate scripts and their CI jobs), start `ticketloop.timer`. The server
steps live in a temporary runbook outside this repo.

**Step 2 — declarative decisions.**
Replace `decide`'s code by declarations of what happens next, generic evaluation, structural
tests, generated pictures (core and per project). First as lifecycles (states, guards,
transitions); since the loop's rules were redrawn as workflows (§4.1, §5: the drawings are the
program, an engine runs them), the lifecycles, `decide` and the tick's own picture are gone. The
tests derived from the drawings (`tests/ticketloop/test_engine.py`) pin the behaviour.
*Accepted when:* the recorded snapshots produce the same actions before and after; structural
tests pass; the generated pictures match §5.
*Proof (done):* a differential test ran the step-1 `decide` and the declarations side by side
on generated snapshots of every shape and both merge strategies, and the recorded snapshots of
both projects gave the same actions. The frozen copy and that test were removed afterwards.

**Step 3 — executor.**
Flows of §6 as declarations, executor on the host, runner reduced to primitives, observer hook.
*Built:* `ticketloop/flow.py` (model, executor), `ticketloop/jobflows.py` (every flow of §6 and
the gate), `ticketloop/segment.py` (a container run), `ticketloop/observe.py`, `runner/primitives.py`.
Tests run the flows against the primitives in-process (`tests/runner/test_executor.py`). The
acceptance below needs the server: until then the old runner interface is gone from the code, so
roll out base image, project images and supervisor together (the deploy does).
*Accepted when:* job tests pass; one ticket, one review round, one CI fix round, one epic end
with live verification run on a real project; the timeline comment showed the same rows as before (it was replaced by the provenance block, ADR-0009).

## 13. Extension points

| Later                     | Plugs in as                                                                                   |
| ------------------------- | --------------------------------------------------------------------------------------------- |
| Bugfix flow               | ticket type `bug` → flow: reproduce → failing test → gate step "red on base" → fix → gate "green" → standalone PR workflow; `needs-human` "not reproducible" when the test cannot be red |
| Vulnerability fix         | issues created by a scan (`type: vuln`), flow: scan red → upgrade → scan green + gate → PR; `agent:ready` set by the scan for patch/minor |
| New triggers              | items the tick already reads: issues opened by other systems, comment commands (`/ticketloop retry`) |
| Other toolchains          | `apps.<app>.toolchain` with its commands and output parsers (e.g. `flutter`: `dart analyze --format=machine`, `flutter test --machine`, lcov) |
| Tracing                   | decided in [ADR-0009](adr/0009-monitoring-as-a-side-channel.md): an OpenTelemetry observer (trace per job, span per step and agent call); tokens and transcripts leave the container as files the host exports, never by the container's own telemetry |
| Python-native agents      | a flow step type that calls an API agent instead of a CLI; a flow could then be compiled to an agent framework where that pays off |

## 14. Open items

- Read the current server values (`.env`, `run.env`, `shared.env`) of both installations
  before step 1; they decide which defaults of the inventory actually apply.
- Merge the two lists of CI checks that cannot be re-checked locally (coverage steps; Semgrep,
  vulnerability scans, jscpd) into one core default.
- Decisions are recorded in [`adr/`](adr/README.md), terms in the [glossary](glossary.md).
