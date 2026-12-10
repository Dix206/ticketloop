"""What the loop does in one project: `.ticketloop/project.yaml`, parsed and checked.

The file lives in the project repo and is read from the integration branch of the trusted
clone, never from a branch under work. Every field except `apps` and `models` has a default;
an unknown key is an error, so a typo does not silently fall back to a default.

Schema version 1. A later version keeps reading version 1 (with a warning) until every
project has moved; see docs/adr/0005.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

SCHEMA = 1
CONTRACTS = ("req-ids", "acceptance-criteria")
TICKET_TYPES = ("impl", "fix", "journey", "security", "refactor")
SUB_PR_MERGES = ("auto-merge", "supervisor")
GATE_CHECKS = ("static", "related-tests", "diff-coverage", "specs-coverage", "script-checks")
TEST_RUNNERS = ("jest", "vitest", "playwright")
AGENTS = ("claude", "opencode")
# The levels `claude --effort` takes. opencode's `--variant` is provider-specific (high, max, minimal, …), so it is not checked here.
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The agent tasks (runner/tasks.py), each with its own core prompt; the keys of `skills`.
TASKS = ("implement", "review", "review-fix", "resolve", "branch-review", "pr-fix", "fix", "live-verify", "pr-describe", "sentry-triage")
# Skills only adopted PRs use: `review_adopted` (one path, or per bot author) and `live-verify_adopted` (the smoke flow).
ADOPT_SKILLS = ("review_adopted", "live-verify_adopted")
# Tasks whose skill may differ per ticket type (`skills.<task>.<type>`). The core has no instructions of its own
# for them: how a ticket is built and judged is the project's, so every ticket type needs a skill for both.
TYPED_SKILL_TASKS = ("implement", "review")
# The skills a project had to provide at fixed paths before `skills` existed; still the default.
LEGACY_SKILLS = {
    "branch-review": ".claude/skills/branch-review",
    "pr-describe": ".claude/skills/pr",
    "live-verify": ".claude/skills/verify",
}
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class ConfigError(ValueError):
    """Every problem of a configuration at once, one per line."""

    def __init__(self, source: str, problems: list[str]) -> None:
        super().__init__(f"{source}:\n" + "\n".join(f"  - {problem}" for problem in problems))
        self.source = source
        self.problems = problems


@dataclass(frozen=True)
class TestSpec:
    runner: str
    # The test runner's executable as run from the app directory, e.g. `./node_modules/.bin/vitest`.
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    # Measured for diff coverage (gate check `diff-coverage`).
    coverage: bool = False
    # A shell command run in the app directory before the tests (e.g. free the ports a web server needs).
    before: str = ""
    # A jest run is always split into sequential processes, so the memory one process piles up over hundreds of
    # files is given back: this many test files per process ...
    suites_per_process: int = 25
    # ... or, when set (not 0), exactly this many processes whatever the number of files.
    shards: int = 0


@dataclass(frozen=True)
class AppSpec:
    name: str
    # Repo-relative directory of the app's package.
    dir: str
    # check name → command, in the order they run; run with bash from the app directory.
    static: tuple[tuple[str, str], ...] = ()
    # fnmatch patterns relative to the app directory (`*` crosses `/`): files prettier formats.
    format: tuple[str, ...] = ()
    # ... and files `eslint --fix` touches.
    lint: tuple[str, ...] = ("*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs")
    # Shell commands run in the app directory after `eslint --fix` touched files (regenerated, not judged).
    autofix_extra: tuple[str, ...] = ()
    install: bool = True
    tests: TestSpec | None = None
    # A change under these paths or to these top-level names can reach every test of the app.
    suite_wide_paths: tuple[str, ...] = ()
    suite_wide_names: tuple[str, ...] = ("package.json", "pnpm-lock.yaml")
    # What the gate runs for such a change: `related` (the tests reachable from the rest of the change, plus
    # `suite_wide_smoke`; CI on the PR runs the rest) or `all` (the complete suite).
    suite_wide_tests: str = "related"
    # Test files (relative to the app) the gate always adds to a suite-wide change.
    suite_wide_smoke: tuple[str, ...] = ()


@dataclass(frozen=True)
class GateSpec:
    checks: tuple[str, ...] = ("static", "related-tests")
    rounds: int = 4
    timeout_sec: int = 2 * 3600
    test_timeout_factor: int = 3
    # Compose file (repo-relative) the tests need running, and which of its services (empty: all).
    services_compose: str = ""
    services_up: tuple[str, ...] = ()
    # Environment for the gate's checks and the agents' own test runs.
    env: Mapping[str, str] = field(default_factory=dict)
    # Paths taken from the integration branch (not the branch under work) for the checks to run.
    trusted_paths: tuple[str, ...] = ("scripts",)
    diff_coverage_script: str = ""
    specs_coverage_script: str = ""


@dataclass(frozen=True)
class CiSpec:
    # Case-insensitive substrings of CI check names → app, first match wins.
    check_apps: tuple[tuple[str, str], ...] = ()
    # ... → script check (a name from `script_checks`, or `specs-coverage`).
    check_scripts: tuple[tuple[str, str], ...] = ()
    # A failed step whose name matches is a test step (its app's report says it more precisely).
    test_step: str = r"\btests?\b|playwright"
    # Checks the container cannot re-run: fixed from their log, judged by the next CI run.
    ci_only: str = r"semgrep|vulnerab|jscpd|duplication|coverage"
    # Checks only a human decides (a visual diff, an approval): red goes to `needs-human`, never to a fixer. Empty: none.
    human_checks: str = ""


@dataclass(frozen=True)
class JourneySpec:
    """The epic's journey ticket (`journey` type): which app runs them and where they live."""

    app: str = ""
    glob: str = ""


