"""Screenshots of the live verification, shown on GitHub (ADR-0008).

GitHub has no API to attach an image to a comment or a PR body. The screenshots go to a
private evidence repo instead; a `blob/…?raw=true` link to it renders inline for everyone who
may read that repo. The verifier's output is container output: file names are reduced to a
plain name inside the evidence directory, every cell is escaped.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

from ticketloop.shell import CommandError, log

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")
MAX_FILES = 40
MAX_BYTES = 5 * 1024 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
SECTION_START = "<!-- ticketloop-ui-screenshots -->"
SECTION_END = "<!-- /ticketloop-ui-screenshots -->"


def _cell(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def names(reference: Any) -> list[str]:
    """The plain file names in a verdict's `evidence` field (a string with several, or a list)."""
    items = reference if isinstance(reference, list) else [reference]
    found: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        for part in re.split(r"[,;\s]+", item):
            name = Path(part.strip("`'\"()")).name
            if name and name not in found:
                found.append(name)
    return found


def _is_image(path: Path, base: Path) -> bool:
    """A regular file inside the evidence directory, never a symlink out of it (container output)."""
    if path.suffix.lower() not in IMAGE_SUFFIXES or path.is_symlink():
        return False
    real = path.resolve()
    return real.is_relative_to(base) and real.is_file()


def read_image(path: Path) -> bytes:
    """The file's bytes without following a symlink; only PNG or JPEG content."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        content = handle.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES or not content.startswith((PNG_MAGIC, JPEG_MAGIC)):
        raise OSError(f"{path} is not a PNG or JPEG of at most {MAX_BYTES} bytes")
    return content


def images(evidence_dir: Path, verdict: dict[str, Any]) -> list[Path]:
    """The screenshots to upload: those the verdict references first, then the rest, capped."""
    if evidence_dir.is_symlink() or not evidence_dir.is_dir():
        return []
    present = {path.name: path for path in sorted(evidence_dir.rglob("*")) if _is_image(path, evidence_dir.resolve())}
    referenced = [
        name
        for entry in [*(verdict.get("ui_coverage") or []), *(verdict.get("steps") or [])]
        if isinstance(entry, dict)
        for name in names(entry.get("evidence"))
    ]
    order = list(dict.fromkeys([name for name in referenced if name in present] + list(present)))
    return [present[name] for name in order if present[name].stat().st_size <= MAX_BYTES][:MAX_FILES]


def upload(github: Any, repo: str, files: list[Path], prefix: str) -> dict[str, str]:
    """File name → inline image URL in `repo`. One failed file costs only that file."""
    urls: dict[str, str] = {}
    for path in files:
        target = f"{prefix}/{path.name}"
        try:
            created = github.put_file(repo, target, read_image(path), message=f"Live-Verifikation: {target}")
        except (CommandError, OSError) as error:
            log(f"evidence: upload of {target} failed: {error}")
            continue
        html_url = ((created or {}).get("content") or {}).get("html_url")
        if html_url:
            urls[path.name] = f"{html_url}?raw=true"
    return urls


# ── UI coverage ──────────────────────────────────────────────────────────────


def coverage(verdict: dict[str, Any], present: set[str]) -> list[dict[str, Any]] | None:
    """The verdict's `ui_coverage`, normalised; None when the verifier reported none at all.

    A file counts as shown only if a screenshot it names really exists."""
    raw = verdict.get("ui_coverage")
    if not isinstance(raw, list):
        return None
    entries = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        shown = [name for name in names(item.get("evidence")) if name in present]
        entries.append({"file": str(item["file"]), "shown": shown, "reason": str(item.get("reason") or "").strip()})
    return entries


def unexplained(entries: list[dict[str, Any]] | None) -> int:
    """Files neither shown nor explained; a missing report counts as one."""
    if entries is None:
        return 1
    return sum(1 for entry in entries if not entry["shown"] and not entry["reason"])


def judged(label: str, entries: list[dict[str, Any]] | None) -> str:
    """A gap in the UI coverage turns PASS into PASS+NOTES, never into FAIL."""
    return "PASS+NOTES" if label == "PASS" and unexplained(entries) else label


def summary_line(entries: list[dict[str, Any]] | None) -> str:
    if entries is None:
        return "UI: not proven, the verifier reported no UI coverage"
    if not entries:
        return "UI: no changed UI files"
    shown = sum(1 for entry in entries if entry["shown"])
    reasoned = sum(1 for entry in entries if not entry["shown"] and entry["reason"])
    line = f"UI: {shown} of {len(entries)} files shown, {reasoned} left out with a reason"
    missing = unexplained(entries)
    return f"{line}, ⚠️ {missing} without a reason" if missing else line


def _link(name: str, urls: dict[str, str]) -> str:
    return f"[{name}]({urls[name]})" if name in urls else f"`{name}`"


def links(reference: Any, urls: dict[str, str]) -> str:
    return ", ".join(_link(name, urls) for name in names(reference))


def coverage_table(entries: list[dict[str, Any]] | None, urls: dict[str, str]) -> str:
    """The section of the live comment: summary line, then one row per changed UI file."""
    line = summary_line(entries)
    if not entries:
        return f"**UI coverage** — {line}"
    rows = "\n".join(
        f"| {'🖼️' if entry['shown'] else '➖' if entry['reason'] else '⚠️'} | `{_cell(entry['file'])}` "
        f"| {', '.join(_link(name, urls) for name in entry['shown'])} | {_cell(entry['reason'])} |"
        for entry in entries
    )
    return f"**UI coverage** — {line}\n\n| | File | Shown in | Reason, if not |\n|---|---|---|---|\n{rows}"


def gallery(urls: dict[str, str]) -> str:
    """Every uploaded screenshot, folded."""
    if not urls:
        return ""
    shots = "\n\n".join(f"**{name}**\n\n![{name}]({url})" for name, url in urls.items())
    return f"<details><summary>🖼️ Screenshots ({len(urls)})</summary>\n\n{shots}\n\n</details>"


def _step_row(step: dict[str, Any], urls: dict[str, str]) -> str:
    """One row of the failed-step table: contract key, step, expected, observed, evidence."""
    proves = f"`{_cell(step['req'])}`" if step.get("req") else _cell(step.get("criterion"))
    return (
        f"| ❌ | {proves} | {_cell(step.get('step'))} | {_cell(step.get('expected'))} | {_cell(step.get('observed'))} "
        f"| {links(step.get('evidence'), urls)} |"
    )


def failed_steps(verdict: dict[str, Any] | None, urls: dict[str, str]) -> str:
    """The ❌ rows of the verdict's step table, so the reason sits next to the screenshots."""
    steps = [step for step in (verdict or {}).get("steps") or [] if isinstance(step, dict) and step.get("ok") is False]
    if not steps:
        return ""
    proves = "REQ" if any(step.get("req") for step in steps) else "Criterion"
    rows = "\n".join(_step_row(step, urls) for step in steps)
    return f"| | {proves} | Step | Expected | Observed | Evidence |\n|---|---|---|---|---|---|\n{rows}"


