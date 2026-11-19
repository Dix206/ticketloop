"""The project's configuration inside the run container.

The supervisor reads `.ticketloop/project.yaml` from the integration branch and hands the
parsed result over in context.json (`project`). The runner reads no YAML and nothing of the branch under work decides what
the checks are.

One job per process: the active project is set once when the job loads (`use`) and read
where it is needed (`active`).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Tests:
    runner: str
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    coverage: bool = False
    before: str = ""
    shards: int = 0
    suites_per_process: int = 25


@dataclass(frozen=True)
class App:
    name: str
    dir: str
    static: tuple[tuple[str, str], ...] = ()
    format: tuple[str, ...] = ()
    lint: tuple[str, ...] = ("*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs")
    autofix_extra: tuple[str, ...] = ()
    install: bool = True
    tests: Tests | None = None
    suite_wide_paths: tuple[str, ...] = ()
    suite_wide_names: tuple[str, ...] = ("package.json", "pnpm-lock.yaml")
    suite_wide_tests: str = "related"
    suite_wide_smoke: tuple[str, ...] = ()

    @property
    def prefix(self) -> str:
        """Repo-relative prefix of the app's files, with a trailing slash."""
        return f"{self.dir.rstrip('/')}/"


@dataclass(frozen=True)
class Project:
    apps: tuple[App, ...] = ()
    contract: str = "acceptance-criteria"
    # Globs of the files that write the contract's deliverables down; prompts name the matching ones.
    contract_sources: tuple[str, ...] = ()
    ticket_types: tuple[str, ...] = ("impl", "fix")
    gate_checks: tuple[str, ...] = ("static", "related-tests")
    services_compose: str = ""
    services_up: tuple[str, ...] = ()
    gate_env: Mapping[str, str] = field(default_factory=dict)
    trusted_paths: tuple[str, ...] = ("scripts",)
    diff_coverage_script: str = ""
    specs_coverage_script: str = ""
    lint_warnings_fail: bool = False
    script_checks: tuple[tuple[str, str], ...] = ()
    ci_check_apps: tuple[tuple[str, str], ...] = ()
    ci_check_scripts: tuple[tuple[str, str], ...] = ()
    ci_test_step: str = r"\btests?\b|playwright"
    ci_only: str = r"semgrep|vulnerab|jscpd|duplication|coverage"
    journeys_app: str = ""
    journeys_glob: str = ""
    live_ui_paths: tuple[str, ...] = ()
    # Skill path per task (`<task>`) or task and ticket type (`<task>.<type>`), resolved by the supervisor.
    skills: Mapping[str, str] = field(default_factory=dict)
    protected: tuple[str, ...] = ("develop", "main")

    # ── apps ─────────────────────────────────────────────────────────────────

    @property
    def app_names(self) -> tuple[str, ...]:
        return tuple(app.name for app in self.apps)

    def app(self, name: str) -> App | None:
        return next((app for app in self.apps if app.name == name), None)

    @property
    def test_apps(self) -> tuple[str, ...]:
        """Apps whose tests the gate runs (the journey app only runs for a journey ticket)."""
        return tuple(app.name for app in self.apps if app.tests is not None and app.name != self.journeys_app)

    @property
    def coverage_apps(self) -> tuple[str, ...]:
        if "diff-coverage" not in self.gate_checks:
            return ()
        return tuple(app.name for app in self.apps if app.tests is not None and app.tests.coverage)

    @property
    def static_checks(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(name for app in self.apps for name, _ in app.static))

    def app_of(self, path: str) -> str | None:
        """The app a repo-relative path belongs to; the longest matching directory wins."""
        best: App | None = None
        for app in self.apps:
            if path.startswith(app.prefix) and (best is None or len(app.dir) > len(best.dir)):
                best = app
        return best.name if best else None

    def skill(self, task: str, ticket_type: str = "") -> str:
        """The skill path for a task: the ticket type's own first, then the task's; empty for none."""
        return (ticket_type and self.skills.get(f"{task}.{ticket_type}")) or self.skills.get(task) or ""

    def script(self, name: str) -> str | None:
        return dict(self.script_checks).get(name)

    @property
    def script_check_names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.script_checks) if "script-checks" in self.gate_checks else ()