@dataclass(frozen=True)
class LiveSpec:
    ui_paths: tuple[str, ...] = ()
    # Labels of a ticket whose PR skips the live review (e.g. `security`: a version bump the CI and the E2E suite cover).
    skip_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdoptSpec:
    """Pull requests the loop adopts from bots (e.g. Renovate) instead of tickets it started itself."""

    # GitHub logins whose PRs into the integration branch are adopted.
    authors: tuple[str, ...] = ()
    # Label the bot rebases its branch with; set while the loop has not pushed to the PR yet.
    rebase_label: str = "rebase"
    # Days after which an adopted PR is closed with a comment and the bot recreates it; 0: never.
    max_age_days: int = 7
    # Whether an adopted PR gets a live review before `ready-for-merge`; false: the live review is skipped.
    live_review: bool = True


@dataclass(frozen=True)
class AgentSpec:
    """Which CLI runs a role, with which model, at which effort (`models.<role>` in project.yaml)."""

    model: str
    agent: str = "opencode"
    # Claude Code `--effort`, opencode `--variant`; empty: the CLI's own default.
    effort: str = ""

    def __str__(self) -> str:
        return self.model

    def label(self) -> str:
        return f"{self.agent}/{self.model}" + (f" ({self.effort})" if self.effort else "")


# The roles and the CLI each runs under unless the project names another.
ROLE_AGENTS = {
    "implementer": "opencode",
    "reviewer": "opencode",
    # The review of an adopted PR: the CLI follows its model (default_agent), the reviewer's unless named.
    "reviewer_adopted": "opencode",
    "resolver": "opencode",
    "fixer": "opencode",
    "branch_reviewer": "claude",
    "verifier": "claude",
    "describer": "claude",
    # Sorts a Sentry issue into a defect or noise (sentry.py); it reads the code, it changes nothing.
    "triager": "claude",
}


def default_agent(role: str, model: str) -> str:
    """The CLI of a role given as a plain model. Claude Code's models carry no provider prefix (`opus`); an opencode model names its provider."""
    if role == "reviewer_adopted":
        return "claude" if model and "/" not in model else "opencode"
    return ROLE_AGENTS[role]


# The live check drives a browser through a Playwright MCP server that only Claude Code is wired to.
CLAUDE_ONLY_ROLES = ("verifier",)


