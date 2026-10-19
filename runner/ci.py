"""A PR's red CI checks as Findings, and which of them were already red on develop.

The container has no GitHub access. For every red check the supervisor puts into /job/ci:

  checks.json               [{"name", "run_id", "job_id", "log"}]
  logs/<job_id>.log         `gh run view --log-failed` of that job ("<job>\\t<step>\\t<line>")
  artifacts/<run_id>/…      the run's *-test-report artifacts (Jest, Vitest, Playwright JSON)

Failing test cases come from the reports; every other failed step is one finding with the
end of its log. A test step whose app already has failing test cases is left out: its log
says the same thing less precisely.
"""

from __future__ import annotations

import re
from pathlib import Path

from runner import findings as F
from runner import project as P
from runner.checks import Checker
from runner.findings import Finding

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")
_REQ = re.compile(r"REQ-[A-Z0-9-]+-S\d+")


def _test_step() -> re.Pattern[str]:
    return re.compile(P.active().ci_test_step, re.IGNORECASE)


def _ci_only() -> re.Pattern[str]:
    return re.compile(P.active().ci_only, re.IGNORECASE)


def _script_checks() -> tuple[str, ...]:
    """CI checks that are one script: re-run as such, locally and on develop."""
    return tuple(name for name, _ in P.active().script_checks)


def app_of_check(name: str) -> str:
    """The app whose CI job `name` is: case-insensitive substrings from project.yaml, first match wins."""
    lowered = name.lower()
    return next((app for needle, app in P.active().ci_check_apps if needle.lower() in lowered), "")


def script_of_check(name: str) -> str | None:
    lowered = name.lower()
    return next((script for needle, script in P.active().ci_check_scripts if needle.lower() in lowered), None)


def failed_steps(log_text: str) -> dict[str, list[str]]:
    steps: dict[str, list[str]] = {}
    for line in log_text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            steps.setdefault(parts[1].strip() or "(step)", []).append(_TIMESTAMP.sub("", parts[2]))
    return steps


def _report_app(report: dict) -> str:
    """The app a Jest/Vitest report belongs to, from the paths of its test files."""
    for result in report.get("testResults") or []:
        name = str(result.get("name") or result.get("testFilePath") or "")
        for spec in P.active().apps:
            if f"/{spec.prefix}" in f"/{name}" or name.startswith(spec.prefix):
                return spec.name
    return ""


def report_findings(artifacts: Path) -> list[Finding]:
    found: list[Finding] = []
    for path in sorted(artifacts.rglob("*.json")) if artifacts.is_dir() else []:
        report = F.read_json(path)
        if not isinstance(report, dict):
            continue
        if "testResults" in report:
            found += F.from_test_report(_report_app(report), report)
        elif "suites" in report and "config" in report:
            found += F.from_playwright_report(report)
    return found


def findings(ci_dir: Path) -> list[Finding]:
    checks = F.read_json(ci_dir / "checks.json") or []
    found = report_findings(ci_dir / "artifacts")
    tested = {f.app for f in found}
    for check in checks:
        name = str(check.get("name") or "")
        app = app_of_check(name)
        log_path = ci_dir / str(check.get("log") or "")
        log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        steps = failed_steps(log_text)
        script = script_of_check(name)
        if script == "specs-coverage" and _REQ.search(log_text):
            found += F.from_specs_coverage({"uncovered": sorted(set(_REQ.findall(log_text)))})
            continue
        if script is not None:
            found.append(Finding("", script, "", "", F.clean("\n".join(sum(steps.values(), [])) or log_text, tail=True)))
            continue
        kept = {step: lines for step, lines in steps.items() if not (_test_step().search(step) and app in tested)}
        for step, lines in kept.items():
            found.append(Finding(app, name, "", step, F.clean("\n".join(lines), tail=True)))
        if not steps and app not in tested:
            found.append(Finding(app, name, "", "", "(no failed-step log; see the Actions run)"))
    return list({f.key: f for f in found}.values())


def to_local(found: list[Finding]) -> list[Finding]:
    """What of the CI findings the container can re-check, in the shape the gate's re-check reads.

    Failing unit tests stay (re-run by file); a failed step of an app's quality job becomes
    that app's static checks; script checks stay. Journeys and anything without a local
    counterpart (project.yaml `ci.ci_only`: Semgrep, scans, duplication, coverage steps) are
    left to the next CI run.
    """
    project = P.active()
    local: list[Finding] = []
    for finding in found:
        if finding.check == "test":
            if finding.app in project.test_apps:
                local.append(finding)
        elif finding.check in (*_script_checks(), "specs-coverage"):
            local.append(finding)
        elif (
            finding.app in project.app_names
            and not _test_step().search(finding.name)
            and not _ci_only().search(f"{finding.check} {finding.name}")
        ):
            local.append(Finding(finding.app, "static", "", finding.name, finding.message))
    return local


def preexisting(found: list[Finding], develop: Checker) -> list[Finding]:
    """The findings that the same checks also report on develop (`develop` runs in a develop worktree)."""
    red: list[Finding] = []
    for app in P.active().test_apps:
        files = sorted({f.file for f in found if f.app == app and f.check == "test" and f.file})
        if not files:
            continue
        on_develop = {f.key for f in develop.tests(app, "files", files)}
        red += [f for f in found if f.app == app and f.check == "test" and f.key in on_develop]
    for script in sorted({f.check for f in found if f.check in _script_checks()}):
        if develop.script_check(script):
            red += [f for f in found if f.check == script]
    if any(f.check == "specs-coverage" for f in found):
        on_develop = {f.key for f in develop.specs_coverage()}
        red += [f for f in found if f.check == "specs-coverage" and f.key in on_develop]
    return red
