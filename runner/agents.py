"""How a role agent is started inside the run container. The only module that knows opencode and Claude Code.

Both run headless with structured output (JSON, one event per line). runner/telemetry.py reads
it as it comes: readable lines go into the job log (and so into the live log on the host), the
agent's own words back to the task for its verdict, and what the call used and did (tokens, tool
calls, refusals, the transcript headed by the full prompt) into files next to the raw stream under the job directory, for
the monitoring stack (ADR-0009).

A prompt travels as one argv string, which Linux caps at 128 KiB (MAX_ARG_STRLEN). A larger
one goes into a file inside the workspace's git directory (readable by every role, the
read-only reviewer included, and never committed) and the agent is told to read it.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from runner.shell import run_streamed
from runner.telemetry import Reader

RUNNER_DIR = Path(__file__).resolve().parent
PLAYWRIGHT_MCP_CONFIG = RUNNER_DIR / "mcp" / "playwright.json"
PROMPT_INLINE_MAX = 100_000
# Model credentials of the other CLIs (run.env, in every container process's environment).
# opencode logs in with its own auth file and must not hand them to the commands its agents run.
FOREIGN_CREDENTIALS = ("CLAUDE_CODE_", "ANTHROPIC_")


def scratch_dir(workspace: Path) -> Path:
    """Files for the agents next to the code but outside the commit: <workspace>/.git/ticketloop-runner."""
    directory = workspace / ".git" / "ticketloop-runner"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@dataclass(frozen=True)
class AgentResult:
    exit_code: int
    # The agent's own words and errors: what the verdict and the rate-limit check read.
    output: str
    # What the call used and did (telemetry.Reader.usage); empty for a call that never ran.
    usage: dict[str, Any] = field(default_factory=dict)
    # The call's transcript (one JSON entry per line), relative to the job directory.
    transcript: str = ""


def is_claude_model(model: str) -> bool:
    """Claude Code's models carry no provider prefix (`opus`); an opencode model names its provider (`anthropic/...`)."""
    return bool(model) and "/" not in model


@dataclass(frozen=True)
class Agents:
    job_dir: Path
    timeout_sec: int
    # The model per role (project.yaml `models`); opencode reads its roles' from the role file, Claude Code's is passed on the command line.
    models: Mapping[str, str] = field(default_factory=dict)

    def opencode(self, *, agent: str, prompt: str, workspace: Path, read_only: bool = False, model: str | None = None) -> AgentResult:
        cmd = ["opencode", "run", "--format", "json", "--agent", agent, "--dir", str(workspace)]
        if model:
            cmd += ["--model", model]
        role = agent.removeprefix("ticketloop-")
        if not read_only:
            # The reviewer must hit its permission denies, so it never gets this flag.
            cmd.append("--dangerously-skip-permissions")
        cmd.append(self._deliverable(prompt, workspace, name=agent))
        reader = Reader("opencode", model=model or str(self.models.get(role) or ""), role=role)
        reader.prompt(prompt)
        unset = [name for name in os.environ if name.startswith(FOREIGN_CREDENTIALS)]
        return self._headless(cmd, workspace, name=agent, reader=reader, unset=unset)

    def claude(self, *, role: str, prompt: str, workspace: Path, evidence_dir: Path | None = None, model: str | None = None) -> AgentResult:
        """Claude Code headless as `role` (branch_reviewer, verifier, describer; its model from `models`). With evidence_dir, also the Playwright MCP browser writing there."""
        model = model or str(self.models[role])
        cmd = [
            "claude",
            "-p",
            self._deliverable(prompt, workspace, name=role),
            "--model",
            model,
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        env = {}
        if evidence_dir is not None:
            cmd += ["--mcp-config", str(PLAYWRIGHT_MCP_CONFIG)]
            env["VERIFY_EVIDENCE_DIR"] = str(evidence_dir)
        reader = Reader("claude", model=model, role=role)
        reader.prompt(prompt)
        return self._headless(cmd, workspace, name=role, env=env, reader=reader)

    def _deliverable(self, prompt: str, workspace: Path, *, name: str) -> str:
        """The prompt itself, or for an oversized one the instruction to read it from a file."""
        if len(prompt.encode("utf-8")) <= PROMPT_INLINE_MAX:
            return prompt
        path = scratch_dir(workspace) / f"prompt-{name}.{time.time_ns()}.md"
        path.write_text(prompt, encoding="utf-8")
        return f"Your full task is too large to pass inline. Read the file `{path}` completely and follow it exactly."

    def _headless(
        self, cmd: list[str], workspace: Path, *, name: str, reader: Reader, env: dict[str, str] | None = None, unset: Sequence[str] = ()
    ) -> AgentResult:
        stem = f"agent-{name}.{time.time_ns()}"
        started = time.monotonic()
        code = run_streamed(
            cmd, cwd=workspace, out_path=self.job_dir / f"{stem}.jsonl", env=env, timeout=self.timeout_sec, render=reader.line, unset=unset
        )
        transcript = self.job_dir / f"{stem}.transcript.jsonl"
        transcript.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in reader.transcript), encoding="utf-8")
        usage = reader.usage(seconds=time.monotonic() - started, exit_code=code)
        return AgentResult(exit_code=code, output=reader.text[-200_000:], usage=usage, transcript=transcript.name)


# What opencode and Claude Code print when the provider refuses for quota reasons.
_RATE_LIMIT = re.compile(
    r"rate[ _-]?limit|too many requests|\b429\b|usage limit|quota (?:exceeded|reached)|limit reached|resets? at",
    re.IGNORECASE,
)


def hit_rate_limit(result: AgentResult) -> bool:
    """A failed agent run whose last output names a quota: infrastructure, not the ticket's fault."""
    return result.exit_code != 0 and bool(_RATE_LIMIT.search(result.output[-4000:]))


_JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def last_json_block(text: str) -> dict | None:
    """The role prompts end with a fenced JSON verdict; take the last one that parses."""
    for candidate in reversed(_JSON_BLOCK.findall(text)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None