@dataclass(frozen=True)
class Models:
    """The agent of each role. A plain string is a model under the role's default CLI."""

    implementer: AgentSpec | str
    reviewer: AgentSpec | str
    resolver: AgentSpec | str
    fixer: AgentSpec | str
    # The review of an adopted bot PR; empty: the reviewer's agent. A bare model name (`opus`) runs it on Claude Code,
    # a name with a provider prefix (`anthropic/...`) on opencode.
    reviewer_adopted: AgentSpec | str = ""
    # The three jobs that ran under Claude Code before the CLI became a choice (runner/tasks.py).
    branch_reviewer: AgentSpec | str = field(default_factory=lambda: AgentSpec("opus", "claude"))
    verifier: AgentSpec | str = field(default_factory=lambda: AgentSpec("opus", "claude"))
    describer: AgentSpec | str = field(default_factory=lambda: AgentSpec("opus", "claude"))
    triager: AgentSpec | str = field(default_factory=lambda: AgentSpec("opus", "claude"))
    # Per ticket label, the roles that run another agent for that ticket and its PR (`models.by_label`).
    # The first label of the ticket found here wins, in the order of project.yaml.
    by_label: tuple[tuple[str, tuple[tuple[str, AgentSpec], ...]], ...] = ()

    def __post_init__(self) -> None:
        for role in ROLE_AGENTS:
            value = getattr(self, role)
            if isinstance(value, str):
                if role == "reviewer_adopted" and not value:
                    spec = self.reviewer if isinstance(self.reviewer, AgentSpec) else AgentSpec(self.reviewer, ROLE_AGENTS["reviewer"])
                else:
                    spec = AgentSpec(value, default_agent(role, value))
                object.__setattr__(self, role, spec)

    def spec(self, role: str) -> AgentSpec:
        value = getattr(self, role)
        assert isinstance(value, AgentSpec)  # __post_init__ made it one
        return value

    def for_labels(self, labels: frozenset[str] | set[str]) -> dict[str, AgentSpec]:
        """The roles a ticket with these labels runs on another agent: those of its first label under `by_label`."""
        for label, roles in self.by_label:
            if label in labels:
                return dict(roles)
        return {}

    def label_specs(self, role: str) -> tuple[AgentSpec, ...]:
        """Every agent a role may run on besides its own, one per label that names it."""
        return tuple(spec for _, roles in self.by_label for name, spec in roles if name == role)

    def as_settings(self, labels: frozenset[str] | set[str] = frozenset()) -> dict[str, dict[str, str]]:
        """What the run container is handed: role to {agent, model, effort}, with the ticket's label overrides."""
        overrides = self.for_labels(labels)
        return {role: asdict(overrides.get(role) or self.spec(role)) for role in ROLE_AGENTS}


@dataclass(frozen=True)
class Limits:
    # Rounds of fixing a PR's open review comments (review and human threads alike).
    comment_rounds: int = 4
    resolver_attempts: int = 2
    restarts: int = 1
    # Fix attempts for one red check; a check still red after them goes to a human.
    check_fix_attempts: int = 2
    pr_fix_local_rounds: int = 2
    infra_retries: int = 1
    agent_timeout_sec: int = 3 * 3600


@dataclass(frozen=True)
class RunSpec:
    memory: str = "4g"
    cpus: str = "3"
    pids: int = 4096


@dataclass(frozen=True)
class ImageSpec:
    # Changes under these paths on the integration branch rebuild the project image.
    inputs: tuple[str, ...] = (".ticketloop", ":(glob)**/pnpm-lock.yaml")
    build_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class SentrySpec:
    """Where the project's errors are collected (`sentry` in project.yaml); empty `org`: no Sentry intake."""

    # The organisation's API host: the region it lives in (https://de.sentry.io for the EU).
    url: str = "https://sentry.io"
    org: str = ""
    # Sentry project slugs whose unresolved issues become tickets.
    projects: tuple[str, ...] = ()
    # Issues first seen before the last day (the backlog) that become a ticket per day; new ones always do.
    backlog_per_day: int = 10
    # Labels a ticket the triage agent found to be a defect gets besides `agent:ready` (e.g. the project's `bug`).
    labels: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.org and self.projects)


@dataclass(frozen=True)
class ProjectSpec:
    apps: tuple[AppSpec, ...]
    models: Models
    schema: int = SCHEMA
    integration: str = "develop"
    protected: tuple[str, ...] = ("develop", "main")
    # Branches a ticket may name as its base (`- base: main`): urgent fixes that go to production
    # without waiting for the next release, and are back-merged into the integration branch afterwards.
    hotfix_bases: tuple[str, ...] = ()
    contract: str = "acceptance-criteria"
    contract_doc: str = ""
    # Globs of the files that write the contract's deliverables down (for `req-ids`, the scenarios).
    # The prompts name the files that hold a ticket's deliverables, so no agent has to search.
    contract_sources: tuple[str, ...] = ()
    ticket_types: tuple[str, ...] = ("impl", "fix")
    # Labels that put a ticket and its pull request before every other PR, epic and issue in the tick.
    priority_labels: tuple[str, ...] = ()
    sub_pr_merge: str = "auto-merge"
    gate: GateSpec = field(default_factory=GateSpec)
    lint_warnings_fail: bool = False
    script_checks: tuple[tuple[str, str], ...] = ()
    ci: CiSpec = field(default_factory=CiSpec)
    journeys: JourneySpec = field(default_factory=JourneySpec)
    live: LiveSpec = field(default_factory=LiveSpec)
    adopt: AdoptSpec = field(default_factory=AdoptSpec)
    sentry: SentrySpec = field(default_factory=SentrySpec)
    # The project's skill per task (`<task>`) or per task and ticket type (`<task>.<type>`): a repo-relative
    # directory with a SKILL.md, or one Markdown file. The supervisor resolves symlinks on the path (projects.py).
    skills: Mapping[str, str] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)
    run: RunSpec = field(default_factory=RunSpec)
    # Send the agents' transcripts to the monitoring stack (ADR-0009); false: tokens and times only.
    monitoring_transcripts: bool = True
    image: ImageSpec = field(default_factory=ImageSpec)

    def app(self, name: str) -> AppSpec | None:
        return next((app for app in self.apps if app.name == name), None)

    @property
    def app_names(self) -> tuple[str, ...]:
        return tuple(app.name for app in self.apps)

    @property
    def static_checks(self) -> tuple[str, ...]:
        """Every static check name any app runs, in first-seen order."""
        return tuple(dict.fromkeys(name for app in self.apps for name, _ in app.static))

    def skill(self, task: str, ticket_type: str = "") -> str:
        """The skill path for a task: the ticket type's own first, then the task's; empty for none."""
        return (ticket_type and self.skills.get(f"{task}.{ticket_type}")) or self.skills.get(task) or ""

    def runner_view(self) -> dict[str, Any]:
        """What the run container needs, as JSON for context.json (the runner reads no YAML)."""
        return asdict(self)


