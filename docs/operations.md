# Operations

Running ticketloop day to day: where things are on the server, the commands, what the labels mean,
removing a project, and keeping the monitoring stack healthy. Setting up a server and a project is
in [setup.md](setup.md), every setting in [project-config.md](project-config.md), and how the parts
work together in [architecture.md](architecture.md).

## What runs where

```
/opt/ticketloop/
  core/                 checkout of this repo, detached at a commit of `main` (deployed by the loop)
  config.env            core settings (TICKETLOOP_*), loaded by every unit
  run.env               model credentials for run containers (never a GitHub token)
  projects.d/<name>.yaml   the registry, one file per project
  secrets/<name>.token     each project's bot token (0600)
  state/  logs/         core state (tick lock, slot pool, model pauses, deploy marker) and build logs
  metrics/              live state as Prometheus text files, only if created
  prices.yaml           API prices for the shadow price, written by `ticketloop prices`
  projects/<name>/
    repo/               trusted clone (fetched and pushed only by the supervisor; read-only /mirror in runs)
    runs/  logs/  state/   job output, job logs, the project's slot lock and bundles
```

- `ticketloop.timer`, a systemd user unit of the loop's user, runs one tick every 5 minutes; every
  job starts one more tick when it ends.
- Each job is a transient unit `ticketloop-job-<project>-<kind>.<item>` (for example
  `ticketloop-job-shop-review.pr42`) and runs its repository work in a Sysbox container
  `ticketloop-<project>-run-<job>`.
- Images: `ticketloop-runner` (the base, from the core) and `ticketloop-<project>` (the project's
  `.ticketloop/Dockerfile` on top).

## Day to day

Run the commands as the loop's user in `/opt/ticketloop/core`, with `.venv/bin/python -m ticketloop`
or `uv run python -m ticketloop`.