def from_context(data: Mapping[str, Any] | None) -> Project:
    """Project from context.json's `project` (ticketloop.project.ProjectSpec.runner_view)."""
    if not data:
        return Project()

    def tests(raw: Mapping[str, Any] | None) -> Tests | None:
        if not raw:
            return None
        return Tests(
            runner=str(raw["runner"]),
            command=str(raw["command"]),
            args=tuple(raw.get("args") or ()),
            env=dict(raw.get("env") or {}),
            coverage=bool(raw.get("coverage")),
            before=str(raw.get("before") or ""),
            shards=int(raw.get("shards") or 0),
            suites_per_process=int(raw.get("suites_per_process") or 25),
        )

    apps = tuple(
        App(
            name=str(raw["name"]),
            dir=str(raw["dir"]),
            static=tuple((str(k), str(v)) for k, v in raw.get("static") or ()),
            format=tuple(raw.get("format") or ()),
            lint=tuple(raw.get("lint") or ()),
            autofix_extra=tuple(raw.get("autofix_extra") or ()),
            install=bool(raw.get("install", True)),
            tests=tests(raw.get("tests")),
            suite_wide_paths=tuple(raw.get("suite_wide_paths") or ()),
            suite_wide_names=tuple(raw.get("suite_wide_names") or ()),
            suite_wide_tests=str(raw.get("suite_wide_tests") or "related"),
            suite_wide_smoke=tuple(raw.get("suite_wide_smoke") or ()),
        )
        for raw in data.get("apps") or ()
    )
    gate = data.get("gate") or {}
    ci = data.get("ci") or {}
    journeys = data.get("journeys") or {}
    live = data.get("live") or {}
    return Project(
        apps=apps,
        contract=str(data.get("contract") or "acceptance-criteria"),
        contract_sources=tuple(data.get("contract_sources") or ()),
        ticket_types=tuple(data.get("ticket_types") or ("impl", "fix")),
        gate_checks=tuple(gate.get("checks") or ()),
        services_compose=str(gate.get("services_compose") or ""),
        services_up=tuple(gate.get("services_up") or ()),
        gate_env=dict(gate.get("env") or {}),
        trusted_paths=tuple(gate.get("trusted_paths") or ()),
        diff_coverage_script=str(gate.get("diff_coverage_script") or ""),
        specs_coverage_script=str(gate.get("specs_coverage_script") or ""),
        lint_warnings_fail=bool(data.get("lint_warnings_fail")),
        script_checks=tuple((str(k), str(v)) for k, v in data.get("script_checks") or ()),
        ci_check_apps=tuple((str(k), str(v)) for k, v in ci.get("check_apps") or ()),
        ci_check_scripts=tuple((str(k), str(v)) for k, v in ci.get("check_scripts") or ()),
        ci_test_step=str(ci.get("test_step") or Project.ci_test_step),
        ci_only=str(ci.get("ci_only") or Project.ci_only),
        journeys_app=str(journeys.get("app") or ""),
        journeys_glob=str(journeys.get("glob") or ""),
        live_ui_paths=tuple(live.get("ui_paths") or ()),
        skills={str(k): str(v) for k, v in (data.get("skills") or {}).items()},
        protected=tuple(data.get("protected") or ()),
    )


_ACTIVE: list[Project] = [Project()]


def active() -> Project:
    return _ACTIVE[-1]


def set_active(project: Project) -> None:
    _ACTIVE[:] = [project]


@contextmanager
def use(project: Project) -> Iterator[Project]:
    """The active project for a block (tests)."""
    _ACTIVE.append(project)
    try:
        yield project
    finally:
        _ACTIVE.pop()
