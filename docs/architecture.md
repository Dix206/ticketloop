# Architecture

ticketloop is two Python packages. `ticketloop/` is the supervisor on the host: it decides from
GitHub alone what happens next, starts each job as a systemd unit, and drives the job step by step.
`runner/` is the library of single steps inside a job's run container, where the agents and the
project's checks run. The container never talks to GitHub. This document describes the parts and
where each lives in the code. Setting up a server is in [setup.md](setup.md), every setting in
[project-config.md](project-config.md), and the reasons behind the choices in the
[ADRs](adr/README.md).

## Principles

1. GitHub holds all state: labels, one marker comment per issue and pull request
   (`<!-- ticketloop {…} -->`), the commit statuses `agent-review` and `live-verification`, and the
   provenance block in the pull request description. Each tick derives every item's state from a
   fresh snapshot, so a restart loses nothing and a crashed job is cleaned up and redone
   ([ADR-0001](adr/0001-github-is-the-only-state.md)).
2. The host is trusted, the run container is not. Only the supervisor holds GitHub tokens and
   pushes; the agents and the repository's code run in a Sysbox container without them
   ([ADR-0003](adr/0003-trusted-host-untrusted-run-containers.md),
   [ADR-0010](adr/0010-agent-credentials-withheld-tripwire-and-record.md)).
3. The core knows no project. Everything project-specific comes from the server's registry or from
   the project's `.ticketloop/` directory.
4. A project selects among core strategies with fixed values (for example `contract: req-ids`); it
   does not replace core code. One core version, deployed from `main`, runs every project
   ([ADR-0005](adr/0005-variants-as-core-strategies-one-core-version.md)).
5. A human merges every pull request into the integration branch; the loop merges only sub-PRs into
   epic branches ([ADR-0007](adr/0007-a-human-merges-into-the-integration-branch.md)).
6. The workflows are drawings, and the tick runs those drawings
   ([ADR-0011](adr/0011-workflows-as-drawings-the-tick-runs.md)).

## Components

| Part | Runs as | Code | Does |
| --- | --- | --- | --- |
| Tick | `ticketloop.service`, started by `ticketloop.timer` every 5 minutes and by every job that ends | `ticketloop/tick.py` | one pass over every project: snapshot, decide, share the slots, act |
| Engine and rules | inside the tick | `ticketloop/engine.py`, `ticketloop/rules.py`, `ticketloop/workflows/*.md` | walks the workflow drawings and answers each question from the snapshot |
| Slot pool | inside the tick | `ticketloop/pool.py` | shares the server-wide slots between projects, pauses models that hit their quota |
| Job | transient systemd user unit `ticketloop-job-<project>-<kind>.<target>` | `ticketloop/jobs.py`, `ticketloop/flows.py` | one job for one issue or pull request: reads GitHub before, writes labels, comments, statuses and pushes after |
| Executor and flows | inside the job | `ticketloop/flow.py`, `ticketloop/jobflows.py`, `ticketloop/segment.py` | runs the declared steps of a job, each step in the container or on the host |
| Run container | Sysbox container `ticketloop-<project>-run-<job>` | `ticketloop/sandbox.py`, `runner/Dockerfile` | workspace, agents, the project's test stacks |
| Runner primitives | `python3 -m runner <primitive>` inside the container | `runner/primitives.py` | one step each: `prepare`, `agent`, `verify`, `commit`, … |
| Deploy | transient unit `ticketloop-deploy`, checked by every tick | `ticketloop/deploy.py` | rebuilds images on new commits and moves the core checkout |
| Observers | inside the tick and the jobs | `ticketloop/observe.py`, `ticketloop/metrics.py`, `ticketloop/tracing.py`, `ticketloop/transcripts.py` | job log, live metrics, traces, agent transcripts |

The command line (`ticketloop/cli.py`) has one subcommand per entry point: `tick`, `job`,
`status`, `snapshot`, `validate`, `graph`, `bootstrap`, `build-image` and `prices`.

## The tick