# ── parsing ──────────────────────────────────────────────────────────────────


class _Reader:
    """Typed access to one mapping of the YAML, collecting problems instead of raising."""

    def __init__(self, data: Any, path: str, problems: list[str]) -> None:
        self.path = path
        self.problems = problems
        if data is None:
            data = {}
        if not isinstance(data, dict):
            self._problem("", f"must be a mapping, is {type(data).__name__}")
            data = {}
        self.data: dict[str, Any] = data
        self.seen: set[str] = set()

    def _where(self, key: str) -> str:
        return f"{self.path}.{key}" if self.path and key else self.path or key

    def _problem(self, key: str, message: str) -> None:
        self.problems.append(f"{self._where(key) or '(top level)'}: {message}")

    def has(self, key: str) -> bool:
        return key in self.data

    def raw(self, key: str) -> Any:
        self.seen.add(key)
        return self.data.get(key)

    def str_(self, key: str, default: str = "", *, required: bool = False, choices: tuple[str, ...] = ()) -> str:
        value = self.raw(key)
        if value is None:
            if required:
                self._problem(key, "is required")
            return default
        if not isinstance(value, str):
            self._problem(key, f"must be a string, is {type(value).__name__}")
            return default
        if choices and value not in choices:
            self._problem(key, f"must be one of {', '.join(choices)}, is {value!r}")
            return default
        return value

    def int_(self, key: str, default: int, *, minimum: int = 0) -> int:
        value = self.raw(key)
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            self._problem(key, f"must be an integer, is {value!r}")
            return default
        if value < minimum:
            self._problem(key, f"must be at least {minimum}, is {value}")
            return default
        return value

    def bool_(self, key: str, default: bool) -> bool:
        value = self.raw(key)
        if value is None:
            return default
        if not isinstance(value, bool):
            self._problem(key, f"must be true or false, is {value!r}")
            return default
        return value

    def list_(self, key: str, default: tuple[str, ...] = (), *, choices: tuple[str, ...] = ()) -> tuple[str, ...]:
        value = self.raw(key)
        if value is None:
            return default
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            self._problem(key, "must be a list of strings")
            return default
        bad = [item for item in value if choices and item not in choices]
        if bad:
            self._problem(key, f"unknown {', '.join(map(repr, bad))}; allowed: {', '.join(choices)}")
            return tuple(item for item in value if item not in bad)
        return tuple(value)

    def pairs(self, key: str) -> tuple[tuple[str, str], ...]:
        """A mapping of strings, order kept."""
        value = self.raw(key)
        if value is None:
            return ()
        if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            self._problem(key, "must be a mapping of strings to strings")
            return ()
        return tuple(value.items())

    def env(self, key: str) -> dict[str, str]:
        value = self.raw(key)
        if value is None:
            return {}
        if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, (str, int)) for k, v in value.items()):
            self._problem(key, "must be a mapping of names to strings")
            return {}
        return {k: str(v) for k, v in value.items()}

    def sub(self, key: str) -> _Reader:
        return _Reader(self.raw(key), self._where(key), self.problems)

    def done(self) -> None:
        for key in sorted(set(self.data) - self.seen):
            self._problem(key, "unknown key")