| Task | How |
| --- | --- |
| What would happen next | `python -m ticketloop status` (slots, paused models, every project's tickets, pull requests, epics) |
| Pause or resume the loop | `systemctl --user stop ticketloop.timer` / `start`; running jobs finish |
| Pause one project | `enabled: false` in its registry file |
| Follow a job | Grafana "ticketloop · Now" (see [monitoring](#monitoring)), or `projects/<name>/logs/<key>.<run>.log` |
| Where a job is in its flow | `[ticketloop] step implement › gate › fix: changed (42s)` lines in the job's log; every primitive's input and output under `projects/<name>/runs/<key>.<run>/steps/` |
| Running jobs | `systemctl --user list-units 'ticketloop-job-*'`, `docker ps --filter label=ticketloop.job` |
| A job's supervisor output | `journalctl --user -u ticketloop-job-<project>-<kind>.<item>` |
| Deploy | automatic on a merge to the core's `main` or to a project's image inputs; build logs under `logs/` and `projects/<name>/logs/`; a failed build waits for the next commit |
| Record a snapshot | `python -m ticketloop snapshot --project <name> --out <file>` |
| Validate a project file | `python -m ticketloop validate <path>` (also on a developer machine) |
| See the flow | open `.ticketloop/FLOWS.html` in the project (offline), or its Markdown twin `FLOWS.md`; `python -m ticketloop graph --project <name>` (server) or `--config <dir>` (anywhere); the core's picture is [flows/README.md](flows/README.md) |

## Labels

| Label | On | Meaning |
| --- | --- | --- |
| `agent:ready` | issue | In the queue: the loop may pull it. |
| `agent:running` | issue | A run works on it; a comment names the run. Without a live unit, the next tick cleans it up and sets `agent:ready` again. |
| `needs-human` | issue, pull request | A human has to step in: a spent limit, a conflict, a broken ticket contract or a failed run. A comment says why. Remove the label, and for an issue set `agent:ready`, to let the loop go on. |
| `ready-for-merge` | pull request into the integration branch | Pipeline, review and live verification are green on its head; a human decides about the merge. Removed when the head changes. |
| `agent:blocked` | issue | Not created by the loop; an issue that carries it is never pulled. |

Some causes of `needs-human` are not the agent's fault, and the comment names them:

- CI could not run. A red check whose Actions job ended without running a single step (an
  exhausted Actions budget or spending limit, a failed payment, no runner) goes to a human before a
  fix round is counted: without a log, a fixer could only guess. Fix the Actions problem, re-run the
  workflow, remove the label.
- A check was cancelled, or the live verification failed. Both are red checks, but neither is a
  pipeline finding: no fixer runs for them. Re-run the cancelled workflow, or look at the live
  verification's report (a new head runs it again), then remove the label. A quota hit in the live
  verification is not a verdict: the verifier model pauses and the next tick tries again.
- The work needs a workflow change. The loop's token has no workflow permission, so CI, which
  judges the agent, stays out of the agent's reach. The agents leave `.github/workflows/` alone and
  say what they need there; a change they make anyway is taken out of their commits. The rest is
  pushed, and the ticket and its pull request get `needs-human` with the agent's reasoning and the
  diff, if any. Make the workflow change on the branch with your own credentials, then remove the
  label from both. When the run changed nothing but workflow files, no pull request exists yet:
  bring the change in and set `agent:ready` again.
- A push touches workflow files anyway (for example a merge that brings them in). GitHub refuses
  it; the item gets `needs-human`, and the comment names the files and the commit, which stays in
  the trusted clone. A human brings the workflow change in with their own credentials.

## Remove a project

Disable it (`enabled: false`), wait until none of its jobs is live, then delete its registry file,
token and `projects/<name>/`, its images (`docker image rm ticketloop-<name>:latest`) and its slot
volumes (`docker volume ls | grep ticketloop-<name>-run-docker`).

## Monitoring

The Grafana stack shows what runs now across projects, how long jobs and their steps took, every
job as a trace, the job logs, and alerts by e-mail
([ADR-0009](adr/0009-monitoring-as-a-side-channel.md)). The loop never reads from it; with the
stack down, jobs run as before. Setting it up is [step 7 of the setup](setup.md#7-set-up-monitoring-optional),
and [monitoring-guide.md](monitoring-guide.md) explains every dashboard tile.

### Disk

Loki stops accepting writes above 90 % disk usage (it answers 500 "Ingester is shutting down"), so
the job logs and transcripts of that time are lost. Every deploy rebuilds the base image and the
project images (about 17 GB); after a build the deploy unit removes untagged images and build cache
older than 48 hours (`deploy._prune`). The disk alert fires above 95 %. If the disk is full anyway,
run `docker builder prune -f` and `docker image prune -f`, then look for containers and images of an
earlier setup (`docker ps -a`, `docker images`).

Each project's slot keeps a Docker volume (`ticketloop-<project>-run-docker-<n>`) as the run container's
inner `/var/lib/docker`, so test stacks pull their images once. It outlives its containers, so it
grows with every new image version. At every job start the supervisor therefore removes the stopped
containers and untagged images in it, and, above `TICKETLOOP_SLOT_IMAGES_MAX_GB` (10), all unused
images and the build cache too (`sandbox.trim_slot`); the next job pulls what it needs again. The job
log's first lines say what the slot holds (images, containers, volumes, build cache). Volumes of
earlier test stacks are not removed: if their size is the one that grows, delete the slot's volume
while no job runs (`docker volume rm ticketloop-<project>-run-docker-<n>`).

Prometheus keeps 13 months but at most 15 GB (`--storage.tsdb.retention.size`); after changing it,
run `docker compose up -d` in `server/monitoring/`.

### Dashboards and alerts are files

The dashboards and alerts live under `server/monitoring/grafana/`; edits in the Grafana UI are not
kept. After a change on `main`, the deploy updates the checkout; apply it with
`docker compose up -d` (configuration) or `docker compose restart grafana` (dashboards, alerts) in
`server/monitoring/`.

| Alert | Fires when | First look |
| --- | --- | --- |
| No tick for 15 minutes | `tick.prom` older than 15 minutes, or missing | `systemctl --user status ticketloop.timer ticketloop.service` |
| Model paused for its quota | a model hit its quota | nothing, unless it repeats: the plan's limits |
| Runs firewall inactive | `ticketloop-runs-firewall.service` not active | stop the timer, `sudo systemctl status ticketloop-runs-firewall` |
| Isolation check failed / not run for two days | a probe failed / the timer did not run | `bash server/check-isolation.sh`, stop the loop until every line says ok |
| Agent went for credentials | a tool call went for an env file, the process environment or a credential and was not refused ([ADR-0010](adr/0010-agent-credentials-withheld-tripwire-and-record.md)) | the job's transcript: History › Recent jobs › Job |
| Disk above 95 % | root filesystem, for 10 minutes | `docker system df`, `projects/*/runs` and `logs` |

### What feeds it

| Source | Written by | Shown as |
| --- | --- | --- |
| `metrics/job__<project>__<job>.prom` | each job, at its start and every step; removed at its end | running jobs, current step, run time used |
| `metrics/tick.prom` | every tick | slots, model pauses, items in `needs-human`, runs firewall, heartbeat |
| `metrics/isolation.prom` | `check-isolation.sh` (daily via `ticketloop-isolation.timer`) | isolation probes |
| `projects/<name>/logs/*.log` | jobs | job log (Loki labels `project`, `key`; the run as metadata) |
| traces and metrics over OTLP to `127.0.0.1:4318` | each job (`ticketloop/tracing.py`) | traces in Tempo; the collector turns them into duration and count metrics per project, job kind, step, result, gate rounds, role and model; the job's token counters arrive as deltas |
| `projects/<name>/logs/transcripts/*.jsonl` | each job, redacted (`ticketloop/transcripts.py`) | agent transcripts (Loki `source="transcript"`, labels `project`, `role`; trace and span id as metadata) |
| journal of the `ticketloop*` user units | systemd | supervisor output (Loki `source="journal"`) |
| host | Alloy | disk, memory, CPU |

The run measures the time of each gate check (`runner/checks.py`, one entry per check with its kind
and app) and reports it per primitive (`checks.ended`); each check becomes a span below the
`verify`, `recheck` or `autofix` step, and the collector turns them into metrics by
`ticketloop.check` and `ticketloop.app`. A check's span also carries what it ran: the command, the
exit code, and for tests the mode, the number of files, test suites and processes (shards), and why
that run was chosen (for example "the whole suite: package.json can reach every test"); the same
reason is in the job log line of the run. Only names, numbers and these short texts leave the
container, never a check's output. Jobs run before this was deployed have none, so the table fills
from the next job on.

Tokens, stated cost, tool calls and refusals come from the agent CLIs' JSON output inside the run
container (`runner/telemetry.py`). Claude Code states a cost at list price; opencode subscriptions
state 0. The host redacts the transcripts before it writes them (`ticketloop/transcripts.py`):
every value in `run.env`, and anything shaped like a token, a key, a private key or a
`*PASSWORD*=` or `*TOKEN*=` value. A project that should send times and tokens only sets
`monitoring: {transcripts: false}` in its `project.yaml`.

### Shadow price

The loop pays subscriptions; Grafana's History dashboard shows what the tokens would cost at API
list prices, to compare job kinds, roles and projects. The prices are in
`/opt/ticketloop/prices.yaml` (USD per million tokens per token type), written by
`python -m ticketloop prices` from models.dev for every opencode model a project names and every
Anthropic model. Run it again when a project changes its models, or now and then for new prices;
the tile "Models without a price" says when. Models the catalogue does not list can be added to the
file by hand and are kept. The tick writes the prices as metrics and the dashboards multiply at
query time, so the whole history shows today's prices.

### Retention

Prometheus keeps metrics for 13 months, Loki and Tempo keep logs and traces for 90 days. The raw
run data on the server stays for `TICKETLOOP_RAW_RETENTION_DAYS` (14): once an hour the tick removes
run directories, job logs and transcripts under `projects/*/`, and build logs, whose newest file is
older (`ticketloop/housekeeping.py`); "Now › Raw run data" shows what is kept. The provenance on
GitHub (commit trailers and the provenance block in each pull request description) outlives all of
these. The stack's data lives in the Compose project's volumes: `docker compose down` keeps it,
`down -v` deletes it.
