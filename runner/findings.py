"""What a check found, in one shape for every source.

Local checks in the gate (the project's static checks, Jest/Vitest/Playwright, diff and
specs coverage) and the CI reports of a PR all become Findings. The fixer gets them as one
report, the loop re-runs exactly what they name, and their keys tell rounds apart (the
no-progress rule) and match the same failure on develop (pre-existing).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runner import project

# Static checks every project may name; a project's own names (project.yaml) count too.
STATIC_CHECKS = ("eslint", "typecheck", "knip", "depcruise")
MESSAGE_LIMIT = 3_000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


@dataclass(frozen=True)
class Finding:
    """One red thing. `key` identifies it across rounds and machines; `message` is for the fixer."""

    app: str  # an app of the project, or "" (repo-wide)
    check: str  # a static check, "test", "diff-coverage", "specs-coverage", a script check or a CI check name
    file: str = ""  # repo-relative path, when the finding belongs to one file
    name: str = ""  # test case, REQ-ID or CI step inside the file or check
    message: str = ""
    flaky: bool = False
    # The exact command that reproduces this finding, for the fixer's verification.
    rerun: str = ""

    @property
    def key(self) -> str:
        return " | ".join(part for part in (self.app, self.check, self.file, self.name) if part)

    @property
    def kind(self) -> str:
        """The gate failure kind the supervisor reports for it."""
        if is_static(self.check):
            return "lint"
        return {"test": "test", "diff-coverage": "coverage", "specs-coverage": "specs-coverage"}.get(self.check, "ci")


def is_static(check: str) -> bool:
    return check in STATIC_CHECKS or check in project.active().static_checks


def digest(findings: Iterable[Finding]) -> str:
    """Order-independent fingerprint of a set of findings: equal digests, no progress."""
    keys = "\n".join(sorted({finding.key for finding in findings}))
    return hashlib.sha256(keys.encode("utf-8")).hexdigest()[:16]


def clean(text: str, limit: int = MESSAGE_LIMIT, *, tail: bool = False) -> str:
    """ANSI codes stripped, cut to `limit` characters (the start, or with `tail` the end)."""
    text = _ANSI.sub("", text or "").strip()
    if len(text) <= limit:
        return text
    return "…\n" + text[-limit:] if tail else text[:limit] + "\n…"


def repo_path(path: str, app: str) -> str:
    """Repo-relative form of a path from a report: absolute (local or CI runner) or app-relative."""
    path = (path or "").replace("\\", "/")
    spec = project.active().app(app)
    marker = spec.prefix if spec else f"apps/{app}/"
    index = path.find(marker)
    if index == 0 or (index > 0 and path[index - 1] == "/"):
        return path[index:]
    if not path or path.startswith("/"):
        return path
    return marker + path.removeprefix("./")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ── parsers ──────────────────────────────────────────────────────────────────


def from_test_report(app: str, report: dict[str, Any]) -> list[Finding]:
    """Jest or Vitest JSON (`--json`, `--reporter=json`): one finding per failing test case."""
    findings: list[Finding] = []
    for result in report.get("testResults") or []:
        file = repo_path(str(result.get("name") or result.get("testFilePath") or ""), app)
        failed = [case for case in result.get("assertionResults") or [] if case.get("status") == "failed"]
        for case in failed:
            findings.append(Finding(app, "test", file, _case_name(case), clean("\n".join(case.get("failureMessages") or []))))
        if result.get("status") == "failed" and not failed:
            # The file failed outside a test case: import or syntax error, a failing hook.
            findings.append(Finding(app, "test", file, "(file)", clean(str(result.get("message") or ""))))
    return findings


def _case_name(case: dict[str, Any]) -> str:
    if case.get("fullName"):
        return str(case["fullName"])
    return " › ".join(str(title) for title in [*(case.get("ancestorTitles") or []), case.get("title") or ""] if title)


def from_playwright_report(report: dict[str, Any], app: str = "e2e") -> list[Finding]:
    """Playwright JSON reporter: one finding per test that failed every retry."""
    root = str((report.get("config") or {}).get("rootDir") or "")
    findings: list[Finding] = []

    def walk(suite: dict[str, Any], titles: list[str]) -> None:
        for spec in suite.get("specs") or []:
            spec_file = str(spec.get("file") or suite.get("file") or "")
            file = repo_path(f"{root}/{spec_file}" if root and spec_file else spec_file, app)
            for test in spec.get("tests") or []:
                if test.get("status") != "unexpected":
                    continue
                name = " › ".join(title for title in [*titles, str(spec.get("title") or "")] if title)
                if test.get("projectName"):
                    name += f" [{test['projectName']}]"
                errors = dict.fromkeys(
                    clean(_playwright_error(result), 1_500)
                    for result in test.get("results") or []
                    if result.get("status") not in ("passed", "skipped")
                )
                findings.append(Finding(app, "test", file, name, clean("\n---\n".join(e for e in errors if e))))
        for child in suite.get("suites") or []:
            walk(child, [*titles, str(child.get("title") or "")])

    # A top-level suite is a file; its title is the path, not part of the test name.
    for suite in report.get("suites") or []:
        walk(suite, [])
    for error in report.get("errors") or []:
        message = error.get("message") if isinstance(error, dict) else str(error)
        findings.append(Finding(app, "test", "", "(run)", clean(str(message or ""))))
    return findings


def _playwright_error(result: dict[str, Any]) -> str:
    error = result.get("error") or {}
    if error.get("message"):
        return str(error["message"])
    return "\n".join(str(item.get("message") or "") for item in result.get("errors") or [])


def from_eslint_report(app: str, report: list[dict[str, Any]], *, warnings_fail: bool = True) -> list[Finding]:
    """ESLint `--format json`: one finding per file with every message.

    `warnings_fail` (project.yaml `lint.warnings_fail`, with `--max-warnings=0`): a warning alone
    makes a finding. Without it, a file with only warnings is none (they fail neither lint nor
    CI) and its warnings only ride along with its errors.
    """
    findings: list[Finding] = []
    for entry in report:
        messages = entry.get("messages") or []
        if not messages or (not warnings_fail and not any(m.get("severity") == 2 for m in messages)):
            continue
        lines = [
            f"{m.get('line', '?')}:{m.get('column', '?')} {'error' if m.get('severity') == 2 else 'warning'} "
            f"{m.get('message', '')} ({m.get('ruleId') or 'eslint'})"
            for m in messages
        ]
        findings.append(Finding(app, "eslint", repo_path(str(entry.get("filePath") or ""), app), "", clean("\n".join(lines))))
    return findings


_TSC_ERROR = re.compile(r"^(?P<file>[^\s(][^(]*)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>TS\d+): (?P<message>.*)$")


def from_tsc_output(app: str, text: str) -> list[Finding]:
    """`tsc --pretty false`: one finding per file with its errors."""
    by_file: dict[str, list[str]] = {}
    current = ""
    for line in clean(text, 10**9).splitlines():
        match = _TSC_ERROR.match(line)
        if match:
            current = repo_path(match["file"], app)
            by_file.setdefault(current, []).append(f"{match['line']}:{match['col']} {match['code']} {match['message']}")
        elif current and line.startswith(" "):
            by_file[current][-1] += "\n" + line.strip()
    return [Finding(app, "typecheck", file, "", clean("\n".join(lines))) for file, lines in by_file.items()]


def from_static_manifest(manifest: dict[str, Any], *, warnings_fail: bool = True) -> list[Finding]:
    """The static checks of one app: parse what can be parsed, the log tail for the rest."""
    app = str(manifest.get("app") or "")
    findings: list[Finding] = []
    for check in manifest.get("checks") or []:
        if check.get("ok"):
            continue
        name = str(check.get("check") or "static")
        log_text = _read_text(check.get("log"))
        parsed: list[Finding] = []
        if name == "eslint" and check.get("report"):
            parsed = from_eslint_report(app, read_json(Path(check["report"])) or [], warnings_fail=warnings_fail)
        elif name == "typecheck":
            parsed = from_tsc_output(app, log_text)
        findings += parsed or [Finding(app, name, "", "", clean(log_text, tail=True) or f"exit {check.get('exit_code')}")]
    return findings


def from_diff_coverage(report: dict[str, Any]) -> list[Finding]:
    """The diff-coverage script's JSON: below the threshold, every changed file under it is a finding."""
    if report.get("ok", True):
        return []
    app, threshold = str(report.get("app") or ""), float(report.get("threshold") or 0)
    total = f"{report.get('covered')}/{report.get('coverable')} lines"
    findings = [
        Finding(
            app,
            "diff-coverage",
            str(row["file"]),
            "",
            f"{row['covered']}/{row['coverable']} lines covered ({row['percent']} %). The app's changed files "
            f"need {threshold:g} % together (now {total}): add tests that exercise the uncovered lines.",
        )
        for row in report.get("files") or []
        if float(row.get("percent", 100)) < threshold
    ]
    return findings or [Finding(app, "diff-coverage", "", "", f"Diff coverage {total} is below {threshold:g} %.")]