def _agent_spec(models: _Reader, role: str, fallback: AgentSpec | str | None, problems: list[str]) -> AgentSpec:
    """`models.<role>`: a model string (the role's default CLI), or a mapping of agent, model and effort."""
    value = models.raw(role)
    where = models._where(role)
    if value is None:
        if fallback is None:
            problems.append(f"{where}: is required")
            return AgentSpec("", ROLE_AGENTS[role])
        return fallback if isinstance(fallback, AgentSpec) else AgentSpec(fallback, default_agent(role, fallback))
    default_model = fallback.model if isinstance(fallback, AgentSpec) else fallback
    if isinstance(value, str):
        spec = AgentSpec(value, default_agent(role, value))
    else:
        reader = _Reader(value, where, problems)
        model = reader.str_("model", default_model or "", required=default_model is None)
        spec = AgentSpec(
            model=model,
            agent=reader.str_("agent", default_agent(role, model), choices=AGENTS),
            effort=reader.str_("effort"),
        )
        reader.done()
    if not spec.model.strip() and (isinstance(value, str) or (isinstance(value, dict) and "model" in value)):
        problems.append(f"{where}: the model must not be empty")
    if role in CLAUDE_ONLY_ROLES and spec.agent != "claude":
        problems.append(f"{where}.agent: the {role} needs claude (its browser is a Claude Code MCP server)")
    if spec.agent == "claude" and spec.effort and spec.effort not in CLAUDE_EFFORTS:
        problems.append(f"{where}.effort: must be one of {', '.join(CLAUDE_EFFORTS)} for claude, is {spec.effort!r}")
    return spec


def _by_label(
    reader: _Reader, specs: Mapping[str, AgentSpec], problems: list[str]
) -> tuple[tuple[str, tuple[tuple[str, AgentSpec], ...]], ...]:
    """`models.by_label.<label>.<role>`: the agent a role runs on for a ticket with that label, written like `models.<role>`."""
    if not reader.data:
        return ()
    result = []
    for label in reader.data:
        if not str(label).strip():
            problems.append("models.by_label: a label must not be empty")
            continue
        roles_reader = reader.sub(label)
        if not isinstance(roles_reader.data, dict) or not roles_reader.data:
            problems.append(f"models.by_label.{label}: at least one role (a mapping of role → model)")
            continue
        roles = [
            (role, _agent_spec(roles_reader, role, specs[role], problems)) for role in ROLE_AGENTS if roles_reader.raw(role) is not None
        ]
        roles_reader.done()
        result.append((str(label), tuple(roles)))
    return tuple(result)


def _test_spec(reader: _Reader) -> TestSpec:
    spec = TestSpec(
        runner=reader.str_("runner", "vitest", required=True, choices=TEST_RUNNERS),
        command=reader.str_("command", required=True),
        args=reader.list_("args"),
        env=reader.env("env"),
        coverage=reader.bool_("coverage", False),
        before=reader.str_("before"),
        suites_per_process=reader.int_("suites_per_process", 25, minimum=1),
        shards=reader.int_("shards", 0, minimum=0),
    )
    if (spec.shards or spec.suites_per_process != 25) and spec.runner != "jest":
        reader._problem("shards" if spec.shards else "suites_per_process", "only jest runs are split into processes")
    reader.done()
    return spec


def _app_spec(name: str, reader: _Reader) -> AppSpec:
    if not _NAME.match(name):
        reader._problem("", "app names are lower-case letters, digits and dashes")
    tests = _test_spec(reader.sub("tests")) if reader.has("tests") else None
    suite = reader.sub("suite_wide")
    defaults = AppSpec(name=name, dir="")
    spec = AppSpec(
        name=name,
        dir=reader.str_("dir", f"apps/{name}").rstrip("/"),
        static=reader.pairs("static"),
        format=reader.list_("format"),
        lint=reader.list_("lint", defaults.lint),
        autofix_extra=reader.list_("autofix_extra"),
        install=reader.bool_("install", True),
        tests=tests,
        suite_wide_paths=suite.list_("paths"),
        suite_wide_names=suite.list_("names", defaults.suite_wide_names),
        suite_wide_tests=suite.str_("tests", defaults.suite_wide_tests, choices=("related", "all")),
        suite_wide_smoke=suite.list_("smoke"),
    )
    suite.done()
    reader.done()
    return spec


