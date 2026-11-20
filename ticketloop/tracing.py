"""Jobs as OpenTelemetry traces, for the monitoring stack (ADR-0009). The loop never reads them.

One trace per job: the job is the root span, each container run a span below it, each step of a
flow a span below its container run, a step of a nested flow below the step that runs it:

    job implement › container implement › implement › gate › fix › agent fixer › denied read

An agent call is a span below the step that ran it, with what the call reported (agent.ended):
model, tokens, cost as the CLI states it, turns, tool calls; each tool call a permission rule
refused, and each that went for credentials (runner/telemetry.CREDENTIAL_HINT), is a span below
it, so the collector can count them. Each check a gate primitive ran (checks.ended: lint, typecheck,
tests ... per app) is a span below the step, with the time the run measured, what it ran (command,
exit code, for tests the mode, files, test suites, processes (shards) and why that run was chosen). These values come from the run
container and are marked so (`ticketloop.reported_by = run`). The same call adds its tokens and
stated cost to two counters (`ticketloop.agent.tokens` by type, `ticketloop.agent.cost_usd`) per
project, job kind, role and model; the job sends them as deltas at its end.

Every span carries the project, the job kind, the target and the run, so the collector can turn
them into metrics per project and job kind (server/monitoring/otel-collector). The root span
adds the result, whether the job crashed, and how many fixer rounds its gates took; it is the
session `<project>#<target>`.

Off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (config.env); the SDK is not even imported then.
Spans go out in batches while the job runs and the rest at its end; a job killed from outside
loses only its open spans. An exporter that cannot reach the collector logs and drops.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ticketloop import transcripts

if TYPE_CHECKING:
    from opentelemetry.metrics import Counter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import Span

SERVICE = "ticketloop"
FLUSH_TIMEOUT_MS = 10_000


def enabled() -> bool:
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip())


def _now_ns() -> int:
    return time.time_ns()


@dataclass
class _Trace:
    provider: TracerProvider
    meters: MeterProvider
    tokens: Counter
    cost: Counter
    root: Span
    common: dict[str, Any]
    segments: dict[str, Span] = field(default_factory=dict)
    segment: Span | None = None
    steps: dict[tuple[str, ...], Span] = field(default_factory=dict)
    gate_rounds: int = 0
    # The last agent span's (trace id, span id) in hex, for its transcript (transcripts.py).
    last_agent: tuple[str, str] = ("", "")


# One job per process (cli._job).
_current: _Trace | None = None


def current_trace_id() -> str:
    """The running job's trace id in hex, for its provenance entry; empty without a trace."""
    if _current is None:
        return ""
    return f"{_current.root.get_span_context().trace_id:032x}"


def last_agent_ids() -> tuple[str, str]:
    """(trace id, span id) of the agent call just reported, or empty strings without a trace."""
    return _current.last_agent if _current is not None else ("", "")


def _provider() -> TracerProvider:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


def _meter_provider() -> MeterProvider:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics import Counter as CounterInstrument
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import AggregationTemporality, PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    # Deltas: every job is its own process; the collector adds them up (deltatocumulative).
    exporter = OTLPMetricExporter(preferred_temporality={CounterInstrument: AggregationTemporality.DELTA})
    reader = PeriodicExportingMetricReader(exporter, export_interval_millis=60_000)
    return MeterProvider(resource=Resource.create({"service.name": SERVICE}), metric_readers=[reader])


def _start(trace_: _Trace, name: str, parent: Span | None, attributes: dict[str, Any]) -> Span:
    from opentelemetry import trace

    context = trace.set_span_in_context(parent) if parent is not None else None
    tracer = trace_.provider.get_tracer(SERVICE)
    return tracer.start_span(name, context=context, attributes={**trace_.common, **attributes}, start_time=_now_ns())


