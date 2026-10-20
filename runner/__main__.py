"""Entry point inside the run container: python3 -m runner <primitive> --input FILE --output FILE.

Exit code 0 means an output was written, whatever it says. A primitive that fails writes
`{"error": "infra" | "crash", "detail": ...}`: `infra` for a command that is not the agent's
code failing (clone, install, compose), `crash` for a bug. No output at all (killed, timed out)
is an infra failure on the supervisor's side.
"""

from __future__ import annotations

import argparse
import json
import os
import traceback
from pathlib import Path
from typing import Any

from runner import context, primitives
from runner import project as P
from runner.shell import CommandError, log


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="runner")
    parser.add_argument("primitive", choices=sorted(primitives.PRIMITIVES))
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--context", type=Path, default=context.JOB_DIR / "context.json")
    args = parser.parse_args(argv)

    job = context.load(args.context)
    P.set_active(job.project)
    # Inherited by the gate's checks and by every agent's own test runs.
    os.environ.update({**job.project.gate_env, "TEST_TIMEOUT_FACTOR": str(job.settings.get("test_timeout_factor", 3))})
    payload = json.loads(args.input.read_text(encoding="utf-8"))
    log(f"{job.kind} run {job.run_id}: {args.primitive}")
    result: dict[str, Any]
    try:
        result = primitives.PRIMITIVES[args.primitive](job, payload)
    except CommandError as error:
        result = {"error": "infra", "detail": str(error)}
    except Exception:
        result = {"error": "crash", "detail": traceback.format_exc()[-8000:]}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
