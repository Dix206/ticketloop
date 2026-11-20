from __future__ import annotations

import unittest
from unittest import mock

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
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

        self.metrics = InMemoryMetricReader()

        for patch in (
            mock.patch.object(tracing, "_provider", provider),
            mock.patch.object(tracing, "_meter_provider", lambda: MeterProvider(metric_readers=[self.metrics])),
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

    def test_each_gate_check_is_a_span_below_the_step_with_the_seconds_the_run_measured(self) -> None:
        observe.emit("job.started", "shop", kind="implement-subissue", target=7, run_id="r4", job_id="implement.sub7", runtime_max_sec=60)
        observe.emit("segment.started", "shop", kind="implement-subissue", key="sub7", run_id="r4")
        observe.emit("step.started", "shop", path=("implement", "gate", "verify"), does="box")
        observe.emit(
            "checks.ended",
            "shop",
            checks=[
                {"check": "eslint", "app": "backend", "sec": 30.0},
                {
                    "check": "tests",
                    "app": "backend",
                    "sec": 90.0,
                    "mode": "all",
                    "why": "the whole suite: package.json",
                    "files": 0,
                    "shards": 4,
                    "command": "jest",
                    "exit_code": 1,
                    "ok": False,
                },
                {"check": "specs-coverage", "app": "", "sec": 5.0},
            ],
        )
        observe.emit("step.ended", "shop", path=("implement", "gate", "verify"), outcome="red", seconds=130)
        observe.emit("segment.ended", "shop", kind="implement-subissue", key="sub7", run_id="r4", ok=True, outcome="ok", seconds=130)
        observe.emit("job.ended", "shop", kind="implement-subissue", target=7, run_id="r4", result="x", crashed=False, seconds=130)

        spans = self.spans()
        verify, eslint, tests, specs = (
            spans["verify"],
            spans["check eslint backend"],
            spans["check tests backend"],
            spans["check specs-coverage"],
        )
        for span in (eslint, tests, specs):
            self.assertEqual(span.parent.span_id, verify.context.span_id)
            self.assertEqual(span.attributes["ticketloop.span"], "check")
            self.assertEqual(span.attributes["ticketloop.reported_by"], "run")
        self.assertEqual((tests.attributes["ticketloop.check"], tests.attributes["ticketloop.app"]), ("tests", "backend"))
        self.assertEqual(specs.attributes["ticketloop.app"], "")
        self.assertEqual(
            {key: tests.attributes[f"ticketloop.{key}"] for key in ("mode", "why", "files", "shards", "command", "exit_code", "ok")},
            {
                "mode": "all",
                "why": "the whole suite: package.json",
                "files": 0,
                "shards": 4,
                "command": "jest",
                "exit_code": 1,
                "ok": False,
            },
        )
        self.assertNotIn("ticketloop.why", eslint.attributes)
        self.assertAlmostEqual((tests.end_time - tests.start_time) / 1e9, 90.0, places=3)
        # Laid back to back, the last one ending where the first ones' time adds up to.
        self.assertEqual((eslint.end_time, tests.end_time), (tests.start_time, specs.start_time))

    def test_an_agent_call_is_a_span_below_its_step_and_each_refusal_one_below_it(self) -> None:
        observe.emit("job.started", "shop", kind="review", target=7, run_id="r3", job_id="review.pr7", runtime_max_sec=60)
        observe.emit("segment.started", "shop", kind="review", key="pr7", run_id="r3")
        observe.emit("step.started", "shop", path=("review", "agent"), does="agent")
        usage = {
            "cli": "opencode",
            "role": "reviewer",
            "model": "m-review",
            "seconds": 12.5,
            "tokens": {"input": 100, "output": 20, "reasoning": 0, "cache_read": 900, "cache_write": 0},
            "cost_usd": 0,
            "turns": 3,
            "tool_calls": {"read": 4, "grep": 1},
            "denied": [{"tool": "read", "target": "apps/backend/.env"}, {"tool": "bash", "target": "echo API_TOKEN=abcdef123456"}],
            "flagged": [
                {"tool": "read", "target": "apps/backend/.env", "refused": True},
                {"tool": "bash", "target": "cat .env.local", "refused": False},
            ],
        }
        observe.emit("agent.ended", "shop", usage=usage, transcript=None, transcripts=True, log_dir=None)
        trace_id, span_id = tracing.last_agent_ids()
        observe.emit("step.ended", "shop", path=("review", "agent"), outcome="pass", seconds=13)
        observe.emit("segment.ended", "shop", kind="review", key="pr7", run_id="r3", ok=True, outcome="ok", seconds=13)
        observe.emit("job.ended", "shop", kind="review", target=7, run_id="r3", result="review green", crashed=False, seconds=13)

        spans = self.spans()
        agent, step, denied = spans["agent reviewer"], spans["agent"], spans["denied read"]
        self.assertEqual(spans["denied bash"].attributes["ticketloop.denied_target"], "echo API_TOKEN=[redacted]")
        self.assertEqual(spans["flagged read"].attributes["ticketloop.span"], "flagged")
        self.assertEqual(spans["flagged read"].attributes["ticketloop.refused"], "true")
        self.assertEqual(spans["flagged bash"].attributes["ticketloop.refused"], "false")
        self.assertEqual(spans["flagged read"].parent.span_id, spans["agent reviewer"].context.span_id)
        self.assertEqual(agent.parent.span_id, step.context.span_id)
        self.assertEqual(denied.parent.span_id, agent.context.span_id)
        self.assertEqual((f"{agent.context.trace_id:032x}", f"{agent.context.span_id:016x}"), (trace_id, span_id))
        self.assertAlmostEqual((agent.end_time - agent.start_time) / 1e9, 12.5, places=3)
        self.assertEqual(agent.attributes["ticketloop.step"], "review › agent")
        self.assertEqual(agent.attributes["gen_ai.request.model"], "m-review")
        self.assertEqual(agent.attributes["gen_ai.usage.input_tokens"], 100)
        self.assertEqual(agent.attributes["ticketloop.tokens.cache_read"], 900)
        self.assertEqual((agent.attributes["ticketloop.tool_calls"], agent.attributes["ticketloop.denied"]), (5, 2))
        self.assertEqual(agent.attributes["ticketloop.reported_by"], "run")
        self.assertEqual(denied.attributes["ticketloop.target"], 7)
        self.assertEqual(denied.attributes["ticketloop.denied_target"], "apps/backend/.env")

        points = {
            (metric.name, point.attributes.get("ticketloop.token_type")): point.value
            for resource in self.metrics.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
        }
        self.assertEqual(points[("ticketloop.agent.tokens", "input")], 100)
        self.assertEqual(points[("ticketloop.agent.tokens", "cache_read")], 900)
        self.assertNotIn(("ticketloop.agent.tokens", "reasoning"), points)

    def test_without_transcripts_a_refusal_keeps_only_its_tool(self) -> None:
        observe.emit("job.started", "shop", kind="review", target=7, run_id="r4", job_id="review.pr7", runtime_max_sec=60)
        usage = {"role": "reviewer", "tokens": {}, "denied": [{"tool": "bash", "target": "cat .env"}]}
        observe.emit("agent.ended", "shop", usage=usage, transcript=None, transcripts=False, log_dir=None)
        observe.emit("job.ended", "shop", kind="review", target=7, run_id="r4", result="x", crashed=False, seconds=1)
        denied = self.spans()["denied bash"]
        self.assertEqual(denied.attributes["ticketloop.tool"], "bash")
        self.assertNotIn("ticketloop.denied_target", denied.attributes)

    def test_without_an_endpoint_nothing_is_traced(self) -> None:
        with mock.patch.dict("os.environ", {"OTEL_EXPORTER_OTLP_ENDPOINT": ""}):
            self.run_job()
        self.assertEqual(self.exporter.get_finished_spans(), ())


if __name__ == "__main__":
    unittest.main()