def _start_job(event: Any) -> None:
    global _current
    from opentelemetry import trace

    attrs = event.attrs
    common = {
        "ticketloop.project": event.project,
        "ticketloop.kind": str(attrs.get("kind", "")),
        "ticketloop.target": int(attrs.get("target", 0)),
        "ticketloop.run_id": str(attrs.get("run_id", "")),
    }
    provider = _provider()
    meters = _meter_provider()
    meter = meters.get_meter(SERVICE)
    tokens = meter.create_counter(
        "ticketloop.agent.tokens", unit="{token}", description="Tokens of the agent calls, by type, as the run reported them."
    )
    cost = meter.create_counter(
        "ticketloop.agent.cost_usd",
        description="Cost of the agent calls as the CLI states it (list price); 0 for a subscription that states none.",
    )
    root = provider.get_tracer(SERVICE).start_span(
        f"job {common['ticketloop.kind']}",
        attributes={
            **common,
            "ticketloop.span": "job",
            "ticketloop.job_id": str(attrs.get("job_id", "")),
            "session.id": f"{event.project}#{common['ticketloop.target']}",
        },
        start_time=_now_ns(),
        kind=trace.SpanKind.INTERNAL,
    )
    _current = _Trace(provider=provider, meters=meters, tokens=tokens, cost=cost, root=root, common=common)


def _end_job(trace_: _Trace, event: Any) -> None:
    from opentelemetry.trace import Status, StatusCode

    attrs = event.attrs
    end = _now_ns()
    # Whatever is still open (a step that raised past the executor): end it with the job.
    for span in [*reversed(list(trace_.steps.values())), *trace_.segments.values()]:
        span.end(end_time=end)
    root = trace_.root
    root.set_attribute("ticketloop.result", str(attrs.get("result", "")))
    root.set_attribute("ticketloop.crashed", bool(attrs.get("crashed")))
    root.set_attribute("ticketloop.gate_rounds", trace_.gate_rounds)
    if attrs.get("crashed"):
        root.set_status(Status(StatusCode.ERROR, "crashed"))
    root.end(end_time=end)
    trace_.provider.force_flush(FLUSH_TIMEOUT_MS)
    trace_.provider.shutdown()
    trace_.meters.force_flush(FLUSH_TIMEOUT_MS)
    trace_.meters.shutdown()


def _finish(span: Span, attrs: dict[str, Any]) -> None:
    span.set_attribute("ticketloop.outcome", str(attrs.get("outcome", "")))
    span.end(end_time=_now_ns())


def _agent(trace_: _Trace, attrs: dict[str, Any]) -> None:
    usage = attrs.get("usage") or {}
    tokens = usage.get("tokens") or {}
    end = _now_ns()
    seconds = usage.get("seconds")
    start = end - int(float(seconds) * 1e9) if isinstance(seconds, (int, float)) and seconds > 0 else end
    # The step that called the agent primitive is the innermost open one.
    parent = next(reversed(trace_.steps.values()), None) or trace_.segment or trace_.root
    step = " › ".join(next(reversed(trace_.steps), ()))
    role, model = str(usage.get("role") or ""), str(usage.get("model") or "")
    from opentelemetry import trace

    tracer = trace_.provider.get_tracer(SERVICE)
    span = tracer.start_span(
        f"agent {role or usage.get('cli', '')}",
        context=trace.set_span_in_context(parent),
        start_time=start,
        attributes={
            **trace_.common,
            "ticketloop.span": "agent",
            "ticketloop.reported_by": "run",
            "ticketloop.step": step,
            "ticketloop.role": role,
            "ticketloop.cli": str(usage.get("cli") or ""),
            "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": int(tokens.get("input") or 0),
            "gen_ai.usage.output_tokens": int(tokens.get("output") or 0),
            "ticketloop.tokens.reasoning": int(tokens.get("reasoning") or 0),
            "ticketloop.tokens.cache_read": int(tokens.get("cache_read") or 0),
            "ticketloop.tokens.cache_write": int(tokens.get("cache_write") or 0),
            "ticketloop.cost_usd": float(usage.get("cost_usd") or 0),
            "ticketloop.turns": int(usage.get("turns") or 0),
            "ticketloop.tool_calls": sum(int(n) for n in (usage.get("tool_calls") or {}).values() if isinstance(n, int)),
            "ticketloop.denied": len(usage.get("denied") or []),
            "ticketloop.flagged": len(usage.get("flagged") or []),
            "ticketloop.exit_code": int(usage.get("exit_code") or 0),
        },
    )
    # A refused tool call, and one that went for credentials (refused or not), each a span below the
    # agent call so the collector counts them. What it aimed at (a path, a command) is transcript
    # content: redacted, and left out where the project sends no transcripts.
    show_targets = bool(attrs.get("transcripts", True))
    known = transcripts.known_secrets() if show_targets and (usage.get("denied") or usage.get("flagged")) else []
    for kind in ("denied", "flagged"):
        for item in usage.get(kind) or []:
            if not isinstance(item, dict):
                continue
            tool = str(item.get("tool") or "?")
            target = {f"ticketloop.{kind}_target": transcripts.redact(str(item.get("target") or ""), known)[:200]} if show_targets else {}
            # A refused credential call is the harmless case; the alert only wants the ones that went through.
            refused = {"ticketloop.refused": "true" if item.get("refused") else "false"} if kind == "flagged" else {}
            marker = tracer.start_span(
                f"{kind} {tool}",
                context=trace.set_span_in_context(span),
                start_time=end,
                attributes={
                    **trace_.common,
                    "ticketloop.span": kind,
                    "ticketloop.reported_by": "run",
                    "ticketloop.role": role,
                    "ticketloop.tool": tool,
                    **refused,
                    **target,
                },
            )
            marker.end(end_time=end)
    span.end(end_time=end)
    dimensions = {
        "ticketloop.project": trace_.common["ticketloop.project"],
        "ticketloop.kind": trace_.common["ticketloop.kind"],
        "ticketloop.role": role,
        "gen_ai.request.model": model,
    }
    for kind in ("input", "output", "reasoning", "cache_read", "cache_write"):
        count = int(tokens.get(kind) or 0)
        if count > 0:
            trace_.tokens.add(count, {**dimensions, "ticketloop.token_type": kind})
    trace_.cost.add(float(usage.get("cost_usd") or 0), dimensions)
    context = span.get_span_context()
    trace_.last_agent = (f"{context.trace_id:032x}", f"{context.span_id:016x}")