A tick holds the file lock `state/tick.lock`, so two ticks never overlap; a tick started by a
finished job waits for the lock instead of skipping (`ticketloop/tick.py`). A project whose
registry entry or `project.yaml` does not load is left out, and the tick logs why. For the other
projects the tick:

1. removes the containers of jobs that crashed, so they hold no slot volume;
2. lets the deploy check for new commits on the core's `main` and on each project's integration
   branch (`deploy.step`);
3. builds each project's snapshot: issues, pull requests, checks, statuses and markers from
   GitHub, the live jobs from systemd (`ticketloop/snapshot.py`);
4. runs the workflows on each snapshot (`engine.candidates`), which yields actions without a slot,
   jobs on work under way and jobs on new work;
5. hands the jobs of all projects to the slot pool, which picks those that start;
6. executes every action and launches the picked jobs;
7. starts or discards each project's warm container, writes the live metrics, once an hour
   removes old raw run data (`ticketloop/housekeeping.py`), and at most every ten minutes runs the
   Sentry intake of each project that has one (`ticketloop/sentry_sync.py`,
   [ADR-0014](adr/0014-sentry-issues-become-tickets.md)).

`ticketloop tick --dry-run` runs steps 3 to 5 and prints the result without changing anything.

## Workflows

The workflows in `ticketloop/workflows/` (`tick.md`, `cleanup.md`, `pull-request.md`) are the
specification the tick runs. Each is a Markdown file with one Mermaid flowchart, a table
`| Node | Conditions |` with what each question asks, and a table `| Node | Effect |` with what
each action or job changes on GitHub. `ticketloop/workflow.py` parses a small dialect and rejects
anything else on load:

- `id{"text"}` is a question with one `yes` and one `no` edge;
- `id("text")` is an action or a job;
- `id[["text"]]` is another workflow, run as a step;
- `id(("text"))` is an end: nothing (more) to do on this path;
- `a -. yes .-> b` is an outcome, `a -. nothing to do .-> b` the way on after a workflow step that
  found nothing to do, and `a --> b` the way on after an action.

The drawing fixes the structure: which questions, in which order, and where `yes` and `no` lead.
`ticketloop/rules.py` binds a function to every node id, which gives a question its condition over
the snapshot and an action its effect; the text of a node changes no behaviour.
`ticketloop/engine.py` walks the graph with three fixed rules:

- A question about several items (open pull requests, epics, issues) runs its `yes` path once for
  each matching item, smallest number first, and then continues along `no`.
- An action or a job ends the path of the item it ran for.
- The result is sorted: actions without a slot first (always executed), then priority work (a ticket
  with one of `priority_labels`, or its PR) and jobs on work under way, then jobs on new work. The
  slot pool decides which jobs start.

Every question has a function and a table row, and every function has a node;
`ticketloop/structure.py` checks this in CI, and `tests/ticketloop/test_engine.py` runs every path
of the pull request workflow through the engine. To change what the loop does, change the drawing
and the function behind the node. [flows/README.md](flows/README.md) shows the drawings, coloured
and with their conditions, generated by `ticketloop graph`.

## Jobs

| Job | Item | Does |
| --- | --- | --- |
| `implement-subissue` | sub-issue of an epic | creates the epic branch if it is missing and merges the integration branch into it, implements, runs the gate, pushes, opens a pull request into the epic branch |
| `implement-issue` | issue without an epic | implements and runs the gate, then has Claude Code review and refactor the whole branch and runs the gate again, pushes, opens a pull request into the integration branch |
| `epic-finish` | epic whose sub-issues are all closed | merges the integration branch, has Claude Code review and refactor the epic branch, runs the gate, pushes, opens the epic's pull request |
| `resolve` | pull request with a merge conflict | merges the base into the head, lets the resolver resolve the conflicts, checks that no commit and no conflict marker got lost, runs the gate, pushes |
| `pipeline-error-fix` | pull request with a red check | collects the failed logs and test reports of every red check, sets aside failures that are red on the integration branch too, lets the implementer fix the rest, re-checks locally, pushes |
| `fix-comments` | pull request with open review threads | lets the implementer work off the threads, runs the gate, pushes, replies on every thread it has an answer for, fixed or declined, and resolves it; when every finding was declined, the review runs again on the same head |
| `review` | pull request without a verdict on its head | the read-only reviewer judges the change, knowing the resolved threads and what became of them; the verdict becomes the status `agent-review` and a review whose findings are threads on file and line |
| `pr-describe` | pull request into the integration branch | Claude Code writes the description with the project's `pr` skill |
| `live-review` | pull request into the integration branch | Claude Code with the Playwright MCP starts the app with the project's verify skill and uses it; the verdict becomes the status `live-verification`, the screenshots a comment |
| `sentry-triage` | ticket with `sentry:triage` | the read-only triager sorts a Sentry issue into a defect, which becomes a fix ticket with `agent:ready`, or noise, which is archived in Sentry and its ticket closed ([ADR-0014](adr/0014-sentry-issues-become-tickets.md)) |

