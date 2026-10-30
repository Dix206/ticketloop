"""One container run of a job: the runner's primitives, called one by one in one box.

The executor (flow.py) runs a job's flow on the supervisor; every step that needs the
workspace calls a primitive here (`docker exec … python3 -m runner <primitive>`). Each call gets
its own input and output file under /job/steps; the run's context (/job/context.json) and
its /job directory are shared by all of them and collected on the host when the run ends.

A run has the time one runner call had before (`agent_timeout_sec * 3`): every primitive gets
what is left of it, and a primitive that ends without an output is an infra failure.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ticketloop import observe, sandbox
from ticketloop.shell import tail


class PrimitiveError(Exception):
    """A primitive failed: `infra` (a command that is not the agent's code, a killed run) or `crash` (a bug)."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"{kind}: {detail[-500:]}")
        self.kind = kind
        self.detail = detail


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_check(item: Any) -> bool:
    return isinstance(item, dict) and isinstance(item.get("check"), str) and _number(item.get("sec")) and item["sec"] >= 0


def _check(item: dict[str, Any]) -> dict[str, Any]:
    """One timed check as the observers get it: the names and numbers they know, each cut to size."""
    checked: dict[str, Any] = {"check": item["check"][:40], "app": str(item.get("app") or "")[:40], "sec": float(item["sec"])}
    for key, limit in (("command", 300), ("mode", 20), ("why", 300)):
        if isinstance(item.get(key), str) and item[key]:
            checked[key] = item[key][:limit]
    for key in ("exit_code", "files", "suites", "shards"):
        if _number(item.get(key)):
            checked[key] = int(item[key])
    if isinstance(item.get("ok"), bool):
        checked["ok"] = item["ok"]
    return checked


@dataclass
class Segment:
    box: sandbox.Box
    job_dir: Path
    log_path: Path
    # time.monotonic() at which the run's time is spent.
    deadline: float
    calls: int = 0
    project: str = ""
    # The project sends its agents' transcripts to the monitoring stack (project.yaml `monitoring`).
    transcripts: bool = True
    # Each agent call of this run as it reported itself (runner/telemetry.Reader.usage): for the
    # commits' trailers and the PR's provenance. Untrusted beyond its types.
    agents: list[dict[str, Any]] = field(default_factory=list)

    def call(self, primitive: str, **payload: Any) -> dict[str, Any]:
        """Run one primitive; its output, or PrimitiveError."""
        self.calls += 1
        stem = f"{self.calls:03d}-{primitive}"
        steps = self.job_dir / "steps"
        steps.mkdir(parents=True, exist_ok=True)
        source = steps / f"{stem}.json"
        source.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        inside = f"{sandbox.CONTAINER_JOB_DIR}/steps/{stem}"
        left = int(self.deadline - time.monotonic())
        if left <= 0:
            raise PrimitiveError("infra", f"the container run's time was spent before `{primitive}`\n{tail(self.log_path, 4000)}")
        sandbox.put_file(self.box, source, f"{inside}.json")
        code = sandbox.run_primitive(
            self.box, primitive, input_path=f"{inside}.json", output_path=f"{inside}.out.json", log_path=self.log_path, timeout=left
        )
        text = sandbox.read_file(self.box, f"{inside}.out.json")
        try:
            raw = json.loads(text) if text else None
        except json.JSONDecodeError:
            raw = None
        if not isinstance(raw, dict):
            raise PrimitiveError("infra", f"runner {primitive} exited {code} without a result\n{tail(self.log_path, 4000)}")
        error = raw.get("error")
        if error:
            raise PrimitiveError("crash" if error == "crash" else "infra", str(raw.get("detail") or ""))
        if primitive == "agent" and isinstance(raw.get("usage"), dict) and raw["usage"]:
            self._agent_ended(raw)
        elif isinstance(raw.get("steps"), list):
            self._checks_ended(raw["steps"])
        return raw

    def _checks_ended(self, steps: list[Any]) -> None:
        """How long each check of a gate primitive took, for the observers. Reported by the run: only names and seconds get through."""
        checks = [_check(item) for item in steps if _valid_check(item)]
        if checks:
            observe.emit("checks.ended", self.project, checks=checks)

    def _agent_ended(self, raw: dict[str, Any]) -> None:
        """What the agent call used and did, for the observers (ADR-0009). Reported by the run: never trusted beyond its types."""
        name = Path(str(raw.get("transcript") or "")).name
        self.agents.append(raw["usage"])
        observe.emit(
            "agent.ended",
            self.project,
            usage=raw["usage"],
            # Under /job in the container; on the host once the run's /job is collected (flows.run_step).
            transcript=self.job_dir / name if name else None,
            transcripts=self.transcripts,
            log_dir=self.log_path.parent,
        )

    def note(self, message: str) -> None:
        """A line in the job's log (and so in Grafana's live log), next to the runner's own."""
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] [ticketloop] {message}\n")