def _checks(trace_: _Trace, attrs: dict[str, Any]) -> None:
    """The gate checks of one primitive, one span each below the step that ran it (the collector counts them).

    They ran one after the other and the last ended just now, so the spans are laid back to back from there."""
    from opentelemetry import trace

    checks = [item for item in attrs.get("checks") or [] if isinstance(item, dict)]
    end = _now_ns()
    start = end - int(sum(float(item["sec"]) for item in checks) * 1e9)
    parent = next(reversed(trace_.steps.values()), None) or trace_.segment or trace_.root
    tracer = trace_.provider.get_tracer(SERVICE)
    for item in checks:
        finish = start + int(float(item["sec"]) * 1e9)
        name = str(item["check"])
        app = str(item.get("app") or "")
        what = {
            f"ticketloop.{key}": item[key]
            for key in ("command", "mode", "why", "exit_code", "files", "suites", "shards", "ok")
            if key in item
        }
        span = tracer.start_span(
            f"check {name} {app}".rstrip(),
            context=trace.set_span_in_context(parent),
            start_time=start,
            attributes={
                **trace_.common,
                "ticketloop.span": "check",
                "ticketloop.reported_by": "run",
                "ticketloop.check": name,
                "ticketloop.app": app,
                **what,
            },
        )
        span.end(end_time=finish)
        start = finish


def job_observer(event: Any) -> None:
    """Spans from the job's events; registered in observe.py."""
    global _current
    if event.name == "job.started":
        if enabled():
            _start_job(event)
        return
    trace_ = _current
    if trace_ is None:
        return
    attrs = event.attrs
    if event.name == "segment.started":
        key = str(attrs.get("key", ""))
        trace_.segment = trace_.segments[key] = _start(
            trace_, f"container {attrs.get('kind', '')}", trace_.root, {"ticketloop.span": "container", "ticketloop.segment": key}
        )
    elif event.name == "segment.ended":
        key = str(attrs.get("key", ""))
        if key in trace_.segments:
            _finish(trace_.segments.pop(key), attrs)
        trace_.segment = None
    elif event.name == "step.started":
        path = tuple(attrs.get("path") or ())
        parent = trace_.steps.get(path[:-1]) or trace_.segment or trace_.root
        trace_.steps[path] = _start(
            trace_,
            path[-1] if path else "step",
            parent,
            {"ticketloop.span": "step", "ticketloop.step": " › ".join(path), "ticketloop.does": str(attrs.get("does", ""))},
        )
    elif event.name == "step.ended":
        path = tuple(attrs.get("path") or ())
        if path in trace_.steps:
            _finish(trace_.steps.pop(path), attrs)
        if path[-2:] == ("gate", "fix"):
            trace_.gate_rounds += 1
    elif event.name == "agent.ended":
        _agent(trace_, attrs)
    elif event.name == "checks.ended":
        _checks(trace_, attrs)
    elif event.name == "job.ended":
        _current = None
        _end_job(trace_, event)