A job runs as a transient systemd unit, so the tick never waits for an agent, and systemd answers
whether a job is alive (`ticketloop/jobs.py`). The unit's run-time limit is three times
`limits.agent_timeout_sec`, doubled for the jobs that may run two steps. Two jobs may hand their
container to the step after them when the next tick would start exactly that step: `review` to
`fix-comments`, `pr-describe` to `live-review` (`model.CHAINS`). When a job ends it starts a
follow-up tick. A crashed job sets `needs-human` with the traceback, so no tick restarts it.

### Flows inside a job

A job runs one or two declared flows (`JOB_FLOWS` in `ticketloop/jobflows.py`). A flow is a set of
named steps with transitions on each step's outcome; the executor in `ticketloop/flow.py` runs it
on the host. A step does one of three things:

- runs a runner primitive in the container (`BOX`), as a `docker exec` whose input and output are
  JSON files under `/job/steps/` (`ticketloop/segment.py`);
- runs an agent in the container (`AGENT`, the primitive `agent`);
- makes a decision of the supervisor's own (`HOST`).

Flows nest: `implement`, `review-fix` and `resolve` run the gate as a step, and the gate's end
outcomes are that step's outcomes. Every loop passes a step that names its limit (fixer rounds,
the wall clock), and `ticketloop/structure.py` checks that no loop runs without one. State that one
primitive leaves for the next lives on disk in the container; the job's own state lives in memory
and ends with the job.

## The hard gate

The gate is a fix loop that a job passes before it pushes
([ADR-0006](adr/0006-hard-gate-as-a-fix-loop.md)). The flow is `GATE` in
`ticketloop/jobflows.py`; its passes are in `runner/gate.py` and `runner/checks.py`:

1. Autofix: Prettier and `eslint --fix` on the changed files, committed. Formatting never costs a
   fixer round.
2. Verify: the static checks of every touched app, the tests that the module graph connects to the
   change (once), and the project's further gate checks such as diff coverage.
3. Failed test files run once more without a change; a file that passes now is flaky.
4. The fixer agent gets every finding of the round at once.
5. Re-check: the static checks of the apps involved, the failed test files, the tests related to
   what the fixer changed.

The gate ends green, green with a note when only flaky tests are left, or red when the rounds are
spent, two fixer rounds in a row leave the same findings red, the wall clock runs out, or the
infrastructure fails. It
never runs the complete suite: CI on the pull request is the complete check. The commands behind
the checks come from the project's `project.yaml` on its integration branch. Project scripts come
from the integration branch of the trusted clone (`gate.trusted_paths`), never from the branch
under work.

## Run containers

Every job gets its own container from the project's image, started with the Sysbox runtime
(`ticketloop/sandbox.py`). Sysbox gives the container its own dockerd for the project's Compose
test stacks without `--privileged` and without the host's Docker socket. The container joins the
run network `ticketloop-runs`. That network has no traffic between containers, and its firewall
(`server/ticketloop-runs-firewall.sh`) lets it reach the internet but blocks private ranges, VPN
overlays, link-local addresses and the host.