def _skill_path(reader: _Reader, key: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        reader._problem(key, "must be a repo-relative path to a skill directory or a Markdown file")
        return ""
    path = value.strip().rstrip("/")
    if path.startswith("/") or ".." in path.split("/"):
        reader._problem(key, f"must be a path inside the repository, is {value!r}")
        return ""
    return path.removeprefix("./")


def _skills(reader: _Reader, ticket_types: tuple[str, ...], adopt_authors: tuple[str, ...]) -> dict[str, str]:
    """`skills`: task → path, for implement and review also task → {ticket type → path}, and review_adopted per author."""
    skills: dict[str, str] = {}
    for task in TASKS:
        value = reader.raw(task)
        if value is None:
            continue
        if isinstance(value, dict) and task in TYPED_SKILL_TASKS:
            by_type = reader.sub(task)
            for ticket_type in TICKET_TYPES:
                if by_type.has(ticket_type):
                    path = _skill_path(by_type, ticket_type, by_type.raw(ticket_type))
                    if ticket_type not in ticket_types:
                        by_type._problem(ticket_type, "is not one of this project's ticket_types")
                    elif path:
                        skills[f"{task}.{ticket_type}"] = path
            by_type.done()
        elif isinstance(value, dict):
            reader._problem(task, "must be a path; only implement and review take one per ticket type")
        else:
            path = _skill_path(reader, task, value)
            if path:
                skills[task] = path
    for task in ADOPT_SKILLS:
        value = reader.raw(task)
        if value is None:
            continue
        if isinstance(value, dict):
            if task != "review_adopted":
                reader._problem(task, "must be a path; only review_adopted takes one per adopted author")
                continue
            by_author = reader.sub(task)
            for author in adopt_authors:
                if by_author.has(author):
                    path = _skill_path(by_author, author, by_author.raw(author))
                    if path:
                        skills[f"{task}.{author}"] = path
            for author in sorted(set(by_author.data) - set(adopt_authors)):
                by_author._problem(author, "is not one of adopt.authors")
            by_author.done()
        else:
            path = _skill_path(reader, task, value)
            if path:
                skills[task] = path
    reader.done()
    return skills


def missing_skills(spec: ProjectSpec, repo_root: Path) -> list[str]:
    """The skills that are neither a file nor a directory with a SKILL.md under `repo_root`."""
    missing = []
    for key, path in spec.skills.items():
        target = repo_root / path
        if not (target.is_file() or (target / "SKILL.md").is_file()):
            missing.append(f"skills.{key}: {path} is neither a file nor a directory with a SKILL.md")
    return missing


def parse(data: Any, source: str = "project.yaml") -> ProjectSpec:
    """A ProjectSpec from the loaded YAML, or ConfigError with every problem found."""
    problems: list[str] = []
    top = _Reader(data, "", problems)

    schema = top.int_("schema", SCHEMA, minimum=1)
    if schema > SCHEMA:
        problems.append(f"schema: version {schema} is newer than this core understands ({SCHEMA}); deploy the core first")

    branches = top.sub("branches")
    integration = branches.str_("integration", "develop")
    protected = branches.list_("protected", ("develop", "main"))
    hotfix_bases = branches.list_("hotfix_bases")
    branches.done()
    for hotfix in hotfix_bases:
        if not _BRANCH.match(hotfix):
            problems.append(f"branches.hotfix_bases: {hotfix!r} is not a branch name")
        if hotfix == integration:
            problems.append("branches.hotfix_bases: must not name the integration branch itself")

    contract = top.str_("contract", "acceptance-criteria", choices=CONTRACTS)
    ticket_types = top.list_("ticket_types", ("impl", "fix"), choices=TICKET_TYPES)
    priority_labels = top.list_("priority_labels")
    if any(not label.strip() for label in priority_labels):
        problems.append("priority_labels: a label must not be empty")
    if "journey" in ticket_types and contract != "req-ids":
        problems.append("ticket_types: `journey` needs contract `req-ids` (a journey proves scenarios by REQ-ID)")
    if not ticket_types:
        problems.append("ticket_types: at least one type")

    merge = top.sub("merge")
    sub_pr_merge = merge.str_("sub_pr", "auto-merge", choices=SUB_PR_MERGES)
    merge.done()

    adopt_reader = top.sub("adopt")
    adopt = AdoptSpec(
        authors=adopt_reader.list_("authors"),
        rebase_label=adopt_reader.str_("rebase_label", AdoptSpec.rebase_label),
        max_age_days=adopt_reader.int_("max_age_days", AdoptSpec.max_age_days),
        live_review=adopt_reader.bool_("live_review", AdoptSpec.live_review),
    )
    adopt_reader.done()
    if not adopt.rebase_label.strip():
        problems.append("adopt.rebase_label: must not be empty")
    for author in adopt.authors:
        if not author.strip():
            problems.append("adopt.authors: an author login must not be empty")

    gate_reader = top.sub("gate")
    services = gate_reader.sub("services")
    gate = GateSpec(
        checks=gate_reader.list_("checks", GateSpec.checks, choices=GATE_CHECKS),
        rounds=gate_reader.int_("rounds", GateSpec.rounds, minimum=1),
        timeout_sec=gate_reader.int_("timeout_sec", GateSpec.timeout_sec, minimum=60),
        test_timeout_factor=gate_reader.int_("test_timeout_factor", GateSpec.test_timeout_factor, minimum=1),
        services_compose=services.str_("compose"),
        services_up=services.list_("up"),
        env=gate_reader.env("env"),
        trusted_paths=gate_reader.list_("trusted_paths", GateSpec.trusted_paths),
        diff_coverage_script=gate_reader.str_("diff_coverage_script"),
        specs_coverage_script=gate_reader.str_("specs_coverage_script"),
    )
    services.done()
    gate_reader.done()
    if "diff-coverage" in gate.checks and not gate.diff_coverage_script:
        problems.append("gate.diff_coverage_script: required by gate check `diff-coverage`")
    if "specs-coverage" in gate.checks and not gate.specs_coverage_script:
        problems.append("gate.specs_coverage_script: required by gate check `specs-coverage`")

    lint = top.sub("lint")
    warnings_fail = lint.bool_("warnings_fail", False)
    lint.done()

    apps_raw = top.raw("apps")
    apps: list[AppSpec] = []
    if not isinstance(apps_raw, dict) or not apps_raw:
        problems.append("apps: at least one app (a mapping of name → settings)")
    else:
        for name, settings in apps_raw.items():
            apps.append(_app_spec(str(name), _Reader(settings, f"apps.{name}", problems)))

    script_checks = top.pairs("script_checks")

    ci_reader = top.sub("ci")
    ci = CiSpec(
        check_apps=ci_reader.pairs("check_apps"),
        check_scripts=ci_reader.pairs("check_scripts"),
        test_step=ci_reader.str_("test_step", CiSpec.test_step),
        ci_only=ci_reader.str_("ci_only", CiSpec.ci_only),
        human_checks=ci_reader.str_("human_checks", CiSpec.human_checks),
    )
    ci_reader.done()
    for pattern_key, pattern in (("ci.test_step", ci.test_step), ("ci.ci_only", ci.ci_only), ("ci.human_checks", ci.human_checks)):
        try:
            re.compile(pattern)
        except re.error as error:
            problems.append(f"{pattern_key}: not a regular expression ({error})")

    journeys_reader = top.sub("journeys")
    journeys = JourneySpec(app=journeys_reader.str_("app"), glob=journeys_reader.str_("glob"))
    journeys_reader.done()
    if "journey" in ticket_types and not (journeys.app and journeys.glob):
        problems.append("journeys: `app` and `glob` are required for ticket type `journey`")

    live_reader = top.sub("live")
    # Deprecated: the verify skill's name under `.claude/skills/`; `skills.live-verify` names any path.
    live_skill = live_reader.str_("skill")
    live = LiveSpec(ui_paths=live_reader.list_("ui_paths"), skip_labels=live_reader.list_("skip_labels"))
    live_reader.done()

    skills = _skills(top.sub("skills"), ticket_types, adopt.authors)
    if live_skill:
        if "live-verify" in skills:
            problems.append("live.skill: deprecated, and `skills.live-verify` is set too; keep only the latter")
        else:
            skills["live-verify"] = f".claude/skills/{live_skill}"
    for task, path in LEGACY_SKILLS.items():
        skills.setdefault(task, path)
    for task in TYPED_SKILL_TASKS:
        for ticket_type in ticket_types:
            if f"{task}.{ticket_type}" not in skills and task not in skills:
                problems.append(f"skills.{task}: no skill for ticket type `{ticket_type}`; the core has no {task} instructions of its own")

    sentry_reader = top.sub("sentry")
    sentry = SentrySpec(
        url=sentry_reader.str_("url", SentrySpec.url).rstrip("/"),
        org=sentry_reader.str_("org"),
        projects=sentry_reader.list_("projects"),
        backlog_per_day=sentry_reader.int_("backlog_per_day", SentrySpec.backlog_per_day),
        labels=sentry_reader.list_("labels"),
    )
    sentry_reader.done()
    if bool(sentry.org) != bool(sentry.projects):
        problems.append("sentry: `org` and `projects` go together")
    if not sentry.url.startswith("https://"):
        problems.append(f"sentry.url: must be an https URL, is {sentry.url!r}")
    if sentry.enabled and "sentry-triage" not in skills:
        problems.append("skills.sentry-triage: required by `sentry`; the core has no triage instructions of its own")
    if sentry.enabled and "fix" not in ticket_types:
        problems.append("sentry: needs ticket type `fix`, which a triaged defect becomes")

    models_reader = top.sub("models")
    # Deprecated: the one model all three Claude Code roles shared. It is still the default of each until the project names them.
    claude = models_reader.str_("claude", "opus")
    fallback: dict[str, AgentSpec | str] = {"branch_reviewer": claude, "verifier": claude, "describer": claude, "triager": claude}
    specs: dict[str, AgentSpec] = {}
    for role in ROLE_AGENTS:
        if role == "reviewer_adopted":
            fallback[role] = specs["reviewer"]
        specs[role] = _agent_spec(models_reader, role, fallback.get(role), problems)
    models = Models(**specs, by_label=_by_label(models_reader.sub("by_label"), specs, problems))
    models_reader.done()

    limits_reader = top.sub("limits")
    base = Limits()
    limits = Limits(
        comment_rounds=limits_reader.int_("comment_rounds", base.comment_rounds, minimum=1),
        resolver_attempts=limits_reader.int_("resolver_attempts", base.resolver_attempts),
        restarts=limits_reader.int_("restarts", base.restarts),
        check_fix_attempts=limits_reader.int_("check_fix_attempts", base.check_fix_attempts, minimum=1),
        pr_fix_local_rounds=limits_reader.int_("pr_fix_local_rounds", base.pr_fix_local_rounds),
        infra_retries=limits_reader.int_("infra_retries", base.infra_retries),
        agent_timeout_sec=limits_reader.int_("agent_timeout_sec", base.agent_timeout_sec, minimum=60),
    )
    limits_reader.done()

    run_reader = top.sub("run")
    run_raw_cpus = run_reader.raw("cpus")
    run = RunSpec(
        memory=run_reader.str_("memory", RunSpec.memory),
        cpus=str(run_raw_cpus) if isinstance(run_raw_cpus, (int, float, str)) and not isinstance(run_raw_cpus, bool) else RunSpec.cpus,
        pids=run_reader.int_("pids", RunSpec.pids, minimum=64),
    )
    run_reader.done()

    image_reader = top.sub("image")
    image = ImageSpec(
        inputs=image_reader.list_("inputs", ImageSpec.inputs),
        build_args=image_reader.list_("build_args"),
    )
    image_reader.done()

    monitoring_reader = top.sub("monitoring")
    monitoring_transcripts = monitoring_reader.bool_("transcripts", True)
    monitoring_reader.done()

    contract_doc = top.str_("contract_doc")
    contract_sources = top.list_("contract_sources")
    top.done()

    names = [app.name for app in apps]
    for app in apps:
        if app.tests is not None and app.tests.coverage and "diff-coverage" not in gate.checks:
            problems.append(f"apps.{app.name}.tests.coverage: set, but gate check `diff-coverage` is off")
    if journeys.app and journeys.app not in names:
        problems.append(f"journeys.app: {journeys.app!r} is not an app")
    for needle, app_name in ci.check_apps:
        if app_name not in names:
            problems.append(f"ci.check_apps.{needle}: {app_name!r} is not an app")
    known_scripts = {name for name, _ in script_checks} | {"specs-coverage"}
    for needle, script in ci.check_scripts:
        if script not in known_scripts:
            problems.append(f"ci.check_scripts.{needle}: {script!r} is neither a script check nor specs-coverage")

    if problems:
        raise ConfigError(source, problems)
    return ProjectSpec(
        apps=tuple(apps),
        models=models,
        schema=schema,
        integration=integration,
        protected=protected,
        hotfix_bases=hotfix_bases,
        contract=contract,
        contract_doc=contract_doc,
        contract_sources=contract_sources,
        ticket_types=ticket_types,
        priority_labels=priority_labels,
        sub_pr_merge=sub_pr_merge,
        gate=gate,
        lint_warnings_fail=warnings_fail,
        script_checks=script_checks,
        ci=ci,
        journeys=journeys,
        live=live,
        adopt=adopt,
        sentry=sentry,
        skills=skills,
        limits=limits,
        run=run,
        image=image,
        monitoring_transcripts=monitoring_transcripts,
    )


def loads(text: str, source: str = "project.yaml") -> ProjectSpec:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(source, [f"not valid YAML: {error}"]) from error
    return parse(data, source)


def load(path: Path) -> ProjectSpec:
    return loads(path.read_text(encoding="utf-8"), str(path))
