# Project configuration

ticketloop reads four kinds of configuration: the server settings in `/opt/ticketloop/config.env`,
one registry entry per project on the server, the project's `.ticketloop/` directory in its
repository, and the format of the project's issues. This page lists every key with its default and
what it changes, and what a project must provide beyond that. The parsers are the source of truth,
and this page follows them: `ticketloop/config.py`, `ticketloop/registry.py`,
`ticketloop/project.py` and `ticketloop/contract.py`. The steps to put the files in place are in
[setup.md](setup.md).

## Server settings: `config.env`

systemd loads `/opt/ticketloop/config.env` into every unit of the loop. Every variable is optional.

| Variable | Default | Usage |
| --- | --- | --- |
| `TICKETLOOP_ROOT` | `/opt/ticketloop` | Root of the server layout. The systemd units in `server/systemd/` and `server/provision.sh` assume the default. |
| `TICKETLOOP_SLOTS` | `1` | Jobs of all projects together; one job holds one slot. |
| `TICKETLOOP_RUN_NETWORK` | `ticketloop-runs` | Docker network of the run containers; `provision.sh` creates it and writes this line. |
| `TICKETLOOP_RUN_RUNTIME` | `sysbox-runc` | Container runtime of the run containers. |
| `TICKETLOOP_RUN_DNS` | `1.1.1.1 9.9.9.9` | Public resolvers for the run containers, separated by spaces. |
| `TICKETLOOP_RUN_ENV_FILE` | `/opt/ticketloop/run.env` | Model credentials for the run containers. |
| `TICKETLOOP_RUN_OPENCODE_AUTH` | `~/.local/share/opencode/auth.json` | The opencode login, copied into every run container. |
| `TICKETLOOP_PREWARM` | `1` | Keep one run container started ahead per project with work. |
| `TICKETLOOP_AUTO_DEPLOY` | `1` | Follow the core's `main` and each project's integration branch: rebuild the images and switch. |
| `TICKETLOOP_RATE_LIMIT_PAUSE_SEC` | `2700` | How long a model that hit its quota is paused, for every project. |
| `TICKETLOOP_IMAGE_BUILD_ARGS` | empty | `--build-arg`s for the base image, separated by spaces, e.g. `OPENCODE_VERSION=1.2.3`; `runner/Dockerfile` takes `OPENCODE_VERSION` and `CLAUDE_CODE_VERSION`. |
| `TICKETLOOP_FLOWS_PR` | `1` | Propose each project's flow picture (`.ticketloop/FLOWS.md`, `FLOWS.html`) through a bot pull request. |
| `TICKETLOOP_RAW_RETENTION_DAYS` | `14` | Days that run directories, job logs and transcripts stay under `projects/*/`; `0` keeps them. |
| `TICKETLOOP_SLOT_IMAGES_MAX_GB` | `10` | Size of the images in a slot's Docker volume above which the next job start clears them (and the build cache); `0` never. Stopped containers and untagged images always go at a job start. |
| `TICKETLOOP_GRAFANA_URL` | empty | Grafana's address, e.g. `http://100.64.0.10:3000`; the provenance block on each pull request links every job's trace there. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | empty | Send every job as an OpenTelemetry trace, e.g. `http://127.0.0.1:4318`; unset sends none. |

Two more switches are files. The directory `/opt/ticketloop/metrics/`, once it exists, turns on the
live metrics files. `/opt/ticketloop/prices.yaml`, written by `ticketloop prices`, holds the API
prices for the shadow price in Grafana.

## Model credentials: `run.env`

`/opt/ticketloop/run.env` holds the model credentials that every run container gets as its
environment, for example `CLAUDE_CODE_OAUTH_TOKEN=…` from `claude setup-token`. A GitHub
credential in it makes `ticketloop bootstrap` fail, because no GitHub token may reach a container.
A registry entry can name a different file for one project (`run_env_file`).

## Registry entry: `projects.d/<name>.yaml`

One file per project under `/opt/ticketloop/projects.d/`, written by the operator and never part of
a repository. The file name must match `name`.

