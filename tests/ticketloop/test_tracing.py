from __future__ import annotations

import unittest
from unittest import mock

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ticketloop import observe, tracing


class TracingTest(unittest.TestCase):
    def setUp(self) -> None:
        tracing._current = None
        self.exporter = InMemorySpanExporter()

        def provider() -> TracerProvider:
            result = TracerProvider(resource=Resource.create({"service.name": tracing.SERVICE}))
            result.add_span_processor(SimpleSpanProcessor(self.exporter))
            return result

        for patch in (
            mock.patch.object(tracing, "_provider", provider),
            mock.patch.dict("os.environ", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def spans(self) -> dict[str, object]:
        return {span.name: span for span in self.exporter.get_finished_spans()}

    def run_job(self, *, crashed: bool = False) -> None:
        observe.emit("job.started", "shop", kind="implement", target=3, run_id="r1", job_id="implement.issue3", runtime_max_sec=60)
        observe.emit("segment.started", "shop", kind="implement", key="issue3", run_id="r1")
        observe.emit("step.started", "shop", path=("implement", "prepare"), does="box")
        observe.emit("step.ended", "shop", path=("implement", "prepare"), outcome="ok", seconds=1)
        observe.emit("step.started", "shop", path=("implement", "gate"), does="flow")
        for _ in range(2):
            observe.emit("step.started", "shop", path=("implement", "gate", "fix"), does="agent")
            observe.emit("step.ended", "shop", path=("implement", "gate", "fix"), outcome="changed", seconds=1)
        observe.emit("step.ended", "shop", path=("implement", "gate"), outcome="green", seconds=2)
        observe.emit("segment.ended", "shop", kind="implement", key="issue3", run_id="r1", ok=True, outcome="ok", seconds=3)
        observe.emit("job.ended", "shop", kind="implement", target=3, run_id="r1", result="PR opened", crashed=crashed, seconds=3)

    def test_a_job_is_one_trace_job_container_steps(self) -> None:
        self.run_job()
        spans = self.spans()
        self.assertEqual(set(spans), {"job implement", "container implement", "prepare", "gate", "fix"})
        self.assertEqual(len({span.context.trace_id for span in self.exporter.get_finished_spans()}), 1)

        job, container, gate, fix = spans["job implement"], spans["container implement"], spans["gate"], spans["fix"]
        self.assertIsNone(job.parent)
        self.assertEqual(container.parent.span_id, job.context.span_id)
        self.assertEqual(spans["prepare"].parent.span_id, container.context.span_id)
        self.assertEqual(fix.parent.span_id, gate.context.span_id)

        self.assertEqual(job.attributes["session.id"], "shop#3")
        self.assertEqual(job.attributes["ticketloop.result"], "PR opened")
        self.assertEqual(job.attributes["ticketloop.gate_rounds"], 2)
        self.assertEqual(fix.attributes["ticketloop.project"], "shop")
        self.assertEqual(fix.attributes["ticketloop.kind"], "implement")
        self.assertEqual(fix.attributes["ticketloop.step"], "implement › gate › fix")
        self.assertEqual(fix.attributes["ticketloop.does"], "agent")
        self.assertEqual(fix.attributes["ticketloop.outcome"], "changed")

    def test_a_crashed_job_is_an_error(self) -> None:
        self.run_job(crashed=True)
        job = self.spans()["job implement"]
        self.assertEqual(job.status.status_code.name, "ERROR")
        self.assertTrue(job.attributes["ticketloop.crashed"])

    def test_open_spans_end_with_the_job(self) -> None:
        observe.emit("job.started", "shop", kind="review", target=7, run_id="r2", job_id="review.pr7", runtime_max_sec=60)
        observe.emit("segment.started", "shop", kind="review", key="pr7", run_id="r2")
        observe.emit("step.started", "shop", path=("review", "agent"), does="agent")
        observe.emit("job.ended", "shop", kind="review", target=7, run_id="r2", result="crash", crashed=True, seconds=1)
        self.assertEqual(set(self.spans()), {"job review", "container review", "agent"})

    def test_without_an_endpoint_nothing_is_traced(self) -> None:
        with mock.patch.dict("os.environ", {"OTEL_EXPORTER_OTLP_ENDPOINT": ""}):
            self.run_job()
        self.assertEqual(self.exporter.get_finished_spans(), ())


if __name__ == "__main__":
    unittest.main()