def from_specs_coverage(report: dict[str, Any]) -> list[Finding]:
    """The spec-coverage script's `--json`: one finding per automated scenario without `// Covers:`."""
    return [
        Finding(
            "",
            "specs-coverage",
            "",
            str(req),
            f"No test carries `// Covers: {req}`. Find the test that proves this scenario (or write it) and annotate it.",
        )
        for req in report.get("uncovered") or []
    ]


def _read_text(path: Any) -> str:
    try:
        return Path(str(path)).read_text(encoding="utf-8", errors="replace") if path else ""
    except OSError:
        return ""


# ── the fixer's view ─────────────────────────────────────────────────────────


def summary(findings: list[Finding], limit: int = 60) -> str:
    """One line per finding, for the prompt and for the supervisor's comments."""
    lines = [f"- `{finding.key}`" + (" (flaky)" if finding.flaky else "") for finding in findings[:limit]]
    if len(findings) > limit:
        lines.append(f"- … and {len(findings) - limit} more (see the report)")
    return "\n".join(lines)


def render_report(findings: list[Finding], *, title: str, limit: int = 400_000) -> str:
    """Markdown report, grouped by check, app and file; cut at a group boundary beyond `limit`."""
    groups: dict[tuple[str, str, str], list[Finding]] = {}
    for finding in findings:
        groups.setdefault((finding.check, finding.app, finding.file), []).append(finding)

    parts = [
        f"# {title}\n\n{len(findings)} finding(s). Findings marked **flaky** failed in a run and passed when re-run without changes.\n"
    ]
    size, omitted = len(parts[0]), 0
    for (check, app, file), items in groups.items():
        heading = f"## {check} · {app or 'repo'}" + (f" · `{file}`" if file else "")
        lines = [heading, ""]
        if items[0].rerun:
            lines += [f"`re-run`: `{items[0].rerun}`", ""]
        for finding in items:
            if finding.name:
                lines.append(f"### {finding.name}" + (" — **flaky**" if finding.flaky else ""))
            elif finding.flaky:
                lines.append("**flaky**")
            if finding.message:
                lines += ["```text", finding.message.replace("```", "'''"), "```"]
            lines.append("")
        block = "\n".join(lines)
        if size + len(block) > limit:
            omitted += len(items)
            continue
        parts.append(block)
        size += len(block)
    if omitted:
        parts.append(f"\n… {omitted} more finding(s) left out for size; their keys are in the list above.\n")
    return "\n".join(parts)
