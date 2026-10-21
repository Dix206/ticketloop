"""Subprocess helpers and logging inside the run container.

Everything the runner and its agents print goes to stdout. The supervisor streams that into
the job log on the host, which is also what the herdr mirror shows live.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path


class CommandError(RuntimeError):
    def __init__(self, cmd: Sequence[str], code: int, output: str) -> None:
        super().__init__(f"{' '.join(cmd)} exited {code}: {output[-2000:]}")
        self.cmd = list(cmd)
        self.code = code
        self.output = output


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    print(f"[{stamp}] [runner] {message}", flush=True)


def run(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        list(cmd),
        cwd=cwd,
        env={**os.environ, **(env or {})},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise CommandError(cmd, result.returncode, result.stdout + result.stderr)
    return result


def run_streamed(
    cmd: Sequence[str],
    *,
    cwd: Path,
    out_path: Path,
    env: Mapping[str, str] | None = None,
    timeout: int | None = None,
    render: Callable[[str], str | None] | None = None,
    unset: Sequence[str] = (),
) -> int:
    """Run `cmd`, echo its output live to stdout and keep a copy in `out_path`; exit code, 124 on timeout.

    With `render`, each line is echoed as `render` turns it (a JSON event into a readable line, or
    nothing); the copy keeps the raw line. `unset` names environment variables `cmd` must not see.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"\n$ {' '.join(cmd)[:300]}", flush=True)
    environment = {**os.environ, **(env or {})}
    for name in unset:
        environment.pop(name, None)
    process = subprocess.Popen(
        list(cmd),
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        try:
            os.killpg(process.pid, 9)
        except ProcessLookupError:
            pass

    timer = threading.Timer(timeout, _kill) if timeout else None
    if timer:
        timer.start()
    try:
        assert process.stdout is not None
        with out_path.open("ab") as copy:
            for line in process.stdout:
                copy.write(line)
                if render is None:
                    sys.stdout.buffer.write(line)
                else:
                    shown = render(line.decode("utf-8", errors="replace"))
                    if shown:
                        sys.stdout.write(shown + "\n")
                sys.stdout.flush()
        process.wait()
    finally:
        if timer:
            timer.cancel()
    if timed_out.is_set():
        print(f"\n[runner] timeout after {timeout}s", flush=True)
        return 124
    return process.returncode


def tail(path: Path, max_chars: int = 60_000) -> str:
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) <= max_chars:
        return text
    return "...[truncated]\n" + text[-max_chars:]
