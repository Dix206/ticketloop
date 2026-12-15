# Set up a server

This guide takes a fresh Ubuntu 24.04 server to a loop that works on the issues of a first project.
Every step says which user runs it. The keys named here are listed in
[project-config.md](project-config.md); running the loop afterwards is in
[operations.md](operations.md).

## Before you start

- A server with Ubuntu 24.04 on x86_64. Plan 4-5 GB of memory per slot plus the host; disk I/O
  bounds a run, so an NVMe disk helps. Sysbox needs no nested virtualisation.
- A user for the loop (default `agent`) with SSH access. Private network access (for example a VPN
  such as Tailscale) and SSH hardening follow your usual setup.
- Git and the GitHub CLI (`gh`) for that user. `provision.sh` installs neither.
- Model access: a Claude Code subscription (its token is created with `claude setup-token` on any
  machine with Claude Code) and an opencode account.
- A project that fits the core's checks (see [Requirements](../README.md#requirements)), and a
  GitHub account you can use as its bot.

## 1. Prepare the server

1. As root, from a checkout of this repository:

   ```bash
   sudo bash server/provision.sh
   ```

   The script installs Docker and Sysbox, creates the run network `ticketloop-runs` with its
   firewall, swap and uv, creates the directory layout under `/opt/ticketloop` and enables
   lingering for the loop's user. It is idempotent. Its settings are environment variables listed
   at the top of the script; set `LOOP_USER` for a user other than `agent`, and `SYSBOX_SHA256` to
   have the Sysbox package checked (without it the script prints the hash to compare with the
   release page).

2. Log in again as the loop's user, so the `docker` group applies, and probe the isolation:

   ```bash
   bash server/check-isolation.sh
   ```

   Every line must say `ok`: the run network reaches the internet but not the host, private ranges
   or the VPN overlay.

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

Then put the credentials and settings in place:

1. `/opt/ticketloop/run.env` (created empty by `provision.sh`): the model credentials for the run
   containers, for example `CLAUDE_CODE_OAUTH_TOKEN=…` from `claude setup-token`. Never a GitHub
   token: `bootstrap` fails on one.
2. Log in to opencode once as the loop's user (`opencode auth login`). The login file
   `~/.local/share/opencode/auth.json` is copied into every run. The opencode CLI is not part of
   `provision.sh`; the run images bring their own.