What the container sees of the host is the supervisor's trusted clone, read-only at `/mirror`. It
gets the model credentials from `run.env` and the opencode login, never a GitHub token; `bootstrap`
fails when `run.env` sets one. Context goes in and results come out over `docker exec`, and the
commits leave as a git bundle that the supervisor imports, adding `Ticketloop-*` trailers to each
commit. A push that touches `.github/workflows/` is refused by GitHub, because the bot token has no
`workflow` scope. Every agent that changes code is therefore told to leave `.github/workflows/`
alone and to write a workflow change it needs into `workflow-change.md` in its job directory
(`runner/tasks.py`, `workflow_rule`). Before a run's commits leave the container, the runner takes
any change to those files out of them all the same (`runner/work.py`, `hold_workflows`); the
supervisor pushes the rest and gives the ticket and its pull request `needs-human` with what the
agent wrote and the held-back diff (`ticketloop/flows.py`, `hand_over_workflows`). A push refused
anyway, for example a merge that brings workflow changes in, gets `needs-human` with the commit.

Starting a container takes minutes (its dockerd, the pnpm store copied onto its volume). The tick
therefore keeps at most one warm container per project with queued or running work, and the next
job adopts it when its fingerprint (image, run arguments, `run.env`) still matches. Each project's
slot keeps one Docker volume as the inner `/var/lib/docker`, so a test stack's images are pulled
once per slot.

## Agents, roles and prompts

Two agent CLIs run inside the container, both headless with JSON output (`runner/agents.py`):

| Role | CLI | Used by |
| --- | --- | --- |
| implementer | opencode | `implement-subissue`, `implement-issue`, `pipeline-error-fix`, `fix-comments` |
| reviewer | opencode, read-only | `review` |
| resolver | opencode | `resolve` |
| fixer | opencode | every gate round |
| branch_reviewer | Claude Code | `implement-issue`, `epic-finish` |
| verifier | Claude Code with the Playwright MCP | `live-review` |
| describer | Claude Code | `pr-describe` |
| triager | Claude Code, read-only | `sentry-triage` |

The opencode roles and their permissions belong to the core (`runner/roles/`): a project picks a
model per role in `project.yaml`, but cannot weaken a role, for example by letting the reviewer
write. Each agent task's prompt is in `runner/prompts/` and holds what the supervisor relies on:
the inputs it hands over, the result it parses and the rules the gate and the statuses depend on;
the ticket contract only names the deliverables (`runner/contracts.py`). How an agent works is the
project's: `project.yaml` `skills` names a skill per task, at any path, for opencode and Claude
Code alike, and every ticket type needs an `implement` and a `review` skill, and `runner/skills.py`
copies it from the integration branch of `/mirror` into the workspace's git directory, so a branch
under work cannot rewrite the instructions it is judged by
([ADR-0012](adr/0012-project-skills-per-task-from-the-integration-branch.md)). The prompts carry no
other project text: commands and conventions come from the project's `AGENTS.md`.

## Strategies

A strategy is a core-defined choice with fixed values that a project selects in `project.yaml`
([ADR-0005](adr/0005-variants-as-core-strategies-one-core-version.md)):

| Strategy | Values | What it switches |
| --- | --- | --- |
| `contract` | `req-ids`, `acceptance-criteria` | the ticket parser and its checks, the inputs of the implementer, the reviewer, the verifier and the describer; how a ticket is built and judged is the project's `implement` and `review` skill |
| `ticket_types` | a subset of `impl`, `fix`, `journey`, `security`, `refactor` | which ticket types are accepted; a ticket's GitHub issue type decides which one it is ([ADR-0015](adr/0015-the-issue-type-says-what-a-ticket-is.md)); `journey` needs `req-ids` and adds the epic's journey specs to the gate; `security` is maintenance work without REQ-IDs and skips specs coverage |
| `merge.sub_pr` | `auto-merge`, `supervisor` | whether GitHub's auto-merge merges a reviewed sub-PR, or the supervisor squash-merges it bound to the reviewed head |
| `gate.checks` | `static`, `related-tests`, `diff-coverage`, `specs-coverage`, `script-checks` | which checks the gate runs |
| `lint.warnings_fail` | `true`, `false` | whether an ESLint warning is a finding or only errors are |

