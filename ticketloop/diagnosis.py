"""The diagnosis of a `fix` ticket: how far the implementer could prove the defect, and what it found.

The implementer of a `fix` ticket writes `diagnosis.md` into its job directory (runner/prompts,
`tasks.DIAGNOSIS_FILE`), which comes back with the job's other files. Its first line names the
evidence, from strong to weak:

- `reproduced`: the defect was reproduced in the running app, and a test was red before the fix.
- `test`: a test reproduces the defect and was red before the fix; the app did not show it.
- `suspected`: neither: the cause and the fix are the implementer's suspicion.

A `suspected` fix opens no pull request: the supervisor pushes the branch, comments the diagnosis
with the diff and hands the ticket to a human. A human who sets `agent:ready` again releases the
fix; the next run continues on that branch, reads the diagnosis and the human's answers, and its
pull request carries the label `UNVERIFIED`. The file is container output: it is read as text
and posted, never run.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FILE = "diagnosis.md"
# The comment that carries a diagnosis starts with this tag; the reviewer, the verifier and a resumed run look it up.
TAG = "<!-- ticketloop:diagnosis -->"
REPRODUCED = "reproduced"
TEST = "test"
SUSPECTED = "suspected"
LEVELS = (REPRODUCED, TEST, SUSPECTED)
MEANING = {
    REPRODUCED: "reproduced in the running app, and a test was red before the fix",
    TEST: "reproduced by a test that was red before the fix, not in the running app",
    SUSPECTED: "not reproduced: the cause and the fix are a suspicion",
}
_EVIDENCE = re.compile(r"^\s*evidence\s*:\s*`?([a-z]+)`?", re.IGNORECASE | re.MULTILINE)
_LIMIT = 20_000
_DIFF_LIMIT = 30_000


@dataclass(frozen=True)
class Diagnosis:
    evidence: str
    text: str

    @property
    def suspected(self) -> bool:
        return self.evidence == SUSPECTED


def read(job_dir: Path) -> Diagnosis | None:
    """The diagnosis a run left, or None. Without a readable evidence line it counts as `suspected`: unproven."""
    path = job_dir / FILE
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace").strip()[:_LIMIT]
    if not text:
        return None
    match = _EVIDENCE.search("\n".join(text.splitlines()[:10]))
    evidence = match.group(1).lower() if match else ""
    return Diagnosis(evidence=evidence if evidence in LEVELS else SUSPECTED, text=text)


def _fence(text: str, language: str, limit: int) -> str:
    cut = text if len(text) <= limit else text[:limit] + "\n… (cut)"
    return f"```{language}\n{cut.replace('```', "'''")}\n```"


def held_comment(found: Diagnosis, *, branch: str, diff: str, run_id: str, ready: str, needs_human: str) -> str:
    """The comment of a `suspected` fix: the diagnosis, the diff on its branch, and how a human releases it."""
    return (
        f"{TAG}\n🩺 **Diagnosis without proof** (run `{run_id}`): the defect was not reproduced, so no pull request was opened. "
        f"The suspected fix is on `{branch}`; the gate is green on it.\n\n"
        f"{found.text}\n\n<details><summary>Diff of the suspected fix</summary>\n\n{_fence(diff, 'diff', _DIFF_LIMIT)}\n\n</details>\n\n"
        f"To release the fix: answer here if you know more, then remove `{needs_human}` and set `{ready}`. The next run "
        f"continues on `{branch}` with this diagnosis and your answers, and its pull request is marked unverified. "
        "To drop it, close the issue."
    )


def proven_comment(found: Diagnosis, *, run_id: str, pr: int) -> str:
    """The comment of a fix that opened its pull request: the diagnosis, for the reviewer and the verifier."""
    return f"{TAG}\n🩺 **Diagnosis** (run `{run_id}`, PR #{pr}): {MEANING[found.evidence]}.\n\n{found.text}"


def latest(comments: Sequence[dict[str, Any]]) -> str:
    """The text of the last diagnosis comment, without its tag; "" when there is none."""
    for item in reversed(comments):
        body = str(item.get("body") or "")
        if body.startswith(TAG):
            return body[len(TAG) :].strip()
    return ""


def resume_text(comments: Sequence[dict[str, Any]], trusts: Callable[[str], bool]) -> str:
    """For a released fix: its last diagnosis, and what people who may write to the repository answered below it.

    Anyone may comment on an issue; only answers of trusted logins reach the agent (GitHub.trusts)."""
    start = next((index for index in range(len(comments) - 1, -1, -1) if str(comments[index].get("body") or "").startswith(TAG)), None)
    if start is None:
        return ""
    parts = [str(comments[start].get("body") or "")[len(TAG) :].strip()]
    for item in comments[start + 1 :]:
        login = str((item.get("user") or {}).get("login") or "")
        body = str(item.get("body") or "").strip()
        if body and not body.startswith("<!--") and trusts(login):
            parts.append(f"**Answer by @{login}:**\n\n{body}")
    return "\n\n---\n\n".join(parts)[-_LIMIT:]