| Key | Default | Usage |
| --- | --- | --- |
| `name` | required | Lower-case letters, digits and dashes; used in unit, container, image and volume names. |
| `repo` | required | `owner/name` of the project's repository on GitHub. |
| `token_file` | required | File with the project's bot token, mode `0600`. Every `gh` call and `git push` of this project uses it. |
| `git_identity.name` | required | Author name of the commits the loop makes. |
| `git_identity.email` | required | Author e-mail of those commits. |
| `branch` | `develop` | Branch that `.ticketloop/` is read from; the project's integration branch. |
| `enabled` | `true` | `false` pauses the project; its running jobs finish. |
| `evidence_repo` | empty | `owner/name` of a private repository for the live verification's screenshots ([ADR-0008](adr/0008-live-verification-evidence-in-a-private-repo.md)); empty keeps them on the server only. |
| `run_env_file` | `TICKETLOOP_RUN_ENV_FILE` | Model credentials for this project's run containers. |
| `sentry_token_file` | empty | File with the Sentry auth token for the project's [`sentry`](#sentry) section, mode `0600`. Without it the Sentry intake is off. The token stays on the host; no run container sees it. |
| `config_dir` | empty | Read `.ticketloop/` from this directory instead of the integration branch, to try a configuration with `tick --dry-run` before it is merged. Turns off the flow picture pull request. Never for a project that runs for real. |

```yaml
name: shop
repo: example-org/shop
token_file: /opt/ticketloop/secrets/shop.token
git_identity: {name: shop-bot, email: shop-bot@users.noreply.github.com}
branch: develop
evidence_repo: example-org/shop-agent-evidence
```

## The `.ticketloop/` directory

The directory lives in the project's repository and is read from the integration branch of the
supervisor's clone, never from a branch under work.

| File | Written by | Content |
| --- | --- | --- |
| `project.yaml` | the project | What the loop does in this project; see below. |
| `Dockerfile` | the project | The project's layer on the base image: `ARG BASE_IMAGE=ticketloop-runner:latest`, `FROM ${BASE_IMAGE}`, then the toolchain and a seeded pnpm store (`pnpm fetch --store-dir /opt/pnpm-store`). Build context: a clean export of the integration branch. |
| `FLOWS.md`, `FLOWS.html`, `mermaid.min.js` | the supervisor, through a bot pull request | The project's flow picture; generated. |

[`examples/`](../examples) holds two complete directories: `criteria-driven` (acceptance criteria,
the supervisor merges sub-PRs) and `spec-driven` (REQ-IDs, journey tickets, every gate check).
`ticketloop validate <project dir>` checks a `project.yaml` against the schema of the core it runs
with, on a developer machine as well as in CI.

## `project.yaml`

Schema version 1. Every key except `apps`, `models` and the `implement` and `review` skills has a default. An unknown key is an error,
so a typo never falls back to a default silently, and `validate` reports every problem at once.

### Top level

