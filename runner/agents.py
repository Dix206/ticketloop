"""How a role agent is started inside the run container. The only module that knows opencode and Claude Code.

Both run headless; their output streams into the job log (and so into the herdr mirror on
the host) and is kept per call under the job directory for verdict parsing.

A prompt travels as one argv string, which Linux caps at 128 KiB (MAX_ARG_STRLEN). A larger
one goes into a file inside the workspace's git directory (readable by every role, the
read-only reviewer included, and never committed) and the agent is told to read it.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from runner.shell import run_streamed, tail

RUNNER_DIR = Path(__file__).resolve().parent
PLAYWRIGHT_MCP_CONFIG = RUNNER_DIR / "mcp" / "playwright.json"
PROMPT_INLINE_MAX = 100_000


def scratch_dir(workspace: Path) -> Path:
    """Files for the agents next to the code but outside the commit: <workspace>/.git/veridu-runner."""
    directory = workspace / ".git" / "veridu-runner"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@dataclass(frozen=True)
class AgentResult:
    exit_code: int
    output: str


@dataclass(frozen=True)
class Agents:
    job_dir: Path
    claude_model: str
    timeout_sec: int

    def opencode(
        self, *, agent: str, prompt: str, workspace: Path, read_only: bool = False, model: str | None = None
    ) -> AgentResult:
        cmd = ["opencode", "run", "--agent", agent, "--dir", str(workspace)]
        if model:
            cmd += ["--model", model]
        if not read_only:
            # The reviewer must hit its permission denies, so it never gets this flag.
            cmd.append("--dangerously-skip-permissions")
        cmd.append(self._deliverable(prompt, workspace, name=agent))
        return self._headless(cmd, workspace, name=agent)

    def claude(self, *, prompt: str, workspace: Path, evidence_dir: Path | None = None) -> AgentResult:
        """Claude Code headless. With evidence_dir, also the Playwright MCP browser writing there."""
        prompt = self._deliverable(prompt, workspace, name="claude")
        cmd = ["claude", "-p", prompt, "--model", self.claude_model, "--dangerously-skip-permissions"]
        env = {}
        if evidence_dir is not None:
            cmd += ["--mcp-config", str(PLAYWRIGHT_MCP_CONFIG)]
            env["VERIFY_EVIDENCE_DIR"] = str(evidence_dir)
        return self._headless(cmd, workspace, name="claude", env=env)

    def _deliverable(self, prompt: str, workspace: Path, *, name: str) -> str:
        """The prompt itself, or for an oversized one the instruction to read it from a file."""
        if len(prompt.encode("utf-8")) <= PROMPT_INLINE_MAX:
            return prompt
        path = scratch_dir(workspace) / f"prompt-{name}.{time.time_ns()}.md"
        path.write_text(prompt, encoding="utf-8")
        return f"Your full task is too large to pass inline. Read the file `{path}` completely and follow it exactly."

    def _headless(self, cmd: list[str], workspace: Path, *, name: str, env: dict[str, str] | None = None) -> AgentResult:
        out_path = self.job_dir / f"agent-{name}.{int(time.time())}.out"
        code = run_streamed(cmd, cwd=workspace, out_path=out_path, env=env, timeout=self.timeout_sec)
        return AgentResult(exit_code=code, output=tail(out_path, 200_000))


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