The keys and their defaults are in [project-config.md](project-config.md#projectyaml).

## Several projects on one server

One supervisor process serves every registered project
([ADR-0004](adr/0004-one-process-for-all-projects.md)). The slot pool in `ticketloop/pool.py`
counts slots for the whole server (`TICKETLOOP_SLOTS`); one job holds one slot. Work under way (a
pull request or an epic) goes before new tickets across projects. Between projects with work under
way, the one that has waited longer goes first, and new tickets go round-robin. A model that hits
its quota is paused for every project (`TICKETLOOP_RATE_LIMIT_PAUSE_SEC`), so the next project's
job does not hit the same limit. Every GitHub call runs with the token of the project it concerns.

## Images and deploy

There are two kinds of image (`ticketloop/deploy.py`):

- the base image `ticketloop-runner`, built from `runner/Dockerfile`: Ubuntu 24.04, Docker inside,
  Node 24, opencode, Claude Code, Chromium for the Playwright MCP, and the runner;
- one project image `ticketloop-<project>` per project, built from the project's
  `.ticketloop/Dockerfile` (`FROM ${BASE_IMAGE}`) on a clean export of its integration branch.

Every tick asks whether the core's `main` or a project's integration branch changed what an image
holds. If so, the unit `ticketloop-deploy` builds the stale images under the tag `:next` while ticks
and jobs go on. A core change then holds new jobs of every project; once none is live, the core
checkout moves to the new commit and every staged image becomes current at once. A project change
holds and switches only that project. After moving the checkout, the deploy runs
`uv sync --frozen --no-dev` and `ticketloop bootstrap`, and stops the timer if either fails. A
failed build is not retried for the same commit; the old images keep running. Deploying needs no
human step, because only a human merges into `main` and into a project's integration branch.

## Monitoring and provenance

Observers receive events from the tick, the jobs and the executor (`ticketloop/observe.py`) and
never fail the loop. One writes the job logs, `ticketloop/metrics.py` writes the live state as
Prometheus text files, `ticketloop/tracing.py` sends each job as an OpenTelemetry trace, and
`ticketloop/transcripts.py` writes the agents' transcripts, redacted. A self-hosted Grafana stack
under `server/monitoring/` reads them; the loop never reads anything back
([ADR-0009](adr/0009-monitoring-as-a-side-channel.md)).

Provenance stays on GitHub. Every commit a run brings back carries `Ticketloop-Run`,
`Ticketloop-Job`, `Ticketloop-Agent` and `Ticketloop-Core` trailers, and every pull request
description has a provenance block with one row per job of its ticket or epic
(`ticketloop/provenance.py`).

## Generated pictures

`ticketloop graph` draws the workflows and the flows inside the jobs from the same files the tick
runs (`ticketloop/graph.py`). The core's picture is [flows/README.md](flows/README.md); CI fails
when it is not current. Each project gets the same picture with its own settings in the header, as
`.ticketloop/FLOWS.md` and an interactive `.ticketloop/FLOWS.html`. The supervisor proposes them
through a bot pull request from the branch `ticketloop/flows` whenever the drawing differs from the
files on the integration branch (`ticketloop/picture.py`), and a human merges it.
[flows/example/](flows/example/FLOWS.md) is that picture for the `spec-driven` example, checked by
`tests/ticketloop/test_graph.py`; the Pages workflow publishes its HTML at
<https://dix206.github.io/ticketloop/>.

## Repository layout

```
ticketloop/        the supervisor: tick, snapshot, engine and rules, workflows/ (the drawings),
                   jobs and flows, executor, sandbox, deploy, registry and config, observers, graph
runner/            the runner inside the run container: primitives, gate and checks, agents,
                   prompts/, roles/, the base image's Dockerfile
server/            provisioning, the run network's firewall, the isolation check, systemd units,
                   monitoring/ (the Grafana stack)
examples/          two complete project configurations that together use every strategy value
docs/              this documentation; flows/ is generated
tests/             tests of the supervisor and of the runner
```