| Key | Default | Usage |
| --- | --- | --- |
| `schema` | `1` | Schema version. A version newer than the core understands is an error: deploy the core first. |
| `branches.integration` | `develop` | The branch humans merge into and the loop never merges into. |
| `branches.protected` | `[develop, main]` | Branches the agents are told never to commit or push to. |
| `branches.hotfix_bases` | empty | Branches a ticket may name as its base (`- base: main`): urgent fixes in production that must not wait for the next release. The PR goes into that base instead of the integration branch, and after its merge the loop opens a back-merge PR from the base into the integration branch. |
| `contract` | `acceptance-criteria` | Ticket format: `acceptance-criteria` or `req-ids`; see [ticket format](#ticket-format). |
| `contract_doc` | empty | Path of the project's ticket format document; named in the comment on a rejected ticket. |
| `contract_sources` | empty | Globs of the files that write the contract's deliverables down (for `req-ids`, the scenarios by ID). The agent prompts name the files that hold a ticket's deliverables, so no agent searches for them. |
| `ticket_types` | `[impl, fix]` | Accepted ticket types, a subset of `impl`, `fix`, `journey`, `security`, `refactor`; the issue type decides which one a ticket is ([Ticket format](#ticket-format)). `journey` needs `contract: req-ids` and `journeys`; `security` is maintenance work without REQ-IDs, `refactor` a restructuring without a behaviour change, also without REQ-IDs. Under `req-ids` an `impl` ticket without REQ-IDs falls back to its acceptance criteria (technical work the spec does not describe). |
| `priority_labels` | empty | Labels that put a ticket and its pull request before every other PR, epic and issue in the tick, in the same order otherwise. A running job is never interrupted: with every slot busy, the priority item takes the next free slot. A `security` finding is the typical case. |
| `merge.sub_pr` | `auto-merge` | Who merges a reviewed sub-PR into its epic branch: GitHub's auto-merge (`auto-merge`, for rulesets that require `agent-review` on `epic/**`) or the supervisor (`supervisor`, a squash merge bound to the reviewed head). |
| `lint.warnings_fail` | `false` | `true`: an ESLint warning is a finding (pair it with `--max-warnings=0`). `false`: only files with errors are. |
| `script_checks` | empty | Name to script path (from `gate.trusted_paths`); run by the gate check `script-checks`. |

### `adopt`

Pull requests from bots such as Renovate have no ticket. A project can have the loop adopt them: they run the
standalone-PR path (CI fixes, review, description, live verification, `ready-for-merge`) with the differences
listed in [the PR workflow](flows/README.md#handle-pr) and in `ticketloop/workflows/pull-request.md`.

| Key | Default | Usage |
| --- | --- | --- |
| `adopt.authors` | empty | GitHub logins whose PRs into the integration branch the loop adopts, e.g. `renovate[bot]`. Empty turns adoption off. |
| `adopt.rebase_label` | `rebase` | Label set on an adopted PR the loop has not pushed to, instead of resolving a conflict or updating the branch. Renovate's label is `rebase`. |
| `adopt.max_age_days` | `7` | Days after which an adopted PR is closed with a comment; the bot recreates it. `0` never closes one. A PR already at `ready-for-merge` is left to the human. |
| `adopt.live_review` | `true` | `false` skips the live review of an adopted PR: it goes to `ready-for-merge` once CI and the review are green. `skills.live-verify_adopted` is then unused. |

```yaml
adopt:
  authors: ["renovate[bot]"]
  rebase_label: rebase
  max_age_days: 7
```

The bot's `rebase` label must exist in the repository. The loop never merges into an adopted branch before its
own first push: lockfiles are regenerated by the bot, not hand-merged. After the first push it treats conflicts
and a stale base as for its own PRs. Use `skills.review_adopted` and, optionally, `skills.live-verify_adopted`, or
set `adopt.live_review: false` to skip the live review.

### `gate`

| Key | Default | Usage |
| --- | --- | --- |
| `gate.checks` | `[static, related-tests]` | Gate checks, a subset of `static`, `related-tests`, `diff-coverage`, `specs-coverage`, `script-checks`. |
| `gate.rounds` | `4` | Fixer rounds per gate. |
| `gate.timeout_sec` | `7200` | Wall clock of one gate; doubled for a journey ticket. |
| `gate.test_timeout_factor` | `3` | Multiplier for every test timeout inside the container. |
| `gate.services.compose` | empty | Compose file (repository-relative) with the services the tests need. A job whose agent writes code starts them while it prepares, so the agent's own test runs find them; the gate's preflight first removes any container an agent started on one of their names or ports. |
| `gate.services.up` | empty | Services of that file to start; empty starts all. |
| `gate.env` | empty | Environment for the gate's checks and the agents' own test runs. |
| `gate.trusted_paths` | `[scripts]` | Paths taken from the integration branch, not the branch under work, for the checks to run. |
| `gate.diff_coverage_script` | empty | Script for `diff-coverage`; required when that check is on. |
| `gate.specs_coverage_script` | empty | Script for `specs-coverage`; required when that check is on. |

### `apps.<name>`

At least one app. An app name has lower-case letters, digits and dashes. Each app is a directory
with its own `package.json`.

| Key | Default | Usage |
| --- | --- | --- |
| `dir` | `apps/<name>` | Repository-relative directory of the app. |
| `install` | `true` | Run `pnpm install --frozen-lockfile --prefer-offline` in the app's directory. |
| `static` | empty | Check name to command, run in order with bash in the app's directory. A check named `eslint` gets `--format json` and its report becomes findings; one named `typecheck` gets `--pretty false` and its `tsc` output becomes findings; any other check is judged by its exit code. |
| `format` | empty | fnmatch patterns, relative to the app (`*` crosses `/`): files that Prettier formats in the gate's autofix. |
| `lint` | `["*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs"]` | Files eslint looks at in a change: what `eslint --fix` touches in the autofix and what the gate's `eslint` check lints. |
| `autofix_extra` | empty | Commands run after `eslint --fix` touched files, for generated files that are regenerated and not judged. |
| `tests.runner` | required with `tests` | `jest`, `vitest` or `playwright`. |
| `tests.command` | required with `tests` | The test runner as run from the app's directory, e.g. `./node_modules/.bin/vitest`. |
| `tests.args` | empty | Extra arguments for every test run. |
| `tests.env` | empty | Environment for the test runs. |
| `tests.coverage` | `false` | Measure coverage for the gate check `diff-coverage`; requires that check. |
| `tests.before` | empty | Shell command run in the app's directory before the tests, e.g. to free ports. |
| `tests.suites_per_process` | `25` | Jest runs are always split into sequential processes of at most this many test suites, related runs too; Jest only. |
| `tests.shards` | `0` | A fixed number of sequential processes for a Jest run instead; `0` splits by `suites_per_process`; Jest only. |
| `suite_wide.paths` | empty | Paths whose change can reach every test of the app. |
| `suite_wide.names` | `[package.json, pnpm-lock.yaml]` | Top-level file names with the same effect. |
| `suite_wide.tests` | `related` | What the gate runs for such a change: `related` (the tests related to the rest of the change plus `smoke`; CI runs the rest) or `all`. |
| `suite_wide.smoke` | empty | Test files the gate always adds to a suite-wide change. |

### `ci`

The CI fix job reads red checks on a pull request and maps them to apps and scripts with these
keys.

| Key | Default | Usage |
| --- | --- | --- |
| `ci.check_apps` | empty | Case-insensitive substring of a CI check name to app; the first match wins. |
| `ci.check_scripts` | empty | Substring of a CI check name to a script check name or `specs-coverage`. |
| `ci.test_step` | `\btests?\b\|playwright` | Regular expression: a failed step whose name matches is a test step. |
| `ci.ci_only` | `semgrep\|vulnerab\|jscpd\|duplication\|coverage` | Regular expression: checks the container cannot re-run; fixed from their log and judged by the next CI run. |
| `ci.human_checks` | empty | Regular expression, case-insensitive: checks only a human decides, such as a visual diff of the UI. A red one sends the pull request to `needs-human` and is never handed to a fixer; other red checks on the same head still are. |

### `journeys` and `live`

| Key | Default | Usage |
| --- | --- | --- |
| `journeys.app` | empty | App that runs the epic's journey specs; required for the ticket type `journey`. |
| `journeys.glob` | empty | Repository-relative glob of the journey specs; required for `journey`. |
| `live.skip_labels` | empty | Labels of a ticket whose PR skips the live review and goes to `ready-for-merge` once CI and the review are green, e.g. `security` for version bumps the CI and the E2E suite cover. Adopted PRs have `adopt.live_review` for that. |
| `live.ui_paths` | empty | Paths of UI code; the verifier shows every changed file under them with a screenshot or names why there is none. |
| `live.skill` | empty | Deprecated: the verify skill's name under `.claude/skills/`. Use `skills.live-verify`; both together are an error. |

### `skills`

The project's skill for an agent task: how the agent works, in the project's words. The core's
prompt keeps what the supervisor relies on (the result it parses, the rules the gate and the
statuses depend on) and points the agent at the skill. A skill is a repository-relative path,
named and placed as the project likes, whatever agent CLI and model run the task: a directory with
a `SKILL.md` (the agent gets the whole directory, reference files included) or one Markdown file.
A symlink on the path, such as `.claude/skills` → `.agents/skills`, is followed.

The agent reads the skill as it is on the integration branch, copied into the run's workspace
outside the commit, never the copy on the branch under work: a branch cannot rewrite the
instructions it is built, judged or verified by. Commands the skill names still run in the
checkout. A change to a skill therefore takes effect once it is merged.

| Key | Default | Task |
| --- | --- | --- |
| `skills.implement` | required | Implements a ticket (opencode, `implementer`): how to read the ticket, build it and prove it. Also a mapping of ticket type to path. |
| `skills.review` | required | The read-only review of a pull request head (`reviewer`): what a ticket must deliver and what is a finding. Also a mapping of ticket type to path. |
| `skills.review-fix` | none | Works off a pull request's review threads (`implementer`). |
| `skills.resolve` | none | Resolves merge conflicts (`resolver`). |
| `skills.fix` | none | A fixer round of the hard gate (`fixer`). |
| `skills.pr-fix` | none | Fixes red CI checks (`implementer`). |
| `skills.branch-review` | `.claude/skills/branch-review` | The refactoring pass over a whole branch (Claude Code, `branch_reviewer`). |
| `skills.pr-describe` | `.claude/skills/pr` | Writes the pull request description (Claude Code, `describer`). |
| `skills.live-verify` | `.claude/skills/verify` | Starts the app and drives it (Claude Code, `verifier`). |
| `skills.review_adopted` | falls back to `skills.review` | The read-only review of an adopted bot PR (`reviewer`): what to check in a dependency update and in the fixer's commits, e.g. weakened checks, changelogs and install scripts. One path for all adopted authors, or a mapping from `adopt.authors` login to path. |
| `skills.sentry-triage` | required by `sentry` | Sorts a Sentry issue into a defect or noise (Claude Code, `triager`, read only): what counts as noise in this project, and the ticket language. |
| `skills.live-verify_adopted` | falls back to `skills.live-verify` | The smoke flow for the live review of an adopted PR (Claude Code, `verifier`), since there is no ticket to prove. |

`implement` and `review` take either one path for every ticket type or a mapping from ticket type
to path, and every type in `ticket_types` needs one: the core has no instructions of its own for
building or judging a ticket. Its prompts hand over the ticket, the contract's deliverables (REQ-IDs
or acceptance criteria) and the epic's context, and read back the result. The skills say what
proves a deliverable, where a spec is written down, and what a reviewer counts as a finding; keep
the implement and review skill of a type in step, or the review sends back what the implementer
was never asked for. The defaults of the other three are the paths the core required before
`skills` existed. `ticketloop validate` and the supervisor reject a skill that is neither a file nor a
directory with a `SKILL.md`.

```yaml
skills:
  branch-review: .agents/skills/branch-review
  pr-describe: .agents/skills/pr
  live-verify: .agents/skills/verify-shop
  implement:
    impl: .agents/skills/implement-ticket
    fix: .agents/skills/diagnose
    journey: .agents/skills/journey
  review:
    impl: .agents/skills/review-ticket
    fix: .agents/skills/review-ticket
    journey: .agents/skills/journey-review
```

### `models`

Each of the nine agent roles runs under a CLI (`claude` or `opencode`), a model and an effort. An
entry is either a plain string, the model under the role's usual CLI, or a mapping:

```yaml
models:
  implementer: opencode-go/deepseek-v4.1-flash      # shorthand: opencode, this model, default effort
  reviewer:
    agent: claude                                   # claude or opencode
    model: opus
    effort: high                                    # claude: low, medium, high, xhigh, max
  fixer: {agent: opencode, model: opencode-go/gpt-6-luna, effort: minimal}   # opencode: a provider variant
```

| Key | Default | Usage |
| --- | --- | --- |
| `models.<role>.agent` | the role's usual CLI | `claude` or `opencode`. |
| `models.<role>.model` | required in the mapping form | A Claude Code model (`opus`) or an opencode `provider/model`. `ticketloop prices` looks up a price only for names with a provider prefix. |
| `models.<role>.effort` | empty (the CLI's default) | Claude Code `--effort` (`low`, `medium`, `high`, `xhigh`, `max`) or opencode `--variant`, which is provider-specific (`high`, `max`, `minimal`, …) and not checked here. |

| Role | Default | Usage |
| --- | --- | --- |
| `models.implementer` | required, opencode | Implements tickets, CI fixes and review threads. |
| `models.reviewer` | required, opencode | The read-only review of every pull request head. |
| `models.reviewer_adopted` | `models.reviewer` | The review of an adopted bot pull request, e.g. `opus` for supply-chain judgement. As a plain string, a bare model (`opus`) runs on Claude Code with the project's Claude Code token, a name with a provider prefix on opencode. |
| `models.resolver` | required, opencode | Resolves merge conflicts. |
| `models.fixer` | required, opencode | Gets every finding of a gate round. |
| `models.branch_reviewer` | `opus`, claude | Reviews and refactors a whole branch before its pull request. |
| `models.verifier` | `opus`, claude | The live verification in the running app; claude only, because its browser is a Claude Code MCP server. |
| `models.describer` | `opus`, claude | Writes the pull request description. |
| `models.triager` | `opus`, claude | Sorts a Sentry issue into a defect or noise, read only. |
| `models.claude` | `opus` | Deprecated: the default model of the three Claude Code roles when they are not set. |

`models.by_label.<label>.<role>` gives a role another agent for every job of a ticket that carries
that label: its implementation, the CI and review fixes and the review of its pull request, and the
end of an epic whose issue carries it. Each entry is written like `models.<role>`. When a ticket
carries several listed labels, the first label in the file wins. A project gives screen work to a
model that reads the design's images, for example:

```yaml
models:
  implementer: opencode-go/deepseek-v4.1-flash
  fixer: opencode-go/deepseek-v4.1-flash
  by_label:
    ui:
      implementer: {agent: opencode, model: opencode-go/qwen3.7-plus, effort: high}
      fixer: {agent: opencode, model: opencode-go/qwen3.7-plus, effort: high}
```

The core's roles keep their rules whichever CLI runs them. Under opencode they are the role files
in `runner/roles/`. Under Claude Code the same text is the system prompt, the reviewer may only
read, search and use skills, and the resolver may not `git push` or `gh pr merge`.
A model that hits its quota is paused by its name, whichever role and CLI use it.

### `sentry`

The Sentry intake ([ADR-0014](adr/0014-sentry-issues-become-tickets.md)): every unresolved issue of
the named Sentry projects, in every environment, becomes a ticket, and the ticket's outcome goes
back to Sentry. It needs the registry's `sentry_token_file`, `skills.sentry-triage` and the ticket
type `fix`.

| Key | Default | Usage |
| --- | --- | --- |
| `sentry.url` | `https://sentry.io` | The organisation's API host, by its data region, e.g. `https://de.sentry.io`. |
| `sentry.org` | empty | The organisation slug; empty turns the intake off. |
| `sentry.projects` | empty | The Sentry project slugs whose issues come in. |
| `sentry.backlog_per_day` | `10` | Issues first seen more than a day ago (the backlog) that become a ticket per day, most recently seen first. Issues first seen within the last day, regressions and escalations always come in. |
| `sentry.labels` | empty | Labels a ticket the triager finds to be a defect gets besides `agent:ready`, e.g. `bug` for `priority_labels` and `models.by_label`. |

```yaml
sentry:
  url: https://de.sentry.io
  org: example-org
  projects: [shop-web, shop-api]
  labels: [bug]
skills:
  sentry-triage: .agents/skills/sentry-triage
```

The token needs the scopes `event:read`, `event:write` (to resolve and archive), `project:read` and
`org:read`: a Sentry internal integration with these permissions is the usual way.

What happens, at most every ten minutes per project (`ticketloop/sentry_sync.py`):

1. A closed ticket from Sentry carries its outcome over and gets `sentry:synced`: closed as completed
   (its fix merged), the Sentry issue is resolved in the next release; closed as not planned, it is
   archived until it escalates.
2. An unresolved Sentry issue without an open ticket gets one, labelled `sentry` and `sentry:triage`.
   The ticket holds technical data only: the error, the in-app stack frames, counts, release,
   environment, the link; mail addresses, IP addresses and tokens are masked. An unresolved issue
   whose last ticket is synced is a regression (or escalated noise) and gets a new ticket naming the
   old one.
3. The job `sentry-triage` lets the triager read the latest event, without the user, cookies and
   credentials, and the code. A defect becomes a [fix ticket](#ticket-format) with `sentry.labels`
   and `agent:ready`; when in doubt, it is a defect. Noise is archived in Sentry until it escalates
   and its ticket is closed as not planned with `sentry:noise`.
4. In a new week, one `sentry:digest` issue lists the tickets archived as noise the week before.

A noise ticket a human sees differently is reopened with a comment and `sentry:triage`: the
triager reads the comments of people with write access.

### `limits`, `run`, `image` and `monitoring`

| Key | Default | Usage |
| --- | --- | --- |
| `limits.comment_rounds` | `4` | Rounds of working off a pull request's review threads, then `needs-human`. |
| `limits.resolver_attempts` | `2` | Conflict resolutions per pull request, then a restart. |
| `limits.restarts` | `1` | Times a conflicted sub-PR or standalone pull request is discarded and its ticket starts over, then `needs-human`. |
| `limits.check_fix_attempts` | `2` | Fix attempts per red CI check, then `needs-human`. |
| `limits.pr_fix_local_rounds` | `2` | Local fixer rounds one CI fix may spend before it pushes. |
| `limits.infra_retries` | `1` | New containers after an infrastructure failure, without counting a round. |
| `limits.agent_timeout_sec` | `10800` | Time limit of one agent call. A container run gets three times this; a job unit too, doubled for the jobs that may run two steps. |
| `run.memory` | `4g` | Memory limit of a run container. |
| `run.cpus` | `3` | CPU limit of a run container. |
| `run.pids` | `4096` | Process limit of a run container; at least 64. |
| `image.inputs` | `[.ticketloop, ":(glob)**/pnpm-lock.yaml"]` | Git pathspecs: a change under them on the integration branch rebuilds the project image. |
| `image.build_args` | empty | `--build-arg`s for the project image. |
| `monitoring.transcripts` | `true` | Send the agents' transcripts to the monitoring stack; `false` sends times and tokens only. |

Besides the per-key checks, `validate` rejects these combinations: `journey` without `req-ids` or
without `journeys.app` and `journeys.glob`; `diff-coverage` or `specs-coverage` without its script;
`tests.coverage` without `diff-coverage`; `tests.shards` or `tests.suites_per_process` set for a runner other than Jest; and
a `ci.check_apps`, `ci.check_scripts` or `journeys.app` entry that names an unknown app or script.

## Project text in the prompts

The prompts belong to the core (`runner/prompts/`) and carry no text of the project. What an
agent needs to know about the project it finds where a developer would: in `AGENTS.md` and the
app guides it points to (commands, conventions, domain documents), in the code, and in the
project's [skill](#skills) for its task. A `.ticketloop/prompts/` directory is no longer read;
`validate` warns about one.

## Ticket format

An issue is pulled when it has the label `agent:ready`, an issue type the loop knows and a body
that follows the project's contract. A ticket that breaks its contract gets `needs-human` and a
comment with the reason.

**The issue type says what a ticket is** ([ADR-0015](adr/0015-the-issue-type-says-what-a-ticket-is.md);
overview with picture: [Ticket types](ticket-types.md)).
GitHub's issue types belong to the organization; an owner creates them once ([setup](setup.md)).
The body never names the type.

| Issue type    | Ticket type                               | Parent        | Branch, PR into                               |
| ------------- | ----------------------------------------- | ------------- | --------------------------------------------- |
| `Epic`        | none: the container, never pulled         | none          | `epic/<slug>` → integration branch            |
| `Task`        | `impl`; `journey` with the label `journey` | an `Epic`     | `task/<number>-<slug>` → the epic's branch    |
| `Feature`     | `impl`                                    | none          | `feature/<number>-<slug>` → integration branch |
| `Bug`         | `fix`                                     | optional Epic | `fix/<number>-<slug>`, or `task/…` in an epic |
| `Refactor`    | `refactor`                                | optional Epic | `feature/<number>-<slug>`, or `task/…`        |
| `Maintenance` | `security`                                | optional Epic | `fix/<number>-<slug>`, or `task/…`            |

A ticket type the project does not list in `ticket_types` is a contract violation, as is a Task
outside an Epic or a Feature inside one. `## Agent` holds only the data a type needs; a ticket
without such data leaves it out.

`contract: acceptance-criteria`: the ticket lists what must hold. A criterion marked `(live)` is
proven by the live verification.

```markdown
## Acceptance criteria

- [ ] <criterion>
- [ ] (live) <criterion only provable in the running app>

## Agent

- base: main            # optional: an urgent fix for a `branches.hotfix_bases` branch
```

`contract: req-ids`: the ticket names scenarios of the project's specification by ID. `e2e-reqs`
exist for `impl` only: scenarios this ticket implements and the epic's journey ticket proves.

```markdown
## Agent

- reqs: REQ-FOO-001-S1, REQ-FOO-001-S2
- e2e-reqs: REQ-FOO-002-S1
- base: main            # optional: an urgent fix for a `branches.hotfix_bases` branch
```

**A Feature with a prepared branch.** The project's ticket skill may push the spec change of a
small feature to the Feature's branch before the loop takes it, and name it in the ticket:
`- branch: feature/<number>-<slug>` (the ticket's own number). The run builds on that branch
instead of branching off the integration branch; renaming the issue changes nothing. A prepared
branch that does not exist parks the ticket. Such a ticket names no `- base:`.

A `fix`, `security` or `refactor` ticket needs no `reqs`: maintenance work implements no requirement. `security`
is the type for findings and upgrades (a CVE bump, a runtime upgrade) and skips `specs-coverage`
in the gate, like `fix` it gets a `fix/<number>-<slug>` branch when it has no epic. `refactor` is
a restructuring that keeps the behaviour (a design-system cleanup); it skips `specs-coverage` too
and gets a `feature/<number>-<slug>` branch when it has no epic.

A `fix` ticket may describe its defect instead of listing criteria, in both contracts. Its
contract is then the defect itself: the behaviour under `## Observed` no longer occurs, the one under
`## Expected` holds.

```markdown
## Observed

<what happens>

## Expected

<what should happen>

## Steps to reproduce

<optional: what leads there>
```

The implementer of a `fix` ticket writes a diagnosis that names its evidence: `reproduced` (in the
running app, and a test red before the fix), `test` (a test red before the fix) or `suspected`
(neither). The diagnosis goes on the issue as a comment, the reviewer and the verifier read it, and
the pull request names the evidence. A `suspected` fix opens no pull request: its branch is pushed,
the diagnosis and the diff go to a human (`needs-human`). Setting `agent:ready` again releases it:
the next run continues on that branch with the diagnosis and the answers below it, and the pull
request gets the label `bug:unverified`. How a defect is reproduced and proven is the project's
`skills.implement.fix`; [ADR-0013](adr/0013-fix-tickets-name-their-evidence.md) records why.

`- base:` names a branch from `branches.hotfix_bases`; any other base is a contract violation and
the ticket gets `needs-human` with the reason.

An epic is an issue of the type `Epic` with native GitHub sub-issues and is never pulled itself.
Its `## Agent` section names the epic branch as `- branch: epic/<slug>`. With `acceptance-criteria`, the epic's body
holds the product requirements and a `## Live verification` section with the flows to drive at the
epic's end; with `req-ids`, a `## Journeys` section. A ticket waits while it has an open "blocked
by" dependency on GitHub.

The loop names the branches: `task/<number>-<slug>` for a sub-issue, `feature/<number>-<slug>` or
`fix/<number>-<slug>` for an issue without an epic, unless a Feature names its prepared branch. A ticket with `- base:` branches from and opens
its PR into that base; after the merge the loop opens a back-merge PR from the base into the
integration branch on its own branch `backmerge/<base>-<pr>`, so the PR can be updated and its conflicts
resolved without pushing to the protected base.

## What a project provides

Besides `.ticketloop/`, the core relies on these parts of the project's repository and settings.

| Part | Path or setting | What the core expects |
| --- | --- | --- |
| Agent guide | `AGENTS.md` | Every agent follows it and the app guides it points to: the commands to lint, type-check and run single test files, the conventions, where the domain documents are. The prompts carry none of that. |
| Implement skill | `skills.implement`, for every ticket type | How a ticket of the type is read, built and proven (which tests, at what level, annotations such as `// Covers:`). |
| Review skill | `skills.review`, for every ticket type | What a ticket of the type must deliver and what the reviewer counts as a finding, matching the implement skill. |
| PR skill | `skills.pr-describe` | A template for the pull request description; the describer fills it in the template's language. |
| Branch review skill | `skills.branch-review` | A refactoring review of a branch's diff against its base; the branch reviewer fixes its in-scope findings without changing behaviour. |
| Verify skill | `skills.live-verify` | How to start the app's stack from the checkout, reach a scenario's starting state, which screenshots to take, and in what form to propose changes to the skill itself. The verifier drives the app with it through the Playwright MCP. |
| Adopted review skill | `skills.review_adopted` | What to judge in an adopted bot PR: the update itself, the fixer's commits and the dependency's metadata. Optional; without it the ticket review skill runs. |
| Triage skill | `skills.sentry-triage` | With `sentry`: what counts as noise in this project (extensions, bots, network drops it already handles) and in which language the ticket is written. |
| Adopted smoke flow | `skills.live-verify_adopted` | The smoke path the verifier drives on an adopted PR, since there is no ticket to prove. Optional; without it `skills.live-verify` runs. |
| Ticket skill | the project's choice | Writes issues in the [ticket format](#ticket-format); `contract_doc` names its format document. |
| CI test reports | artifacts named `*-test-report` | JSON results of Jest, Vitest or Playwright, which the CI fix job reads. A run without them works, with less precise findings. |
| CI on staging pushes | branches `supervisor-staging/**` | CI ignores pushes there; the supervisor uses them to set `agent-review` before it moves an `epic/**` branch. |
| Status checks | `agent-review`, `live-verification` | Commit statuses the loop sets; rulesets may require them. |
| Test env files | `<app dir>/.env*` in the trusted clone, except `.env.example` | Copied into every run's workspace. Test values only: every agent can read them, and `bootstrap` fails on a value shaped like a real credential. |

`ticketloop bootstrap` creates the labels `agent:ready`, `agent:running`, `needs-human`,
`ready-for-merge` and `bug:unverified` in the repository.
