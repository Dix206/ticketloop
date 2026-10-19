"""Subprocess helpers and logging."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path


class CommandError(RuntimeError):
    def __init__(self, cmd: Sequence[str], code: int, output: str) -> None:
        super().__init__(f"{' '.join(cmd)} exited {code}: {output[-2000:]}")
        self.cmd = list(cmd)
        self.code = code
        self.output = output


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    print(f"[{stamp}] {message}", file=sys.stderr, flush=True)


def run(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    input_text: str | None = None,
    timeout: int | None = None,
    inherit_env: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **(env or {})} if inherit_env else dict(env or {})
    result = subprocess.run(
        list(cmd),
        cwd=cwd,
        env=merged_env,
        input=input_text,
        stdin=None if input_text is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise CommandError(cmd, result.returncode, result.stdout + result.stderr)
    return result


def run_logged(
    cmd: Sequence[str],
    *,
    cwd: Path,
    log_path: Path,
    env: Mapping[str, str] | None = None,
    timeout: int | None = None,
    inherit_env: bool = True,
) -> int:
    """Stream a long command into a log file; return its exit code (124 on timeout)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    merged_env = {**os.environ, **(env or {})} if inherit_env else dict(env or {})
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n$ {' '.join(cmd)}\n")
        handle.flush()
        try:
            return subprocess.run(
                list(cmd),
                cwd=cwd,
                env=merged_env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            ).returncode
        except subprocess.TimeoutExpired:
            handle.write(f"\n[supervisor] timeout after {timeout}s\n")
            return 124


def tail(path: Path, max_chars: int = 60_000) -> str:
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) <= max_chars:
        return text
    return "...[truncated]\n" + text[-max_chars:]
