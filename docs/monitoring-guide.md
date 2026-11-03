# Reading the Grafana dashboards

A guide for people who open Grafana for the first time: where to look for what, and what the
numbers mean. How the stack is set up is in [setup.md](setup.md#7-set-up-monitoring-optional), what
feeds it and how to keep it healthy in [operations.md](operations.md#monitoring);
the decision behind it is [ADR-0009](adr/0009-monitoring-as-a-side-channel.md). Terms are in the
[glossary](glossary.md).

Monitoring is a side channel: the loop never reads it. If the stack is down, jobs run as before and
GitHub stays the only state.

## Contents

- [Open it](#open-it)
- [Where do I find ...?](#where-do-i-find-)
- [Words you will meet](#words-you-will-meet)
- [ticketloop · Now](#ticketloop--now)
- [ticketloop · History](#ticketloop--history)
- [ticketloop · Job](#ticketloop--job)
- [Alerts](#alerts)
- [Following one slow job, start to finish](#following-one-slow-job-start-to-finish)
- [When a tile shows "No data"](#when-a-tile-shows-no-data)

## Open it

Grafana listens on the server's tailnet address only: `http://<GRAFANA_BIND>:3000` (the address
is in `server/monitoring/.env`). Open it from a device in the tailnet and log in with your personal
account; the admin account is for creating accounts (Administration → Users).

The home page is **ticketloop · Now**. The other two dashboards are in the Dashboards menu, and
**Job** is normally reached by a link from History.

Every dashboard has a time range at the top right and, where it makes sense, filters at the top
left (**Project**, **Job**). They apply to the whole dashboard. The filters accept several
values; "All" is the default.

## Where do I find ...?

| Question | Look at |
| --- | --- |
| Is something running, and what is it doing right now? | Now › Running jobs, What runs now, Job log |
| Is something waiting for me? | Now › Waiting for you |
| Is the loop alive? | Now › Last tick |
| Is a model out of quota? | Now › Paused models; History › Quota |
| Is the server healthy (disk, firewall, isolation)? | Now › Server row |
| How many jobs ran and how did they end? | History › Jobs, Crashed, Results |
| Which kind of job is slow, and which step in it? | History › Duration per job kind → Slowest steps → Gate checks |
| Does the gate need many fixer rounds? | History › Gate fixer rounds per job |
| How many tokens, which model, which role? | History › Tokens by project and role, Tokens by model |
| What would this cost at API prices? | History › Usage at API prices |
| Did an agent try something it must not? | History › Refused and flagged tool calls → Recent jobs → Job › Transcripts |
| What exactly did the agent do in one job? | History › Recent jobs → Job |
| What task was the agent given? | History › Recent jobs → Job › Prompts |

## Words you will meet

| Word | Meaning |
| --- | --- |
| **Job** | One unit of work the loop starts: implement a sub-issue, review a PR, fix CI, finish an epic ... Its kind is the *job kind* (`implement-subissue`, `review`, `pipeline-error-fix`, `fix-comments`, `resolve`, `epic-finish`, ...). The flows are in [flows/README.md](flows/README.md). |
| **Container run** | A job runs inside a run container; the trace shows it as `container <kind>`. |
| **Step** | One stage of a job's flow, written as a path: `implement › gate › verify`. Its **Does** column says who works: `agent` (an AI agent), `box` (a program in the run container) or `host` (the supervisor). |
| **Gate** | The hard gate: after an agent has worked, lint, typecheck and tests run on the change. Red results go to a *fixer* agent, then a re-check; each such loop is a **round**. See [ADR-0006](adr/0006-hard-gate-as-a-fix-loop.md). |
| **Check** | One thing the gate runs for one app: `eslint`, `typecheck`, `knip`, `tests`, `diff-coverage`, a project script. |
| **Role** | The model slot of an agent call (`models:` in `project.yaml`): `implementer`, `fixer`, `reviewer`, `resolver`, and for Claude Code `branch_reviewer`, `verifier`, `describer`. Older data may show the single role `claude` that these replaced. A role is not a job: `implementer` appears in several job kinds. |
| **Tokens** | What models count and bill in. *Input*: new text read. *Output*: text written. *Cache read / write*: earlier context sent again, which an agent does on every turn, so cache read is usually by far the largest number. |
| **Stated cost** | What the agent CLI reports. Claude Code reports list price; opencode subscriptions report 0. |
| **Shadow price** | The tokens priced at today's API list prices (`prices.yaml`). The loop pays subscriptions, so this is a yardstick for comparing jobs, roles and projects, not a bill. |
| **Quota / pause** | When a model hits its subscription limit, the supervisor pauses it for every project until the limit resets. |
| **Refused (denied)** | A permission rule blocked an agent's tool call. |
| **Flagged** | A tool call went for an env file, the process environment or a credential, refused or not. An alert fires. The rules are a tripwire, not a boundary ([ADR-0010](adr/0010-agent-credentials-withheld-tripwire-and-record.md)). |
| **Trace** | The recorded course of one job as nested time bars. |

Medians and p90 are read from time buckets, so they are approximations. A p90 is the duration that
nine of ten runs stay under: it shows the slow cases.

## ticketloop · Now

What is happening on the server at this moment. It refreshes every 10 seconds and shows the last
six hours. Filter: **Project**.

**Top row**

| Tile | What it shows | Reading it |
| --- | --- | --- |
| **Running jobs** | Jobs running now, of the selected projects. | 0 is normal when nothing is ready. |
| **Slots** | Slots held by live jobs, all projects together (`TICKETLOOP_SLOTS`). | Slots are server-wide: with one slot, one job runs at a time across all projects, and the next one waits. |
| **Last tick** | Time since the last supervisor tick finished. | A tick runs every 5 minutes and after every job. Over 15 minutes an alert fires. |
| **Paused models** | Models that hit their quota. | While a model is paused, no project starts a job that needs it. |

**What runs now** is a table of the running jobs: **Project**, **Item** (the issue or PR number),
**Job** (kind), **Current step**, **In step for**, **Running for**, **Run time used** (share of the
job's time limit) and **Log** (its log key). Click a **log key** to show that job's log in
**Job log** below.

**Jobs over time** is a timeline with one row per job and a bar while it runs. It shows overlap
and how long things have been going.

**Waiting for you** lists the open items labelled `needs-human`. Click the number to open it on
GitHub. An item is there because a job gave up and wrote a comment with the reason; clear the
cause and remove the label (and set `agent:ready` to retry).

**Job log** is the live log of the selected job(s): the runner's lines, the agent output and the
supervisor's step lines (`[ticketloop] step implement › gate › verify: timeout (7153s)`). Pick
one job with its log key. For a live tail use Explore → Live.

**Server row**

| Tile | What it shows | Reading it |
| --- | --- | --- |
| **Runs firewall** | `ticketloop-runs-firewall.service`, checked by every tick. | Must be active: without it run containers reach the host and private networks. |
| **Isolation check** | Failed probes of the daily `check-isolation.sh`. | 0. Anything else: stop the loop and run the script. |
| **Isolation checked** | Time since the isolation check last ran. | Should be under a day; an alert fires after two. |
| **Disk /** | Used space on the root filesystem. | An alert fires above 80 %. Above 90 % Loki stops accepting writes (see [No data](#when-a-tile-shows-no-data)). |
| **Raw run data** | Size of run directories, job logs and transcripts on the server. | Deleted after `TICKETLOOP_RAW_RETENTION_DAYS` (14). |
| **Last sweep** | Time since the tick last removed old raw data. | It sweeps at most once an hour. |

## ticketloop · History

What happened over a period. Set the time range first (7 days is a good start). Filters:
**Project** and **Job** (the job kind).

**Top row**

| Tile | What it shows |
| --- | --- |
| **Jobs** | Finished jobs in the range. |
| **Crashed** | Jobs that ended with an exception; each one parked its item for a human. Should be 0 or close to it. |
| **Median job** | Half the jobs took less. Estimated from duration buckets, so approximate. |
| **Time in agents** | Share of step time spent in an agent; the rest is checks and git in the container and the supervisor's own decisions. |

**Jobs over time** shows stacked bars of finished jobs per time bucket, by job kind. A job counts
when it has finished, so the current bucket appears once it ends. Hover for the numbers per kind.

**Results** counts how the jobs ended, using the same text as the PR's provenance block. Numbers
in the text (PR, round, findings) are shown as `N`, so equal outcomes are counted together.
Reading the symbols:

| Symbol | Meaning |
| --- | --- |
| ✅ | Done: gate green, comments addressed, PASS. |
| 🔧 | A fixer round was pushed after red checks. Many of these mean the agent has to correct itself often. |
| ❌ | Red: the review found something, or a verdict failed. |
| 💥 | The job crashed. |
| 🛑 | Needs a human (for example `timeout`). |
| 🙋 | A human must act (for example a push was refused because the change touches workflow files). |
| 📦 / 🔀 / 📝 | A PR was opened / a merge conflict was resolved / a text was written. |

**Duration per job kind** is a table, one row per kind:

| Column | Meaning |
| --- | --- |
| Jobs | How many finished. |
| Median, p90 | Typical and slow duration of the whole job. |
| Ø in agents | Average time per job that agents worked. |
| Ø in the container | Average time per job in clone, install, checks and git. |
| Ø supervisor | Average time per job on the supervisor (GitHub calls, waiting). Usually near 0. |

Compare the two Ø columns: where the larger one is, is where speeding up pays off. Large
*container* time points at the gate (checks and tests), large *agent* time at the work itself.

**Gate fixer rounds per job** shows, for the jobs that run the gate (`implement-subissue`,
`implement-issue`, `fix-comments`, `resolve`), how many fixer rounds each needed. A tall bar at 0
is good. Bars moving right (3, 4, 5 rounds) mean tickets that are too big, vague, or a model that
is too weak.

**Slowest steps** lists the 15 steps with the longest p90, with **Does** (agent, box, host),
**Runs** and **Total time**. p90 tells you how bad one run can be, total time where the hours go.
A step with a high p90 and few runs is an outlier; high in both is a real problem. Names are the
flow's step paths, which are not the job kinds' names (`implement › gate › verify`).

**Gate checks** breaks the gate's time down: one row per check and app (`eslint backend`,
`typecheck backend`, `tests backend`, `diff-coverage backend`, project scripts) with runs, median,
p90 and total time. This is where to see whether lint, typecheck or tests dominate the `verify`
step. It has data for jobs that ran after it was introduced.

**Tokens by project and role** and **Tokens by model**: where the tokens go.
The model table has *Calls*, the four token types, *Stated cost* and *Shadow price*. Look at both
views: the role with the most tokens is not the one that costs the most, because the price depends
on the model.

**Refused and flagged tool calls** shows over time how often agents were refused (`denied`) or
went for credentials (`flagged`), by project; the table next to it names the role and tool
(`implementer`, `bash`). A few refused calls are normal. For a flagged one, find the job and read
its transcript: what exactly the agent tried is only there. Flagged calls also raise an alert.

**Usage at API prices** (a row)

| Tile | Meaning |
| --- | --- |
| **Shadow price** | The range's tokens at API list prices. |
| **Per job** | The same divided by the finished jobs. |
| **Models without a price** | Models that used tokens but have no entry in `prices.yaml`. Should be 0; orange from 1. Fix with `python -m ticketloop prices` on the server or add the price by hand. |
| **Rate-limit pause** | Minutes in the range in which a model was paused for its quota. 0 is good. |
| **Shadow price over time** | Stacked bars per project. |
| **Shadow price by project and role** | Which role in which project the tokens cost most. |

**Quota** tables use fixed windows, whatever the range above says:

- **Tokens per provider**: the last 5 hours, 24 hours and 7 days per provider (`anthropic`,
  `opencode-go`). Compare with your plan's limits (Claude counts 5 hours and a week). All token
  types are summed, so how your plan counts them may differ; treat it as an upper bound.
- **Rate-limit pauses per model**: minutes each model was paused in the last 24 hours and 7 days.
  Empty means no pause.

**Recent jobs** lists the last 50 jobs, one per row, from the traces, with start time, name and
duration; it follows the filters but not the time range. Click a **Trace ID** to open the job in
the Job dashboard.

## ticketloop · Job

One job in detail. Open it from History › Recent jobs. The text field **trace_id** at the top
holds the job's trace id. You can paste another one. The ids from Recent jobs may lack leading zeros; that is fine.

**Job** (the trace). The job as nested time bars:

```
job implement-subissue
└─ container implement
   ├─ prepare
   ├─ implementer            (step)
   │  └─ agent implementer   (one agent call; below it denied / flagged markers)
   └─ gate
      ├─ preflight, autofix
      └─ verify              (below it one bar per check)
```

A bar's length is its duration. Click a bar for its attributes: outcome, model, tokens, and for a
gate check the command, exit code and, for tests, the mode, the number of files, test suites and processes (shards), and why
that run was chosen ("the whole suite: `package.json` can reach every test"). The span detail also
has a link to the job's log for that time. For `verify` it shows the commands that ran with
their time stamps. Use **View** (`v` over the panel) for full height, and the collapse buttons to
fold the agent calls away.

**Agent calls**. One row per agent call of the job: the step that called it, role, model,
input / output / cache tokens, cost as the CLI states it, turns, tool calls and the counts of
denied and flagged calls. Tokens are shown in thousands and millions.
This table searches traces, so a long time range can be refused; the dashboard starts at 89 days.

**Transcripts**. What the agents said and did, in order:

| Line | Meaning |
| --- | --- |
| `implementer  → bash <command>` | A tool call, with the command or file path. |
| indented lines below | The tool's result. |
| `DENIED bash <command>` | A permission rule refused the call. |
| `FLAGGED bash <command>` | The call went for an env file, the environment or a credential. |
| `ERROR ...` | An error. |
| plain lines | Text of the agent. |

**Prompts**. The task each agent call was given, in full, headed `<role>  PROMPT`: the rendered
prompt template with the project's skill for the task and the job's input (ticket, findings, report).
A prompt over 100 KB is cut there. Not shown: the role's own instructions (`runner/roles/`,
versioned with the core, so the `Ticketloop-Core` trailer names them) and the CLI's built-in
system prompt.

Transcripts and prompts were redacted on the server before they were stored (values of
`run.env`, tokens, keys, passwords). A project with `monitoring: {transcripts: false}` has
neither.

Details added later exist only for jobs that ran after they were introduced: the Step column of
Agent calls, the per-check bars below `verify` and the Prompts.

## Alerts

Alerts are files (`server/monitoring/grafana/provisioning/alerting/rules.yaml`) and go out by
e-mail to `ALERT_EMAIL`.

| Alert | Means | First thing to do |
| --- | --- | --- |
| No tick for 15 minutes | The supervisor is not running. | `systemctl --user status ticketloop.timer ticketloop.service`, then the journal. |
| Job near its run-time limit | A job used most of its time; systemd stops it at the limit. | Open the job in History › Recent jobs. |
| Model paused for its quota | A model hit its limit; no job that needs it starts. | Wait for the reset; check History › Quota. |
| Runs firewall inactive | Run containers may reach the host. | Stop the loop and check the unit. |
| Isolation check failed | A probe of the daily isolation check failed. | Run `check-isolation.sh`; keep the loop stopped until all lines say ok. |
| Isolation check has not run for two days | The timer is not running. | `systemctl --user status ticketloop-isolation.timer`. |
| Agent went for credentials | A tool call touched an env file, the environment or a credential. | Read the job's transcript; see [ADR-0010](adr/0010-agent-credentials-withheld-tripwire-and-record.md). |
| Disk above 80 % | The root filesystem is filling. | `docker system df`; run data in `/opt/ticketloop/projects/*/runs` and `logs`. |

## Following one slow job, start to finish

This is how a job that ended with `🛑 needs a human (timeout)` was found, as a model for your own
investigations.

1. **History › Results** shows `🛑 needs a human (timeout)` in the range. **Duration per job kind**
   shows `implement-subissue` with a p90 of about 2.5 hours, and more time in the container than
   in agents.
2. **Slowest steps** names `implement › gate › verify` with a p90 near two hours: the time went
   into the gate's checks, not into the agent. (**Gate checks** now splits this by check.)
3. **Recent jobs**: set **Job** to `implement-subissue`, pick the long one, click its Trace ID.
4. **Job › Job**: the agent worked 49 minutes, then `gate` took 121 minutes, almost all of it in
   `verify`, ending in `timed-out`. The result is `needs a human (timeout)`.
5. **Job log** (or the span's log link) for `verify` shows the checks one after the other: eslint
   about 7 minutes, typecheck, knip and depcruise under half a minute, and then
   `tests backend: all` running until the gate's time was up.
6. **Agent calls** and **Transcripts** show whether the agent did anything odd (7 refused and 2
   flagged calls, all `bash`).

From there the cause was found in the code (a change to an `.env.*.example` file counted as
"can reach every test" and ran the whole suite in one process).

## When a tile shows "No data"

- **Time range.** Metrics need at least one sample in the range; a very short range on a quiet
  server is empty. Widen it.
- **A filter** (Project or Job) with no matching item.
- **The tile is new.** Tiles added later fill from the first job after the deploy.
- **Job log or Transcripts empty.** Loki accepts no writes above 90 % disk and answers
  `Ingester is shutting down`; lines written meanwhile are lost for good. Free disk space first
  (`docker system df`), then restart Loki. Also check that the trace id is the whole id (the
  transcripts match it with or without leading zeros).
- **Agent calls: "exceeded the maximum allowed duration".** Tempo refuses searches over its
  limit (7 days by default, 100 days here). Shorten the range.
- **Gate checks, Step column.** Empty for jobs that ran before they existed.
- **No data at all.** Is the stack up? `docker compose ps` in `server/monitoring`. The loop runs
  without it.
