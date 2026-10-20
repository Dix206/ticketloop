"""Jobs as OpenTelemetry traces, for the monitoring stack (ADR-0009). The loop never reads them.

One trace per job: the job is the root span, each container run a span below it, each step of a
flow a span below its container run, a step of a nested flow below the step that runs it:

    job implement › container implement › implement › gate › fix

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

if TYPE_CHECKING:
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
    root: Span
    common: dict[str, Any]
    segments: dict[str, Span] = field(default_factory=dict)
    segment: Span | None = None
    steps: dict[tuple[str, ...], Span] = field(default_factory=dict)
    gate_rounds: int = 0


# One job per process (cli._job).
_current: _Trace | None = None


def _provider() -> TracerProvider:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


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
    _current = _Trace(provider=provider, root=root, common=common)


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


def _finish(span: Span, attrs: dict[str, Any]) -> None:
    span.set_attribute("ticketloop.outcome", str(attrs.get("outcome", "")))
    span.end(end_time=_now_ns())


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
    elif event.name == "job.ended":
        _current = None
        _end_job(trace_, event)
