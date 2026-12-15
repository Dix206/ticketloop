# ticketloop

[![CI](https://github.com/Dix206/ticketloop/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Dix206/ticketloop/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Checked with mypy](https://img.shields.io/badge/types-mypy-blue)
![Ruff](https://img.shields.io/badge/lint-ruff-blue)

ticketloop turns GitHub issues into reviewed and verified pull requests. A supervisor on a
self-hosted Linux server picks up issues labelled `agent:ready`, lets coding agents implement them
in isolated containers, checks and reviews the result, and hands a pull request to a human, who
merges it.

- **GitHub is the only state.** Labels, one marker comment per item and commit statuses hold
  everything. No database, no web UI, no inbound port; a restart loses nothing.
- **Agents run untrusted.** Each job runs in its own Sysbox container without a GitHub token and
  without a route to the host or private networks. Only the supervisor pushes.
- **Nothing is pushed red.** A hard gate runs lint, type checks and the tests related to the change,
  and hands every finding to a fixer agent until the checks pass or a limit is spent.
- **Independent checks.** A read-only reviewer agent judges every new commit, and a verifier agent
  starts the app and uses it in a browser. Both report as commit statuses, the verifier with
  screenshots.
- **The workflows are drawings that run.** The tick executes Mermaid flowcharts, so the pictures
  in the docs show the behaviour exactly as it is.
- **One supervisor, many projects.** Each project describes its toolchain in a `.ticketloop/`
  directory of its own repository; the core contains no project names.

## See the loop

The interactive flow picture shows every workflow the tick runs and the steps inside every job.
Click a job to open its flow; zoom with the mouse wheel.

**[Open the interactive flow picture](https://dix206.github.io/ticketloop/)** (the `spec-driven`
example) · [Markdown version](docs/flows/README.md) (rendered by GitHub)

## How an issue becomes a pull request

1. A human writes an issue in the project's [ticket format](docs/project-config.md#ticket-format),
   gives it its [issue type](docs/ticket-types.md) and labels it `agent:ready`.
2. Every 5 minutes, and after every job, the supervisor runs a **tick**: it reads each project from
   GitHub, decides what happens next and starts jobs as far as the server's slots allow.
3. A **job** starts a run container from the project's image, creates a branch and lets the
   implementer agent work on the issue.
4. The **hard gate** runs the static checks and the related tests. A fixer agent gets every
   finding at once; this repeats until the checks are green or a limit is spent.
5. The supervisor pushes the branch and opens the pull request. A standalone ticket first gets a
   review and refactoring of the whole branch, followed by another gate run.
6. On the pull request, further jobs resolve merge conflicts, fix failing CI and work off review
   threads. The reviewer agent sets the status `agent-review` on every new head commit.
7. For a pull request into the integration branch or a hotfix base, an agent writes the
   description, and the verifier agent drives the running app and sets the status
   `live-verification`.
8. Once CI, review and live verification are green, the pull request gets the label
   `ready-for-merge`, and a human merges it.

When a limit is spent or a job cannot go on, the item gets the label `needs-human` and a comment
with the reason.

**Ticket types.** The GitHub issue type says what an issue is: `Epic`, `Task`, `Feature`,
`Bug`, `Refactor` or `Maintenance`. Overview, picture and rules: [Ticket types](docs/ticket-types.md).

**Other paths**

- **Epics:** an issue of the type `Epic` with native sub-issues (`Task`). Each sub-issue's pull request goes into the epic
  branch, where the loop merges it after a green review. Once all are closed, the loop opens the
  epic's pull request into the integration branch (steps 6–8).
- **Hotfixes:** a ticket can name a hotfix base such as `main`. After a human merges the fix, the
  loop opens a back-merge pull request into the integration branch.
- **Defects:** a `Bug` may describe its defect (`## Observed`, `## Expected`). The
  implementer reproduces it and names its evidence; a fix it could not reproduce waits for a human
  on a pushed branch, without a pull request.
- **Sentry:** with a `sentry` section, every unresolved Sentry issue becomes a ticket that a
  read-only triage agent sorts into a defect (a fix ticket for the loop) or noise (archived in
  Sentry). Merged fixes resolve their Sentry issue, and a regression comes back as a new ticket.
- **Bot pull requests:** pull requests from bots such as Renovate can be adopted and go through
  steps 6–8 without a ticket.

## Architecture

```mermaid
flowchart LR
    subgraph GH["GitHub (per project)"]
        I["Issues, labels,<br/>markers, statuses"]
        P["Pull requests,<br/>CI checks"]
    end
    subgraph Host["Server (trusted)"]
        T["Tick<br/>(systemd timer)"]
        R["Registry<br/>projects.d/*.yaml"]
        J["Job<br/>(systemd unit)"]
        C["Trusted clone<br/>per project"]
    end
    subgraph Box["Run container (Sysbox, untrusted)"]
        RU["Runner steps"]
        A["opencode,<br/>Claude Code"]
        S["Inner dockerd<br/>(test stacks)"]
    end
    R --> T
    I --> T
    T -->|"labels, comments, merges"| I
    T -->|"starts"| J
    J -->|"docker exec"| RU --> A
    RU --> S
    C -->|"read-only /mirror"| Box
    J -->|"commits in, push out"| C --> P
    J -->|"comments, statuses"| I
```

The supervisor on the host is the trusted part: it alone holds the GitHub tokens, talks to GitHub
and pushes. Everything that executes repository code, the agents included, runs in the run
container. Commits leave it as a git bundle, which the supervisor imports into its own clone and
pushes. [docs/architecture.md](docs/architecture.md) describes each part and where it lives in the
code; the [ADRs](docs/adr/README.md) record why it is built this way.

## How this repository is developed

ticketloop is built the way it works: with coding agents (Claude Code, opencode) under human
control.

- Since the initial import, every change has landed through a pull request that a human reviews
  and merges.
- CI runs Ruff (lint and format), mypy, the pytest suite, and checks that the generated flow
  pictures match the workflow files.
- Decisions with consequences are written down as [architecture decision records](docs/adr/README.md);
  the [glossary](docs/glossary.md) fixes one term per concept for code, docs and pictures.

## Requirements

**Server and accounts**

- Ubuntu 24.04 on x86_64. `server/provision.sh` installs Docker, Sysbox, the isolated run network
  and its firewall. Plan 4–5 GB of memory per slot plus the host; an NVMe disk helps.
- Git and the GitHub CLI (`gh`) for the loop's user.
- One GitHub bot account per project, with a fine-grained token for the project's repository.
- Model access: an opencode login (implementer, reviewer, resolver, fixer) and a Claude Code token
  (branch review, live verification, PR description).
- Optional monitoring (Grafana, Prometheus, Loki, Tempo) behind a private network such as Tailscale.

**Project**

- JavaScript or TypeScript apps installed with `pnpm install --frozen-lockfile`.
- Tests with Jest, Vitest or Playwright. ESLint and `tsc` output become findings; every other
  static check is judged by its exit code.
- CI on GitHub Actions.
- Skills in the repository for implementing, reviewing, describing and verifying, plus an
  `AGENTS.md`; [docs/project-config.md](docs/project-config.md#what-a-project-provides) lists what
  each must do.

## Documentation

| Document | Content |
| --- | --- |
| [Setup](docs/setup.md) | Set up a server and connect the first project |
| [Ticket types](docs/ticket-types.md) | The issue types, what each is for, how the loop runs it, how to create them |
| [Project configuration](docs/project-config.md) | Every setting, the ticket format, what a project provides |
| [Operations](docs/operations.md) | Day-to-day operation, labels, disk, monitoring stack |
| [Monitoring guide](docs/monitoring-guide.md) | Reading the Grafana dashboards |
| [Architecture](docs/architecture.md) | How ticketloop works inside, and where each part lives in the code |
| [Flows](docs/flows/README.md) | The workflows the tick runs and the flows inside each job, generated from the code |
| [ADRs](docs/adr/README.md) | Architecture decisions and their reasons |
| [Glossary](docs/glossary.md) | Terms as code and docs use them |
| [Examples](examples) | Two complete project configurations |

## Development

Python 3.12 with [uv](https://docs.astral.sh/uv/). CI runs the same commands:

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
uv run python -m ticketloop graph --out docs/flows/README.md   # after changing ticketloop/workflows/
```
