"""Entry point inside the run container: python3 -m runner <kind> [--context /job/context.json].

Exit code 0 means a result was written, whatever it says; anything else is a runner crash
and the supervisor treats the job as an infra failure.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from runner import jobs
from runner.shell import log


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="runner")
    parser.add_argument("kind", choices=sorted(jobs.HANDLERS))
    parser.add_argument("--context", type=Path, default=jobs.JOB_DIR / "context.json")
    args = parser.parse_args(argv)

    job = jobs.load(args.context)
    if job.kind != args.kind:
        sys.exit(f"context is for {job.kind!r}, not {args.kind!r}")
    log(f"{job.kind} run {job.run_id}")
    try:
        result = jobs.execute(job)
    except Exception:
        result = jobs.Result(ok=False, kind="crash", detail=traceback.format_exc()[-8000:])
    jobs.write_result(result, job.job_dir / "result.json")
    log(f"result: {'ok' if result.ok else result.kind} (commits ahead: {result.commits})")


if __name__ == "__main__":
    main()