3. `/opt/ticketloop/config.env` (created by `provision.sh` with `TICKETLOOP_RUN_NETWORK`): set
   `TICKETLOOP_SLOTS` to the number of parallel jobs the server's memory allows. Every other
   variable has a default ([server settings](project-config.md#server-settings-configenv)).

## 3. Prepare the project repository

These changes go into the project's integration branch, the branch the loop reads its
configuration from.

1. Add `.ticketloop/project.yaml`. Start from the example in [`examples/`](../examples) that is
   closer to the project, and adjust the apps, checks and models
   ([`project.yaml` reference](project-config.md#projectyaml)). Check it on a developer machine:

   ```bash
   uv run python -m ticketloop validate <path to the project>
   ```

2. Add `.ticketloop/Dockerfile` with `ARG BASE_IMAGE=ticketloop-runner:latest` and
   `FROM ${BASE_IMAGE}`, the project's toolchain, and a seeded pnpm store
   (`pnpm fetch --store-dir /opt/pnpm-store` for every app's lockfile). The examples show both
   variants.
3. Provide `AGENTS.md` (with the commands to run single test files), the skills and their
   `skills` entries in `project.yaml` (implement and review per ticket type, PR, branch review,
   verify), and the CI behaviour the core relies on: `*-test-report` artifacts and no CI on `supervisor-staging/**`
   ([what a project provides](project-config.md#what-a-project-provides)).
4. Decide how tickets get written in the [ticket format](project-config.md#ticket-format), usually
   by a skill of the project, and point `contract_doc` at the format document.
5. **Create the issue types (by hand, once per organization).** The issue type says what a ticket
   is ([ADR-0015](adr/0015-the-issue-type-says-what-a-ticket-is.md)). Issue types belong to the
   GitHub organization, and only an organization owner can create them; the bot's token cannot,
   and the loop never tries. In the organization: **Settings → Planning → Issue types →
   Create new type** (`https://github.com/organizations/<org>/settings/issue-types`). Names exactly
   as written, description and colour as you like:

   | Name          | What it is                                                         |
   | ------------- | ------------------------------------------------------------------ |
   | `Epic`        | A large feature: the container of its tasks, never implemented itself |
   | `Task`        | A sub-issue of an epic (with the label `journey`: the journey ticket) |
   | `Feature`     | A small feature in one ticket, its spec change prepared on its branch |
   | `Bug`         | A defect, reported by a person or from Sentry                       |
   | `Refactor`    | A restructuring that keeps the behaviour                            |
   | `Maintenance` | An upgrade, maintenance work or a security finding                  |

   GitHub ships `Task`, `Bug` and `Feature`; usually only the other three are missing. `bootstrap`
   fails and names the missing ones until they exist. A repository that used the loop before the
   issue types (with `- type:` and `- epic:` in its tickets) migrates once:
   `uv run python -m ticketloop migrate-issue-types --repo <owner/name>` shows what would change,
   `--apply` changes it.

## 4. Create the bot account and token

Create a GitHub account for the project's bot and give it access to the repository. Create a
fine-grained token for that repository with:

- Contents, Pull requests, Issues: read and write;
- Commit statuses: read and write;
- Actions: read;
- with an evidence repository: Contents read and write there too.

Leave the Workflows permission off. CI judges the agents' work, so the loop's token must not be
able to change CI. The agents are told to leave the workflows alone; a workflow change a ticket
needs goes to a human with the agent's reasoning, and the rest of the work is pushed without it.

Rulesets on the repository are optional. With a ruleset that requires `agent-review` on `epic/**`,
set `merge.sub_pr: auto-merge` in `project.yaml`; without one, set `supervisor`.

## 5. Register the project on the server

As the loop's user, store the token, write the registry entry
([keys](project-config.md#registry-entry-projectsdnameyaml)) and build the images:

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
.venv/bin/python -m ticketloop build-image    # trusted clone, base and project images
```

`build-image` creates the trusted clone under `/opt/ticketloop/projects/shop/repo/`. If the
project's tests or stacks need untracked env files (`<app dir>/.env*`, not `.env.example`), put
them into that clone now, as on a developer machine. Every run copies them into its workspace and
every agent can read them: test values only.

For the Sentry intake (optional, [`sentry`](project-config.md#sentry)), create an internal
integration in the Sentry organisation with the permissions Issue & Event *Read & Write*, Project
*Read* and Organization *Read*, store its token next to the bot token and name it in the entry:

```bash
install -m 600 /dev/stdin /opt/ticketloop/secrets/shop-sentry.token <<< "<sentry token>"
echo "sentry_token_file: /opt/ticketloop/secrets/shop-sentry.token" >> /opt/ticketloop/projects.d/shop.yaml
```

Then check the setup and look at what the first tick would do:

```bash
.venv/bin/python -m ticketloop bootstrap      # labels, directories, isolation checks per project
.venv/bin/python -m ticketloop tick --dry-run # what the first tick would do
```

`bootstrap` prints, per project, the labels it created and `run containers ok (…)`. It exits with
an error when an isolation check fails, when `run.env` holds a GitHub variable, or when an env file
holds a value shaped like a real credential. A project whose registry entry or `project.yaml` does
not load is reported and left out; the other projects are unaffected.

Start the loop:

```bash
systemctl --user enable --now ticketloop.timer
```

From now on, images follow the core's `main` and the project's integration branch by themselves.

## 6. Hand the loop its first ticket

1. Write an issue in the project's ticket format and label it `agent:ready`.
2. `.venv/bin/python -m ticketloop status` lists it under the project. The next tick starts
   `implement-issue` (or `implement-subissue` for a sub-issue of an epic), replaces `agent:ready`
   with `agent:running` and comments the run id on the issue.
3. Follow the job with `journalctl --user -u ticketloop-job-shop-implement-issue.issue<number>` or
   its log under `/opt/ticketloop/projects/shop/logs/`. [operations.md](operations.md#day-to-day) lists the other
   commands.

After the first tick, the supervisor also opens a pull request from the branch `ticketloop/flows`
that adds the project's flow picture (`.ticketloop/FLOWS.md`, `FLOWS.html`, `mermaid.min.js`). It
changes only those files and gets `live-verification` set to `success`, so it passes rulesets that
require it. Merge it when convenient. If the project lints pull request titles or commit messages,
its title `docs(ticketloop): update the agent loop's flow pictures` must pass.

## 7. Set up monitoring (optional)

The monitoring stack (Grafana, Prometheus, Loki, Tempo, Alloy and an OpenTelemetry Collector) runs
as the Docker Compose project `ticketloop-monitoring` from `server/monitoring/` and needs about
2.5 GB of memory at most. The loop never reads from it
([ADR-0009](adr/0009-monitoring-as-a-side-channel.md)). As the loop's user:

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

Set `GRAFANA_BIND` to the server's private network address and never leave it unset: a port that
Docker publishes on `0.0.0.0` bypasses UFW, and the default is `127.0.0.1`. Only Grafana listens on
that address; the collector listens on `127.0.0.1:4318`, which the loop's processes reach and the
run containers do not.

Open `http://<GRAFANA_BIND>:3000` from a device in the private network, log in as admin and create
one personal account per person (Administration → Users). [monitoring-guide.md](monitoring-guide.md)
explains the dashboards.

## Try a configuration before it is merged

To see what the loop would do with a configuration that is not on the integration branch yet,
point `config_dir` in the registry entry at a directory with `project.yaml`, and run
`.venv/bin/python -m ticketloop tick --dry-run`. Remove `config_dir` before the project runs for
real: the loop must read its configuration from the integration branch.
