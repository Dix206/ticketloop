"""Entry point: python3 -m ticketloop {tick,job,status,snapshot,validate,graph,bootstrap,build-image,prices,migrate-issue-types}."""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
import uuid
from pathlib import Path

from ticketloop import config as config_module
from ticketloop import deploy, flows, issue_types, jobs, observe, pool, prices, project, projects, provenance, sandbox, snapshot, tracing
from ticketloop.github import GitHub
from ticketloop.model import NEEDS_HUMAN, Action
from ticketloop.shell import log
from ticketloop.tick import tick
from ticketloop.workspace import WorkflowScopeRejected


def _bootstrap(core: config_module.CoreConfig) -> int:
    for directory in (core.logs_dir, core.state_dir, core.registry_dir):
        directory.mkdir(parents=True, exist_ok=True)
    configs, problems = projects.load_all(core)
    failed = bool(problems)
    for problem in problems:
        print(f"PROJECT {problem.name}: {problem.reason}", file=sys.stderr)
    for cfg in configs:
        for directory in (cfg.logs_dir, cfg.state_dir, cfg.runs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        github = GitHub(cfg.repo, cfg.token)
        created = github.ensure_labels()
        print(f"{cfg.project}: labels created: {', '.join(created) or 'none (all present)'}")
        missing = issue_types.missing(github)
        if missing:
            print(f"{cfg.project}: ISSUE TYPES missing in the organization: {', '.join(missing)} ({issue_types.HOW_TO})", file=sys.stderr)
        else:
            print(f"{cfg.project}: issue types ok")
        failed = failed or bool(missing)
        isolation = sandbox.isolation_problems(cfg)
        for line in isolation:
            print(f"{cfg.project}: ISOLATION: {line}", file=sys.stderr)
        print(
            f"{cfg.project}: run containers " + ("FAILED" if isolation else f"ok ({cfg.run_runtime}, {cfg.run_network}, {cfg.run_image})")
        )
        failed = failed or bool(isolation)
    return 1 if failed else 0


def _migrate_issue_types(repo: str, apply: bool) -> int:
    """Once per repository (ADR-0015): carry `- type:` and `- epic:` over to GitHub's issue types."""
    github = GitHub(repo)
    missing = issue_types.missing(github)
    if missing:
        print(f"{repo}: issue types missing: {', '.join(missing)} ({issue_types.HOW_TO})", file=sys.stderr)
        return 1
    if apply:
        github.ensure_labels()
    changes = issue_types.migrate(github, apply=apply)
    for change in changes:
        extra = f" + label {change.label}" if change.label else ""
        state = f"SKIPPED: {change.problem}" if change.problem else ("done" if apply else "would set")
        print(f"#{change.number} → {change.issue_type or '?'}{extra}: {state} ({change.title})")
    print(f"{len(changes)} issue(s){'' if apply else ', nothing changed (dry run; --apply to change them)'}")
    return 1 if any(change.problem for change in changes) else 0


def _prices(core: config_module.CoreConfig) -> int:
    """Update `<root>/prices.yaml` from models.dev for the models the projects use (prices.py)."""
    configs, problems = projects.load_all(core, fetch=False)
    for problem in problems:
        log(f"project {problem.name} skipped: {problem.reason}")
    names = {name for cfg in configs for name in (cfg.spec.models.spec(role).model for role in project.ROLE_AGENTS) if "/" in name}
    found = prices.from_catalogue(prices.fetch(), names)
    target = prices.write(core.root, found, keep=prices.load(core.root))
    for name in sorted(names - set(found)):
        print(f"no price for {name} at {prices.SOURCE}: add it to {target} by hand", file=sys.stderr)
    for name in sorted(names & set(found)):
        entry = found[name]
        print(
            f"{name}: input {entry.get('input', '–')}, output {entry.get('output', '–')}, cache read {entry.get('cache_read', '–')} USD/M"
        )
    print(f"written: {target} ({len(prices.load(core.root))} models, Anthropic included)")
    return 0


def _status(core: config_module.CoreConfig) -> int:
    configs, problems = projects.load_all(core)
    live = {cfg.project: jobs.live_jobs(cfg.project) for cfg in configs}
    print(f"slots: {sum(len(v) for v in live.values())} of {core.slots} in use")
    paused = pool.paused_models(core.state_dir, time.time())
    if paused:
        print(f"paused models: {', '.join(sorted(paused))}")
    for problem in problems:
        print(f"project {problem.name}: PAUSED ({problem.reason})")
    for cfg in configs:
        snap = snapshot.build(GitHub(cfg.repo, cfg.token), cfg, live[cfg.project])
        containers = sandbox.live_containers(cfg)
        print(
            f"\n== {cfg.project} ({cfg.repo}) live jobs: {', '.join(sorted(snap.live_jobs)) or '-'}; containers: {', '.join(sorted(containers)) or '-'}"
        )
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


def _snapshot(core: config_module.CoreConfig, name: str, out: Path | None) -> int:
    """Record what the next tick would decide on, with the actions decide derives from it."""
    from ticketloop.engine import candidates

    cfg = projects.load_one(core, name)
    snap = snapshot.build(GitHub(cfg.repo, cfg.token), cfg, jobs.live_jobs(cfg.project))
    actions, in_flight, new = candidates(snap, cfg)
    record = {
        "project": name,
        "snapshot": snapshot.to_json(snap),
        "candidates": [[a.kind, a.target, a.detail] for a in [*actions, *in_flight, *new]],
    }
    text = json.dumps(record, indent=2, ensure_ascii=False)
    if out is None:
        print(text)
    else:
        out.write_text(text + "\n", encoding="utf-8")
        print(f"{name}: snapshot with {len(record['candidates'])} candidate action(s) written to {out}")
    return 0


def _graph(args: argparse.Namespace) -> int:
    """The flow pictures: the core's, or one project's (from the registry or a local configuration)."""
    from ticketloop import flows_html, graph

    cfg = None
    if args.config is not None:
        file = args.config / ".ticketloop" / "project.yaml" if (args.config / ".ticketloop").is_dir() else args.config
        file = file / "project.yaml" if file.is_dir() else file
        core = config_module.load_core()
        spec = project.load(file)
        name = args.name or file.resolve().parent.parent.name
        cfg = config_module.for_project(
            core,
            name=name,
            repo="",
            token="",
            git_name="",
            git_email="",
            evidence_repo="",
            run_env_file=None,
            spec=spec,
        )
        text = graph.render(cfg)
    elif args.project:
        cfg = projects.load_one(config_module.load_core(), args.project, fetch=False)
        text = graph.render(cfg)
    else:
        text = graph.render()
    if args.out is None:
        if args.html is not None:
            print("--html needs --out", file=sys.stderr)
            return 2
        print(text, end="")
        return 0
    html: str | None = None
    if args.html is not None:
        if cfg is None:
            print("--html needs --config or --project", file=sys.stderr)
            return 2
        html = flows_html.render(cfg, markdown=text)
    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.is_file() else ""
        current_html = args.html.read_text(encoding="utf-8") if args.html is not None and args.html.is_file() else ""
        if current != text or (html is not None and current_html != html):
            print(f"{args.out} is not current: rerun `ticketloop graph` with the same flags", file=sys.stderr)
            return 1
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    if args.html is not None:
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.html.write_text(html or "", encoding="utf-8")
        (args.html.parent / "mermaid.min.js").write_bytes(flows_html.mermaid_bytes())
    print(f"written: {args.out}")
    return 0


def _validate(path: Path) -> int:
    """Check a project's configuration against the schema this core understands."""
    file = path / ".ticketloop" / "project.yaml" if path.is_dir() else path
    try:
        spec = project.load(file)
    except FileNotFoundError:
        print(f"{file}: not found", file=sys.stderr)
        return 1
    except project.ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    missing = project.missing_skills(spec, file.parent.parent)
    if missing:
        print(project.ConfigError(str(file), missing), file=sys.stderr)
        return 1
    if (file.parent / "prompts").is_dir():
        print(
            "warning: prompts/ is no longer read: put project rules in AGENTS.md or a skill (docs/project-config.md)",
            file=sys.stderr,
        )
    print(f"{file}: ok (schema {spec.schema}, contract {spec.contract}, apps {', '.join(spec.app_names)})")
    return 0


def _job(core: config_module.CoreConfig, name: str, kind: str, target: int, extra: dict) -> int:
    cfg = projects.load_one(core, name, fetch=False)
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    ctx = flows.Context(
        config=cfg,
        github=GitHub(cfg.repo, cfg.token),
        run_id=run_id,
        deadline=time.monotonic() + jobs.runtime_max_sec(kind, cfg),
        kind=kind,
        core=deploy.core_version(),
    )
    log(f"{name}: job {kind} #{target} run {run_id}")
    handlers = {
        "implement-subissue": lambda: flows.implement_subissue(ctx, target),
        "implement-issue": lambda: flows.implement_issue(ctx, target),
        "epic-finish": lambda: flows.epic_finish(ctx, target),
        "resolve": lambda: flows.resolve(ctx, target),
        "pipeline-error-fix": lambda: flows.pipeline_error_fix(ctx, target, extra.get("red", [])),
        "fix-comments": lambda: flows.fix_comments(ctx, target),
        "review": lambda: flows.review(ctx, target),
        "pr-describe": lambda: flows.pr_describe(ctx, target),
        "live-review": lambda: flows.live_review(ctx, target),
        "sentry-triage": lambda: flows.sentry_triage(ctx, target),
    }
    started, crashed = time.time(), False
    observe.emit(
        "job.started",
        name,
        kind=kind,
        target=target,
        run_id=run_id,
        job_id=Action(kind, target).job_id,
        runtime_max_sec=jobs.runtime_max_sec(kind, cfg),
    )
    try:
        handlers[kind]()
    except WorkflowScopeRejected as error:
        # Not a crash: the work is fine, the loop's token may not push workflow files. The target waits for a human.
        flows.report_workflow_scope(ctx, [target], error)
        ctx.result = "🙋 push refused: the change touches workflow files"
    except Exception:
        crashed = True
        # A crashed job must not be restarted by every tick: park the target for a human.
        # the implement jobs handle their own crash (needs-human + postmortem) before re-raising.
        if kind not in ("implement-issue", "implement-subissue"):
            ctx.github.add_labels(target, NEEDS_HUMAN)
            ctx.github.comment(
                target,
                f"💥 Job `{kind}` (run `{run_id}`) crashed.\n\n```text\n{traceback.format_exc()[-4000:]}\n```",
            )
        raise
    finally:
        item = provenance.entry(
            kind=kind,
            run_id=run_id,
            started=started,
            ended=time.time(),
            result=ctx.result if ctx.result and not crashed else provenance.default_result(ctx.runs, crashed),
            agents=ctx.agents,
            trace_id=tracing.current_trace_id(),
        )
        provenance.record(ctx.github, kind=kind, target=target, item=item, grafana_url=cfg.grafana_url)
        observe.emit(
            "job.ended", name, kind=kind, target=target, run_id=run_id, result=item["result"], crashed=crashed, seconds=item["sec"]
        )
        jobs.follow_up(name, Action(kind, target).job_id)
    return 0


def _build_image(core: config_module.CoreConfig, args: argparse.Namespace) -> int:
    configs, problems = projects.load_all(core, fetch=not args.deploy_core)
    for problem in problems:
        log(f"project {problem.name} skipped: {problem.reason}")
    if not args.deploy_core:
        return deploy.build_now(core, configs)
    wanted = dict(item.split("=", 1) for item in args.deploy_project)
    plan = deploy.Plan(core=args.deploy_core, base=args.with_base, projects=wanted)
    return deploy.build_staged(core, configs, plan)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ticketloop")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("bootstrap", help="create labels and directories, check every project's run-container setup (idempotent)")
    build_parser = commands.add_parser("build-image", help="build the base image and every project image now (ticks deploy by themselves)")
    build_parser.add_argument("--deploy-core", metavar="SHA", help="build for this core commit under the staged tag (the deploy unit)")
    build_parser.add_argument("--with-base", action="store_true", help="with --deploy-core: rebuild the base image too")
    build_parser.add_argument(
        "--deploy-project", action="append", default=[], metavar="NAME=SHA", help="with --deploy-core: a project image to build"
    )
    tick_parser = commands.add_parser("tick", help="one supervisor tick over every project")
    tick_parser.add_argument("--dry-run", action="store_true", help="decide and print, change nothing")
    tick_parser.add_argument("--finished", help="<project>:<job id> whose end started this tick (set by the job itself)")
    commands.add_parser("status", help="print the snapshots the next tick would decide on")
    commands.add_parser("prices", help="update <root>/prices.yaml from models.dev for the shadow price (prices.py)")
    snapshot_parser = commands.add_parser("snapshot", help="record a project's snapshot and the actions decide derives from it, as JSON")
    snapshot_parser.add_argument("--project", required=True)
    snapshot_parser.add_argument("--out", type=Path, help="file to write (default: stdout)")
    graph_parser = commands.add_parser("graph", help="draw the workflows and jobs as Mermaid: the core's, or one project's")
    graph_parser.add_argument("--project", help="a registered project (on the server)")
    graph_parser.add_argument("--config", type=Path, help="a project directory, .ticketloop/ or project.yaml (anywhere)")
    graph_parser.add_argument("--name", help="with --config: the project's name in the title")
    graph_parser.add_argument("--out", type=Path, help="file to write (default: stdout)")
    graph_parser.add_argument("--check", action="store_true", help="with --out: fail if the file is not current")
    graph_parser.add_argument(
        "--html", type=Path, help="with --config or --project: write the interactive HTML too (mermaid.min.js next to it)"
    )
    validate_parser = commands.add_parser("validate", help="check a project's .ticketloop/project.yaml")
    validate_parser.add_argument("path", nargs="?", type=Path, default=Path("."), help="project directory or project.yaml (default: .)")
    migrate_parser = commands.add_parser(
        "migrate-issue-types", help="once per repository: carry `- type:`/`- epic:` of open issues over to GitHub's issue types"
    )
    migrate_parser.add_argument("--repo", required=True, help="owner/name; gh's login (GH_TOKEN) is used")
    migrate_parser.add_argument("--apply", action="store_true", help="change the issues (default: only print what would change)")
    job_parser = commands.add_parser("job", help="run one job in the foreground (normally via systemd-run)")
    job_parser.add_argument("--project", required=True)
    job_parser.add_argument("kind")
    job_parser.add_argument("target", type=int)
    job_parser.add_argument("--extra", default="{}")
    args = parser.parse_args(argv)

    if args.command == "validate":
        sys.exit(_validate(args.path))
    if args.command == "graph":
        sys.exit(_graph(args))
    if args.command == "migrate-issue-types":
        sys.exit(_migrate_issue_types(args.repo, args.apply))
    core = config_module.load_core()
    if args.command == "bootstrap":
        sys.exit(_bootstrap(core))
    if args.command == "build-image":
        sys.exit(_build_image(core, args))
    if args.command == "status":
        sys.exit(_status(core))
    if args.command == "prices":
        sys.exit(_prices(core))
    if args.command == "snapshot":
        sys.exit(_snapshot(core, args.project, args.out))
    if args.command == "tick":
        tick(core, dry_run=args.dry_run, finished=args.finished)
        sys.exit(0)
    sys.exit(_job(core, args.project, args.kind, args.target, json.loads(args.extra)))
