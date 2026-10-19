"""Entry point: python3 -m ticketloop {bootstrap,build-image,tick,job,status}."""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
import uuid

from ticketloop import config as config_module
from ticketloop import coordination, deploy, flows, jobs, sandbox, snapshot, timeline
from ticketloop.github import GitHub
from ticketloop.model import NEEDS_HUMAN, Action
from ticketloop.shell import log
from ticketloop.tick import tick


def _bootstrap(cfg: config_module.Config) -> int:
    created = GitHub(cfg.repo).ensure_labels()
    for directory in (cfg.logs_dir, cfg.state_dir, cfg.runs_dir):
        directory.mkdir(parents=True, exist_ok=True)
    print(f"labels created: {', '.join(created) or 'none (all present)'}")
    problems = sandbox.isolation_problems(cfg)
    for problem in problems:
        print(f"ISOLATION: {problem}", file=sys.stderr)
    print("run containers: " + ("FAILED" if problems else f"ok ({cfg.run_runtime}, {cfg.run_network}, {cfg.run_image})"))
    return 1 if problems else 0


def _status(cfg: config_module.Config) -> int:
    snap = snapshot.build(GitHub(cfg.repo), cfg, jobs.live_jobs())
    pool_dir = coordination.directory()
    pool = coordination.read_pool(pool_dir, jobs.PROJECT, now=time.time(), live_units=jobs.live_jobs)
    _, projects = coordination.read_settings(pool_dir, jobs.PROJECT)
    print(
        f"live jobs ({len(snap.live_jobs)} + {pool.other_live} of other projects / {pool.slots} slots"
        f" shared by {', '.join(projects)}): {', '.join(sorted(snap.live_jobs)) or '-'}"
    )
    for rival in pool.rivals:
        print(f"waiting in {rival.project}: {rival.count} in-flight job(s) since {time.strftime('%H:%M', time.localtime(rival.since))}")
    containers = sandbox.live_containers()
    print(f"run containers: {', '.join(sorted(containers)) or '-'}{'' if cfg.prewarm else ' (prewarm off)'}")
    for ticket in snap.tickets:
        blockers = f" blocked by {list(ticket.open_blockers)}" if ticket.open_blockers else ""
        error = f" CONTRACT: {ticket.contract_error}" if ticket.contract_error else ""
        print(f"ticket #{ticket.number} {sorted(ticket.issue.labels)} → {ticket.epic_branch or cfg.develop}{blockers}{error}")
    for pr in snap.pull_requests:
        print(f"pr #{pr.number} {pr.head} → {pr.base} mergeable={pr.mergeable_state} review={pr.review_state} {pr.marker}")
    for epic in snap.epics:
        print(
            f"epic #{epic.number} {epic.branch} subs {epic.total_sub_issues - epic.open_sub_issues}/{epic.total_sub_issues}"
            f" pr={epic.pr.number if epic.pr else '-'} checks={epic.checks} {epic.marker}"
        )
    return 0


def _job(cfg: config_module.Config, kind: str, target: int, extra: dict) -> int:
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    ctx = flows.Context(config=cfg, github=GitHub(cfg.repo), run_id=run_id, deadline=time.monotonic() + jobs.runtime_max_sec(kind, cfg))
    log(f"job {kind} #{target} run {run_id}")
    handlers = {
        "implement": lambda: flows.implement(ctx, target),
        "review": lambda: flows.review(ctx, target),
        "review-fix": lambda: flows.review_fix(ctx, target),
        "resolve": lambda: flows.resolve(ctx, target),
        "epic-finish": lambda: flows.epic_finish(ctx, target),
        "epic-fix": lambda: flows.epic_fix(ctx, target, extra.get("red", [])),
        "pr-finish": lambda: flows.pr_finish(ctx, target),
        "pr-fix": lambda: flows.pr_fix(ctx, target, extra.get("red", [])),
        "epic-sync": lambda: flows.epic_sync(ctx, target),
        "live-verify": lambda: flows.live_verify(ctx, target),
        "epic-describe": lambda: flows.epic_describe(ctx, target),
        "pr-describe": lambda: flows.pr_describe(ctx, target),
        "pr-live-verify": lambda: flows.pr_live_verify(ctx, target),
    }
    started, crashed = time.time(), False
    try:
        handlers[kind]()
    except Exception:
        crashed = True
        # A crashed job must not be restarted by every tick: park the target for a human.
        # implement handles its own crash (agent:blocked + postmortem) before re-raising.
        if kind != "implement":
            ctx.github.add_labels(target, NEEDS_HUMAN)
            ctx.github.comment(
                target,
                f"💥 Job `{kind}` (Run `{run_id}`) ist abgestürzt.\n\n```text\n{traceback.format_exc()[-4000:]}\n```",
            )
        raise
    finally:
        item = timeline.entry(
            kind=kind,
            started=started,
            ended=time.time(),
            result=ctx.result if ctx.result and not crashed else timeline.default_result(ctx.runs, crashed),
            runs=ctx.runs,
        )
        timeline.record(ctx.github, kind=kind, target=target, item=item)
        jobs.follow_up(Action(kind, target).job_id)
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ticketloop")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("bootstrap", help="create labels and directories, check the run-container setup (idempotent)")
    build_parser = commands.add_parser(
        "build-image", help="build the run image from origin/develop now (ticks deploy develop by themselves)"
    )
    build_parser.add_argument("--deploy", metavar="SHA", help="build SHA under the staged tag (what the veridu-deploy unit runs)")
    tick_parser = commands.add_parser("tick", help="one supervisor tick")
    tick_parser.add_argument("--dry-run", action="store_true", help="decide and print, change nothing")
    tick_parser.add_argument("--finished", help="job id whose end started this tick (set by the job itself)")
    commands.add_parser("status", help="print the snapshot the next tick would decide on")
    job_parser = commands.add_parser("job", help="run one job in the foreground (normally via systemd-run)")
    job_parser.add_argument("kind")
    job_parser.add_argument("target", type=int)
    job_parser.add_argument("--extra", default="{}")
    args = parser.parse_args(argv)

    cfg = config_module.load()
    if args.command == "bootstrap":
        sys.exit(_bootstrap(cfg))
    if args.command == "build-image":
        sys.exit(deploy.build_staged(cfg, args.deploy) if args.deploy else deploy.build_image(cfg, cfg.run_image))
    if args.command == "status":
        sys.exit(_status(cfg))
    if args.command == "tick":
        tick(cfg, dry_run=args.dry_run, finished=args.finished)
        sys.exit(0)
    sys.exit(_job(cfg, args.kind, args.target, json.loads(args.extra)))
