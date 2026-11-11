# ticketloop

ticketloop turns GitHub issues into reviewed and verified pull requests. A supervisor on your own
Linux server picks up issues labelled `agent:ready` and has coding agents implement them in
isolated containers. Lint, type checks and tests run on the result, a second agent reviews the
pull request, and a third starts the app and uses it through a browser. Every pull request into
the integration branch ends with a human, who decides about the merge. GitHub is the queue and the
only state: ticketloop has no database, no web UI and no inbound port.

One supervisor serves several projects on one server. Each project describes in a `.ticketloop/`
directory of its own repository how its code is installed, checked and tested; the core in this
repository contains no project names.

## How an issue becomes a pull request

1. A human writes an issue in the project's [ticket format](docs/project-config.md#ticket-format)
   and labels it `agent:ready`.
2. Every 5 minutes, and right after every job, the supervisor runs a tick: it reads each project
   from GitHub, decides what happens next and starts jobs as far as the server's slots allow.
3. A job starts a run container from the project's image, checks out a new branch and lets the
   implementer agent work on the issue.
4. The hard gate runs the static checks and the tests related to the change. A fixer agent gets
   every finding at once, the gate checks again, and this repeats until the checks are green or a
   limit is spent.
5. The supervisor pushes the branch and opens the pull request. For an issue without an epic,
   Claude Code first reviews and refactors the whole branch, and the gate runs once more.
6. On the pull request, further jobs resolve merge conflicts, fix red CI checks and work off
   review threads. A read-only reviewer agent judges every new head commit and sets the commit
   status `agent-review`.
7. For a pull request into the integration branch or a hotfix base, an agent writes the description with the
   project's `pr` skill. A verifier agent then starts the app, uses it through a browser and sets
   the status `live-verification`, with screenshots on the pull request.
8. Once CI, review and live verification are green on the head, the pull request gets the label
   `ready-for-merge`, and a human merges it.

A project can also let the loop adopt pull requests from bots such as Renovate
(`adopt.authors` in `project.yaml`). They take the same path from step 6 without a ticket: before the
loop's first push it asks the bot to rebase instead of resolving conflicts, the review and live
verification follow the project's adopted skills, the description is posted as a comment (the bot
owns the body), and an adopted pull request older than `adopt.max_age_days` is closed so the bot
recreates it.

Larger work runs as an epic: an issue whose native GitHub sub-issues are the tickets. Each
sub-issue's pull request goes into the epic branch `epic/<slug>`, and the loop merges it there
after a green review. When every sub-issue is closed, the loop opens the epic's pull request into
the integration branch, which then goes through steps 6 to 8.

An urgent fix can name another base in its ticket (`- base: main`, a branch the project lists under
`branches.hotfix_bases`). Its pull request goes into that base and takes the standalone path; after
a human merges it, the loop opens a back-merge pull request from that base into the integration
branch, so the fix is not lost in the next release.

When a limit is spent or a job cannot go on, the issue or pull request gets the label
`needs-human` and a comment with the reason.

## Flow pictures

The steps above summarize drawings that the tick executes: the workflows in
`ticketloop/workflows/` are Mermaid flowcharts, and the code binds a function to every node
([ADR-0011](docs/adr/0011-workflows-as-drawings-the-tick-runs.md)). `ticketloop graph` renders
the same files as pictures, so the pictures show the loop's behaviour exactly as it runs.

- [docs/flows/README.md](docs/flows/README.md) is the core's picture, rendered by GitHub: a
  legend, the tick, cleanup and pull request workflows with a table of what each question checks,
  and the flow inside every job, including the hard gate.
- Each project gets the same picture with its own settings (contract, merge strategy, gate checks,
  limits) in the header, as `.ticketloop/FLOWS.md` and as the interactive page
  `.ticketloop/FLOWS.html`, which zooms and opens a job's or a workflow's drawing on a click.
  [docs/flows/example/](docs/flows/example/FLOWS.md) holds both for the `spec-driven` example;
  GitHub does not render HTML, so open `FLOWS.html` from a local checkout.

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
and pushes. Everything that executes repository code, the agents included, runs in one Sysbox
container per job. That container has no GitHub token and sits on a network that reaches the
internet but neither the host nor private networks. Commits leave it as a git bundle, which the
supervisor imports into its own clone and pushes. [docs/architecture.md](docs/architecture.md)
describes each part and where it lives in the code.

## Requirements

The server and the accounts:

- A server with Ubuntu 24.04 on x86_64. `server/provision.sh` installs Docker, Sysbox, the
  isolated run network and its firewall. Plan 4-5 GB of memory per slot plus the host; disk I/O
  bounds a run, so an NVMe disk helps.
- Git and the GitHub CLI (`gh`) for the loop's user: the supervisor calls GitHub through `gh`.
- One GitHub bot account per project, with a fine-grained token for the project's repository.
- Model access for the agents: an opencode login for the four opencode roles (implementer,
  reviewer, resolver, fixer) and a Claude Code token for the three Claude Code roles (branch
  review, live verification, PR description).
- For the optional monitoring stack, a private network to the server such as Tailscale: Grafana
  listens on that address only.

The project. The core's checks fit a specific kind of repository today:

- JavaScript or TypeScript apps, each installed with `pnpm install --frozen-lockfile`.
- Tests with Jest, Vitest or Playwright. The gate reads ESLint and `tsc` output as findings and
  judges every other static check by its exit code.
- CI on GitHub Actions: the CI fix job reads the failed logs and the `*-test-report` artifacts of a
  run through `gh run`.
- Skills in the repository, at paths the project names in `project.yaml` (`skills`): how a ticket
  is implemented and reviewed (per ticket type), a PR skill, a branch review skill and a verify
  skill, plus an `AGENTS.md` the agents follow. Every other agent task can get a skill too. [docs/project-config.md](docs/project-config.md#what-a-project-provides)
  lists what each must do.

## Documentation

- [docs/setup.md](docs/setup.md): set up a server and connect the first project.
- [docs/project-config.md](docs/project-config.md): every setting (`project.yaml`, the registry
  entry, `config.env`), the ticket format, and what a project provides.
- [docs/operations.md](docs/operations.md): run the loop day to day, read the labels, remove a
  project, keep the monitoring stack healthy.
- [docs/monitoring-guide.md](docs/monitoring-guide.md): read the Grafana dashboards.
- [docs/architecture.md](docs/architecture.md): how ticketloop works inside, and where each part
  lives in the code.
- [docs/flows/README.md](docs/flows/README.md): the workflows the tick runs and the flows inside
  each job, generated from the code ([flow pictures](#flow-pictures)).
- [docs/adr/](docs/adr/README.md): the architecture decisions and their reasons.
- [docs/glossary.md](docs/glossary.md): the terms as code and docs use them.
- [examples/](examples): two complete project configurations.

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
