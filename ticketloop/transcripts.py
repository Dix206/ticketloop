"""The agents' transcripts for the monitoring stack (ADR-0009): redacted on the host, then a file Alloy sends to Loki.

The runner writes each agent call's transcript (one entry per text, tool call, tool result,
refusal and error; runner/telemetry.py) under the container's /job. It reaches the host with the
rest of /job when the container run ends (flows.run_step collects it before `segment.ended`), so
an agent call (`agent.ended`) is only noted, and its transcript written at the end of the run, or
of the job should the run not end cleanly.

Each entry becomes one JSON line in `<logs>/transcripts/<key>.<run>.jsonl`, with the trace and
span id of its agent call (tracing.last_agent_ids), the run, role, model and the time the runner
saw the entry (`ts`). Before it is
written, every value from the model credentials file (run.env), and anything shaped like a
token, a key or a password, is replaced by `[redacted]`. A project with `monitoring.transcripts:
false` writes nothing. The transcript comes from the untrusted run: it is data, never read back
into the loop. Writing never fails the loop.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ticketloop.shell import log

REDACTED = "[redacted]"
# Shapes of secrets, whatever their source: provider keys, GitHub tokens, JWTs, private keys,
# and the value of an assignment whose name says secret.
PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL),
]
ASSIGNMENT = re.compile(
    r"""(?P<key>\b[A-Za-z0-9_.\-]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL)[A-Za-z0-9_.\-]*\b["']?\s*[:=]\s*)(?P<value>"[^"\n]*"|'[^'\n]*'|[^\s,;}\]]+)""",
    re.IGNORECASE,
)
# A credential this short would mask ordinary words.
MIN_KNOWN = 8


def known_secrets() -> list[str]:
    """The values of the model credentials file every run gets (config.CoreConfig.run_env_file)."""
    root = Path(os.environ.get("TICKETLOOP_ROOT", "").strip() or "/opt/ticketloop")
    path = Path(os.environ.get("TICKETLOOP_RUN_ENV_FILE", "").strip() or root / "run.env")
    values = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                value = line.split("=", 1)[1].strip().strip("'\"")
                if len(value) >= MIN_KNOWN:
                    values.append(value)
    except OSError:
        pass
    return sorted(values, key=len, reverse=True)


def redact(text: str, known: list[str]) -> str:
    for value in known:
        text = text.replace(value, REDACTED)
    for pattern in PATTERNS:
        text = pattern.sub(REDACTED, text)
    return ASSIGNMENT.sub(lambda m: m.group("key") + REDACTED, text)


@dataclass(frozen=True)
class _Call:
    transcript: Path
    log_dir: Path
    trace_id: str
    span_id: str
    role: str
    model: str


@dataclass
class _Job:
    project: str
    run_id: str
    kind: str
    pending: list[_Call]


_current: _Job | None = None


def _write(job: _Job) -> None:
    known = known_secrets()
    for call in job.pending:
        if not call.transcript.is_file():
            continue
        target = call.log_dir / "transcripts" / f"{call.transcript.parent.name}.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        with call.transcript.open(encoding="utf-8", errors="replace") as source, target.open("a", encoding="utf-8") as out:
            for raw in source:
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                line = {
                    "trace_id": call.trace_id,
                    "span_id": call.span_id,
                    "run": job.run_id,
                    "kind": job.kind,
                    "role": call.role,
                    "model": call.model,
                    "ts": float(entry.get("ts") or 0),
                    "entry": str(entry.get("kind") or ""),
                    "tool": str(entry.get("tool") or ""),
                    "text": redact(str(entry.get("text") or ""), known),
                }
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
    job.pending.clear()


def job_observer(event: Any) -> None:
    """Registered in observe.py after tracing.job_observer, whose agent span ids it records."""
    global _current
    attrs = event.attrs
    if event.name == "job.started":
        _current = _Job(project=event.project, run_id=str(attrs.get("run_id", "")), kind=str(attrs.get("kind", "")), pending=[])
        return
    job = _current
    if job is None:
        return
    if event.name == "agent.ended":
        transcript, log_dir = attrs.get("transcript"), attrs.get("log_dir")
        if not attrs.get("transcripts", True) or not isinstance(transcript, Path) or not isinstance(log_dir, Path):
            return
        usage = attrs.get("usage") or {}
        from ticketloop import tracing  # tracing redacts with this module

        trace_id, span_id = tracing.last_agent_ids()
        job.pending.append(
            _Call(transcript, log_dir, trace_id, span_id, role=str(usage.get("role") or ""), model=str(usage.get("model") or ""))
        )
    elif event.name in ("segment.ended", "job.ended"):
        try:
            _write(job)
        except OSError as error:
            log(f"transcripts not written: {error!r}")
        if event.name == "job.ended":
            _current = None