def body_section(
    entries: list[dict[str, Any]] | None,
    urls: dict[str, str],
    *,
    sha: str,
    comment_url: str,
    verdict: dict[str, Any] | None = None,
) -> str:
    """The description's part: verdict reason, failed steps, coverage line and each UI screenshot."""
    source = f"[live verification]({comment_url})" if comment_url else "live verification"
    parts = [SECTION_START, "## UI screenshots", f"{summary_line(entries)} · from the {source} of `{sha[:8]}`"]
    summary = str((verdict or {}).get("summary") or "").strip()
    if summary:
        parts.append(f"**Verdict:** {summary}")
    failed = failed_steps(verdict, urls)
    if failed:
        parts.append(failed)
    files_of: dict[str, list[str]] = {}
    for entry in entries or []:
        for name in entry["shown"]:
            files_of.setdefault(name, []).append(entry["file"])
    for name, files in files_of.items():
        caption = f"**{name}** — " + ", ".join(f"`{_cell(Path(file).name)}`" for file in files)
        image = f'<img src="{urls[name]}" alt="{name}" width="720">' if name in urls else "(not uploaded)"
        parts.append(f"{caption}\n\n{image}")
    parts.append(SECTION_END)
    return "\n\n".join(parts)


def with_section(body: str, section: str) -> str:
    """The PR body with the screenshot section replaced, or appended once."""
    pattern = re.compile(re.escape(SECTION_START) + r".*?" + re.escape(SECTION_END), re.DOTALL)
    if pattern.search(body):
        return pattern.sub(lambda _: section, body, count=1)
    return f"{body.rstrip()}\n\n{section}\n"
