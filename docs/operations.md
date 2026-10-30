# Operations

How to set up a server for ticketloop, register projects and run the loop day to day. The
design behind it: [design.md](design.md); the decisions: [adr/](adr/README.md).

## What runs where

```
/opt/ticketloop/
  core/                 checkout of this repo, detached at a commit of `main` (deployed by the loop)
  config.env            core settings (TICKETLOOP_*), loaded by every unit
  run.env               model credentials for run containers (never a GitHub token)
  projects.d/<name>.yaml   the registry, one file per project
  secrets/<name>.token     each project's bot token (0600)
  state/  logs/         core state (tick lock, slot pool, model pauses, deploy marker) and build logs
  metrics/              live state as Prometheus text files, only if created (section 6)
  projects/<name>/
    repo/               trusted clone (fetched and pushed only by the supervisor; read-only /mirror in runs)
    runs/  logs/  state/   job output, job logs, the project's slot lock and bundles
```

- `ticketloop.timer` (systemd user unit of the loop's user) runs one tick every 5 minutes; every job
  starts one more tick when it ends.
- Each job is a transient unit `ticketloop-job-<project>-<kind>.<target>` and runs its repository
  work in a Sysbox container `ticketloop-<project>-run-<job>`.
- Images: `ticketloop-runner` (base, from the core) and `ticketloop-<project>` (the project's
  `.ticketloop/Dockerfile` on top).

## 1. Prepare the server

Ubuntu 24.04, ideally NVMe (the bottleneck of a run is I/O), 4–5 GB RAM per slot plus the host.
Without nested virtualisation is fine: Sysbox needs none.

1. Create the loop's user (default `agent`), give it SSH access, keep private network access
   (e.g. a VPN) and SSH hardening to your usual setup.
2. As root: `sudo bash server/provision.sh` (from a checkout of this repo). It installs Docker and
   Sysbox, creates the run network `ticketloop-runs` with its firewall, swap, uv, the directory
   layout and enables lingering for the user.
3. As the loop's user (log in again for the docker group): `bash server/check-isolation.sh`.
   Every line must say ok.

## 2. Install the core

As the loop's user:

```bash
git clone <core repo> /opt/ticketloop/core          # a read-only deploy key is enough
cd /opt/ticketloop/core
git checkout --detach origin/main                    # the loop moves a detached checkout only
uv sync --frozen --no-dev
gh auth setup-git                                    # git push over https asks gh, which uses each project's GH_TOKEN
mkdir -p ~/.config/systemd/user
ln -sf /opt/ticketloop/core/server/systemd/ticketloop.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
```

`/opt/ticketloop/config.env` (all optional, defaults in parentheses):

| Variable                           | Meaning                                                              |
| ---------------------------------- | -------------------------------------------------------------------- |
| `TICKETLOOP_SLOTS` (1)             | jobs of all projects together                                        |
| `TICKETLOOP_RUN_NETWORK` (ticketloop-runs) | Docker network of the run containers (provision.sh sets it)  |
| `TICKETLOOP_RUN_RUNTIME` (sysbox-runc) | container runtime                                                |
| `TICKETLOOP_RUN_DNS` (1.1.1.1 9.9.9.9) | public resolvers for runs                                        |
| `TICKETLOOP_RUN_ENV_FILE` (/opt/ticketloop/run.env) | model credentials for the containers               |
| `TICKETLOOP_RUN_OPENCODE_AUTH` (~/.local/share/opencode/auth.json) | opencode login copied into each run  |
| `TICKETLOOP_PREWARM` (1)           | keep one container per project with work started ahead             |
| `TICKETLOOP_RAW_RETENTION_DAYS` (14) | days run directories, job logs and transcripts stay under `projects/*/`; 0: never deleted |
| `TICKETLOOP_GRAFANA_URL` ()        | Grafana in the tailnet, e.g. `http://100.64.0.10:3000`; the PR provenance block links each job's trace there |
| `TICKETLOOP_AUTO_DEPLOY` (1)       | follow `main` and the projects' integration branches                |
| `TICKETLOOP_RATE_LIMIT_PAUSE_SEC` (2700) | pause of a model that hit its quota, for every project        |
| `TICKETLOOP_IMAGE_BUILD_ARGS` ()   | build args of the base image, e.g. `OPENCODE_VERSION=1.2.3`         |
| `TICKETLOOP_FLOWS_PR` (1)          | propose each project's picture (FLOWS.md + FLOWS.html) via a bot PR |
| `OTEL_EXPORTER_OTLP_ENDPOINT` ()   | send every job as a trace, e.g. `http://127.0.0.1:4318` (section 6); unset: no traces |

`/opt/ticketloop/run.env`: the model credentials the agents need, e.g.
`CLAUDE_CODE_OAUTH_TOKEN=…` (from `claude setup-token`). Log in to opencode once
(`opencode auth login`); its auth file is copied into each run. A GitHub variable in `run.env`
makes `bootstrap` fail on purpose.

Every run copies the trusted clone's untracked env files of each app (`projects/<name>/repo/<app
dir>/.env*`, except `.env.example`) into its workspace. Every agent can read them, and a run has
internet access: **test values only**. `bootstrap` fails on a value shaped like a real credential
(ADR-0010).

## 3. Register a project

**In the project repo** (merged into its integration branch): a `.ticketloop/` directory with

- `project.yaml`: apps, checks, strategies, models; see [`examples/`](../examples) and
  `ticketloop validate <repo>` to check it;
- `prompts/<slot>.md` (optional): project rules for the prompts (`test_commands`, `rules`,
  `review_notes`, `seed_rule`, `domain_docs`);
- `Dockerfile`: `ARG BASE_IMAGE=ticketloop-runner:latest` / `FROM ${BASE_IMAGE}`, plus the
  project's toolchain and a seeded pnpm store (`pnpm fetch --store-dir /opt/pnpm-store`).

The project's CI must upload JSON test results as artifacts named `*-test-report` and ignore
pushes to `supervisor-staging/**`. Its skills (ticket writing, `pr`, `branch-review`, the verify
skill named in `live.skill`) stay in the project.

**On GitHub**: a bot account with a fine-grained token for the repo: Contents, Pull requests,
Issues: read and write; Actions: read; Commit statuses: read and write. For an evidence repo,
Contents: write there too. Rulesets are optional; with rulesets that require `agent-review` on
`epic/**`, set `merge.sub_pr: auto-merge`, without them `supervisor`.

**On the server**:

```bash
install -m 600 /dev/stdin /opt/ticketloop/secrets/shop.token <<< "<bot token>"
cat > /opt/ticketloop/projects.d/shop.yaml <<'YAML'
name: shop
repo: example-org/shop
token_file: /opt/ticketloop/secrets/shop.token
git_identity: {name: shop-bot, email: shop-bot@users.noreply.github.com}
evidence_repo: example-org/shop-agent-evidence   # optional
branch: develop                                  # where .ticketloop/ is read from
YAML
cd /opt/ticketloop/core
.venv/bin/python -m ticketloop build-image    # trusted clone, base and project images (later: the loop follows by itself)
.venv/bin/python -m ticketloop bootstrap      # labels, directories, isolation checks per project
.venv/bin/python -m ticketloop tick --dry-run # what the first tick would do
systemctl --user enable --now ticketloop.timer
```

Untracked `.env*` files of an app in the trusted clone (`projects/<name>/repo/<app dir>/`, not
`*.example`) are copied into every run's workspace, as on a developer machine: put the test
values the project's tests or stacks need there once the clone exists (e.g. after `build-image`).
Every agent can read them; never real credentials.

A project that does not load (missing or invalid `project.yaml`, unreadable token) is paused
alone; the tick logs why.

The supervisor keeps the project's picture of the loop current through a PR from the branch
`ticketloop/flows`: `.ticketloop/FLOWS.md` (Markdown) and `.ticketloop/FLOWS.html` (interactive view;
open it locally — Mermaid is next to it as `mermaid.min.js`). Opened after the first tick and after
every core deploy or `.ticketloop/` change that alters the picture, updated in place, closed by
itself once the integration branch is current. It changes only those picture files and gets
`live-verification` set to `success` ("not applicable"), so it passes rulesets that require it; CI
runs on it as on any PR. Merge it when convenient. If the project lints PR titles or commit
messages, its title `docs(ticketloop): update the agent loop's flow pictures` must pass.

To try a configuration before it is merged, point `config_dir` in the registry file at a
directory with `project.yaml` and `prompts/`, and run `tick --dry-run`. Remove `config_dir`
before the project runs for real: the loop must read its configuration from the integration
branch.

## 4. Day to day

| Task                         | How                                                                                    |
| ---------------------------- | -------------------------------------------------------------------------------------- |
| What would happen next       | `python -m ticketloop status` (slots, paused models, every project's tickets, PRs, epics) |
| Pause / resume the loop      | `systemctl --user stop ticketloop.timer` / `start`; running jobs finish                 |
| Pause one project            | `enabled: false` in its registry file                                                   |
| Follow a job                 | Grafana "ticketloop · Now" (section 6), or `projects/<name>/logs/<key>.<run>.log` |
| Where a job is in its flow   | `[ticketloop] step implement › gate › fix: changed (42s)` lines in the job's log; every primitive's input and output under `projects/<name>/runs/<key>.<run>/steps/` |
| Running jobs                 | `systemctl --user list-units 'ticketloop-job-*'`, `docker ps --filter label=ticketloop.job` |
| A job's supervisor output    | `journalctl --user -u ticketloop-job-<project>-<kind>.<target>`                         |
| Deploy                       | automatic: a merge to the core's `main` or a project's image inputs; build log under `logs/` and `projects/<name>/logs/`; a failed build waits for the next commit |
| Record a snapshot            | `python -m ticketloop snapshot --project <name> --out <file>`                          |
| Validate a project file      | `python -m ticketloop validate <path>` (also works on a developer machine)              |
| See the flow                 | open `.ticketloop/FLOWS.html` in the project (offline); Markdown twin is `FLOWS.md`; `python -m ticketloop graph --project <name>` (server) or `--config <dir>` (anywhere); the core's in `docs/flows/README.md` |

What the labels mean on GitHub: `agent:ready` (queue), `agent:running` (a run works on it),
`needs-human` (a human has to step in: a spent limit, a conflict, a broken contract or a failed
run; a comment says why; remove it, and for an issue set `agent:ready`, to let the loop go on),
`ready-for-merge` (on a main PR: pipeline, review and live review are green on its head; a human
decides about the merge). An old `agent:blocked` is treated like `needs-human`. A run that died
(`agent:running` without a live unit) is cleaned up by the next tick.

Two causes of `needs-human` are not the agent's fault, and the comment names them:

- **CI could not run.** A red check whose Actions job ended without running a single step (an exhausted
  Actions budget or spending limit, a failed payment, no runner) goes to a human before a fix round is
  counted: there is no log, so a fixer could only guess. Fix the Actions problem, re-run the workflow,
  remove the label.
- **A push touches workflow files.** The loop's token has no `workflow` scope on purpose: CI is what judges
  the agent, so the agent must not be able to change it. GitHub refuses the push; the target gets
  `needs-human` and the comment names the files and the commit (it stays in the trusted clone). A human
  brings the workflow change in, with their own credentials.

## 5. Remove a project

Disable it (`enabled: false`), wait until none of its jobs is live, then delete its registry file,
token and `projects/<name>/`, and its images (`docker image rm ticketloop-<name>:latest`) and slot
volumes (`docker volume ls | grep ticketloop-<name>-run-docker`).

## 6. Monitoring

A self-hosted Grafana stack shows what runs now across projects, how long jobs and their steps
took, every job as a trace, the job logs, and alerts by e-mail
([ADR-0009](adr/0009-monitoring-as-a-side-channel.md)). The loop never reads from it; with the
stack down, jobs run as before. Grafana, Prometheus, Loki, Tempo, Alloy and the OpenTelemetry
Collector run as Docker Compose project `ticketloop-monitoring` from `server/monitoring/`, about
2.5 GB of memory at most.

**Disk.** Loki stops accepting writes above 90 % disk usage (it answers 500 "Ingester is shutting down"), so the job
logs and transcripts of that time are lost. Every auto-deploy rebuilds the base image and the project images
(about 17 GB); after a build the deploy unit removes untagged images and build cache older than 48 h
(`deploy._prune`). The disk alert fires above 80 %. If the disk is full anyway: `docker builder prune -f`,
`docker image prune -f`, then look for containers and images of an earlier setup (`docker ps -a`, `docker images`).

Dashboards (a guide to what each tile shows and means: [monitoring-guide.md](monitoring-guide.md)):

- **ticketloop · Now**: what runs, waiting items, live log, server.
- **ticketloop · History**: jobs over time, results, duration per job kind split into agent,
  container and supervisor, gate rounds, slowest steps, gate checks (time per lint, typecheck,
  tests, coverage and script check, per app), tokens by project, role and model,
  refused and flagged tool calls, usage at API prices (shadow price in total, per job, over time
  and by project and role), quota (tokens per provider in the last 5 h, 24 h and 7 d; minutes
  each model was paused for its quota), recent jobs.
- **ticketloop · Job**: one job, opened from History › Recent jobs: its trace (job › container
  run › step › agent call › refused tool call, each with its time, outcome and, for an agent call,
  model and tokens), its agent calls as a table, and the agents' transcripts.

The gate checks' times are measured by the run (`runner/checks.py`, one entry per check with its
kind and app), reported per primitive (`checks.ended`) and drawn as one span each below the
`verify`, `recheck` or `autofix` step; the collector turns them into metrics by `ticketloop.check`
and `ticketloop.app`. A check's span also carries what it ran (command, exit code, for tests the mode,
number of files, test suites, processes (shards) and why that run was chosen, e.g. "the whole suite: package.json can reach
every test"); the same reason is in the job log line of the run. Only names, numbers and these short
texts leave the container, never a check's output. Jobs run
before this was deployed have none, so the table fills from the next job on.

Tokens, stated cost, tool calls and refusals come from the agent CLIs' JSON output inside the run
container (`runner/telemetry.py`) and are marked as reported by the run. Claude Code states a cost
at list price; opencode subscriptions state 0. The transcripts are redacted on the host before
they are written (`ticketloop/transcripts.py`): every value in `run.env`, and anything shaped
like a token, a key, a private key or a `*PASSWORD*=`/`*TOKEN*=` value. A project that should
send times and tokens only sets `monitoring: {transcripts: false}` in its `project.yaml`.

**What feeds it**

| Source                                  | Written by                                   | Shown as                                    |
| --------------------------------------- | -------------------------------------------- | ------------------------------------------- |
| `metrics/job__<project>__<job>.prom`    | each job, at its start and every step; removed at its end | running jobs, current step, run time used |
| `metrics/tick.prom`                     | every tick                                   | slots, model pauses, items in `needs-human`, runs firewall, heartbeat |
| `metrics/isolation.prom`                | `check-isolation.sh` (daily via `ticketloop-isolation.timer`) | isolation probes                |
| `projects/<name>/logs/*.log`            | jobs                                         | job log (Loki labels `project`, `key`; the run as metadata) |
| traces and metrics over OTLP to `127.0.0.1:4318` | each job (`ticketloop/tracing.py`)  | traces in Tempo; the collector turns them into duration and count metrics per project, job kind, step, result, gate rounds, role and model; the job's token counters arrive as deltas |
| `projects/<name>/logs/transcripts/*.jsonl` | each job, redacted (`ticketloop/transcripts.py`) | agent transcripts (Loki `source="transcript"`, labels `project`, `role`; trace and span id as metadata) |
| journal of the `ticketloop*` user units | systemd                                      | supervisor output (Loki `source="journal"`) |
| host                                    | Alloy                                        | disk, memory, CPU                           |

**Set up** (as the loop's user, once):

```bash
mkdir -p /opt/ticketloop/metrics        # turns the loop's text files on
cd /opt/ticketloop/core/server/monitoring
cp .env.example .env && chmod 600 .env  # GRAFANA_BIND = `tailscale ip -4`, admin password, SMTP, ALERT_EMAIL
docker compose up -d
echo 'OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318' >> /opt/ticketloop/config.env   # jobs send traces
echo "TICKETLOOP_GRAFANA_URL=http://$(tailscale ip -4):3000" >> /opt/ticketloop/config.env   # trace links in PRs
cd /opt/ticketloop/core && .venv/bin/python -m ticketloop prices   # price table for the shadow price
ln -sf /opt/ticketloop/core/server/systemd/ticketloop-isolation.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now ticketloop-isolation.timer
systemctl --user start ticketloop-isolation.service   # first result now instead of tomorrow
```

Open `http://<GRAFANA_BIND>:3000` from a device in the tailnet, log in as admin, create one
personal account per person (Administration → Users) and use those. Only Grafana listens, and
only on `GRAFANA_BIND`: a port Docker publishes on `0.0.0.0` bypasses UFW, so never leave it
unset on the server (the default is `127.0.0.1`). The collector listens on `127.0.0.1:4318` only:
the loop's processes on the host reach it, run containers do not. The alloy container reads the host read-only
(`/`, `/proc`, `/sys`, the journal, `metrics/`, `projects/`).

**Dashboards and alerts are files** under `server/monitoring/grafana/`; edits in the UI are not
kept. After a change on `main` the deploy updates the checkout; apply it with
`docker compose up -d` (configuration) or `docker compose restart grafana` (dashboards, alerts).

| Alert                               | Fires when                                     | First look                                         |
| ----------------------------------- | ---------------------------------------------- | -------------------------------------------------- |
| No tick for 15 minutes              | `tick.prom` older than 15 minutes, or missing  | `systemctl --user status ticketloop.timer ticketloop.service` |
| Job near its run-time limit         | a job used more than 90 % of `RuntimeMaxSec`   | its log; systemd stops it at the limit             |
| Model paused for its quota          | a model hit its quota                          | nothing, unless it repeats: the plan's limits      |
| Runs firewall inactive              | `ticketloop-runs-firewall.service` not active  | stop the timer, `sudo systemctl status ticketloop-runs-firewall` |
| Isolation check failed / not run for two days | a probe failed / the timer did not run | `bash server/check-isolation.sh`, stop the loop until every line says ok |
| Agent went for credentials          | a tool call went for an env file, the process environment or a credential (ADR-0010) | the job's transcript: History › Recent jobs › Job |
| Disk above 80 %                     | root filesystem, for 10 minutes                | `docker system df`, `projects/*/runs` and `logs`   |

**Provenance stays on GitHub.** Every commit a run brings back carries `Ticketloop-Run`,
`Ticketloop-Job`, `Ticketloop-Agent` (role and model) and `Ticketloop-Core` trailers, written by the
host on import. Each PR description has a provenance block with one row per job of its ticket or
epic (run, agents and models, tokens, duration, result, a link to the trace); it outlives the 90
days of the stack. It replaced the timeline comment; Grafana's "Now" replaced the herdr job mirror.

**Shadow price.** The loop pays subscriptions; History shows what the tokens would cost at API
list prices, to compare job kinds, roles and projects. The prices are in `/opt/ticketloop/prices.yaml`
(USD per million tokens per token type), written by `python -m ticketloop prices` from models.dev
for every opencode model a project names and every Anthropic model. Run it again when a project
changes its models, or now and then for new prices; the tile "Models without a price" says when.
Models the catalogue does not list can be added to the file by hand and are kept. The tick writes
the prices as metrics and the dashboards multiply at query time, so the whole history shows
today's prices.

**Retention:** metrics 13 months (Prometheus), logs and traces 90 days (Loki, Tempo), raw run data
on the server 14 days (`TICKETLOOP_RAW_RETENTION_DAYS`): once an hour the tick removes run
directories, job logs and transcripts under `projects/*/` and build logs whose newest file is
older (`ticketloop/housekeeping.py`); "Now › Raw run data" shows what is kept. The data lives in the
compose project's volumes; `docker compose down` keeps it, `down -v` deletes it.
