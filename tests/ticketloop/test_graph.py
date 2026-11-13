from __future__ import annotations

import dataclasses
import re
import subprocess
import sys
import unittest
from pathlib import Path

from tests.ticketloop.fixtures import CONFIG
from ticketloop import engine, flows_html, graph, jobs, pool, rules, workflow
from ticketloop.model import ACTION_KINDS, JOB_KINDS
from ticketloop.workflow import ACTION, END, QUESTION, SUBFLOW

ROOT = Path(__file__).resolve().parents[2]


class WorkflowPictureTest(unittest.TestCase):
    def test_a_picture_is_the_drawing_as_written_with_classes_and_clicks(self) -> None:
        tick = workflow.load("tick")
        text = graph.workflow_picture(tick)
        self.assertTrue(text.startswith("```mermaid\n" + graph.INIT + "\nflowchart LR"))
        self.assertTrue(text.endswith("```"))
        for line in tick.mermaid.splitlines()[2:-1]:
            self.assertIn(graph.wrap_questions(line), text)

    def test_the_node_kind_decides_the_colour(self) -> None:
        pr = workflow.load("pull-request")
        classes = {node.id: graph.node_class(node) for node in pr.nodes.values()}
        self.assertEqual(classes["conflict"], "ask")
        self.assertEqual(classes["resolve"], "job")
        self.assertEqual(classes["human"], "handoff")
        self.assertEqual(classes["updateBranch"], "action")
        self.assertEqual(classes["idle"], "ended")
        self.assertEqual(graph.node_class(workflow.load("tick").nodes["cleanup"]), "foreign")

    def test_every_job_node_names_a_job_the_tick_can_start_and_links_to_its_drawing(self) -> None:
        for flow in workflow.load_all().values():
            picture = graph.workflow_picture(flow)
            for node in flow.nodes.values():
                job = graph.job_of(node)
                if job is None:
                    self.assertNotRegex(node.text, r"\bJob [a-z]", f"{flow.name}:{node.id} names no known job")
                    continue
                self.assertIn(f'click {node.id} "#{job}"', picture)

    def test_every_job_is_started_by_a_workflow_and_has_a_drawing(self) -> None:
        started = {graph.job_of(node) for flow in workflow.load_all().values() for node in flow.nodes.values()}
        self.assertEqual(started - {None}, set(JOB_KINDS))
        jobs = graph.jobs_section()
        for kind in JOB_KINDS:
            self.assertIn(f"### {kind}\n", jobs)

    def test_a_job_node_starts_the_job_its_text_names(self) -> None:
        """The words in the drawing and the function in rules.py say the same."""
        for name, flow in workflow.load_all().items():
            for node in flow.nodes.values():
                if node.kind != ACTION:
                    continue
                if graph.job_of(node):
                    self.assertIn(graph.job_of(node), JOB_KINDS)
                function = rules.ACTIONS[(name, node.id)]
                self.assertTrue(callable(function), f"{name}:{node.id}")

    def test_every_action_the_rules_produce_is_a_kind_the_tick_knows(self) -> None:
        from tests.ticketloop.fixtures import SUPERVISOR, snap
        from tests.ticketloop.test_engine import PR_FLOW, paths, pr_for

        flow = engine.flows()[PR_FLOW]
        produced = set()
        for path, _ in paths(flow):
            produced |= {action.kind for action in engine.run_tick(snap(prs=[pr_for(path)]), SUPERVISOR).out}
        self.assertTrue(produced <= JOB_KINDS | ACTION_KINDS, produced - JOB_KINDS - ACTION_KINDS)


class LookTest(unittest.TestCase):
    def test_a_long_question_breaks_early_so_its_diamond_stays_small(self) -> None:
        picture = graph.workflow_picture(workflow.load("tick"))
        question = next(line for line in picture.splitlines() if "epicToFinish{" in line)
        lines = question.split('"')[1].split("<br/>")
        self.assertGreaterEqual(len(lines), 3)
        for line in lines:
            self.assertLessEqual(len(line), graph.QUESTION_WIDTH + 12, line)  # a long word may stand alone
        self.assertEqual(" ".join(lines), workflow.load("tick").nodes["epicToFinish"].text)

    def test_the_source_of_a_question_stays_in_one_line(self) -> None:
        self.assertNotIn("<br/>", workflow.read("tick"))
        self.assertNotIn("<br/>", workflow.read("jobs"))

    def test_the_questions_of_the_jobs_break_too(self) -> None:
        jobs = graph.jobs_section()
        self.assertIn('committed{"Did the agent commit<br/>anything?"}', jobs)

    def test_the_nodes_of_the_jobs_stay_short_and_the_detail_sits_in_the_panel(self) -> None:
        jobs = workflow.read("jobs")
        for label in re.findall(r'(?:\{\{|\()"([^"]+)"', jobs.split("## Actions")[0]):
            if "Job " not in label:
                self.assertLessEqual(len(label), 80, label)
        self.assertIn("| `reply` | The supervisor replies on every thread.", jobs)

    def test_what_an_agent_does_is_a_blue_hexagon(self) -> None:
        jobs = graph.jobs_section()
        self.assertIn('implementer{{"Implementer agent<br/><small>skills.implement per ticket type</small>"}}', jobs)
        self.assertRegex(jobs, r"class [\w,]*implementer[\w,]* agent")
        self.assertIn("classDef agent", jobs)
        for agent in ("Reviewer agent", "Resolver agent", "Verifier agent", "Describer agent", "Fixer agent", "Refactoring agent"):
            self.assertRegex(jobs, rf'\{{\{{"[^"]*{agent}')

    def test_an_agent_names_its_skill_under_the_hexagon(self) -> None:
        jobs = graph.jobs_section()
        self.assertEqual(jobs.count("skills.implement per ticket type"), 2)
        self.assertIn("Implementer agent<br/><small>review-fix skill, not by ticket type</small>", jobs)
        self.assertIn("Implementer agent<br/><small>fix skill, not by ticket type</small>", jobs)
        self.assertIn("Reviewer agent<br/><small>skills.review per type; adopted: review_adopted</small>", jobs)

    def test_every_agent_step_of_the_jobs_is_a_hexagon(self) -> None:
        text = workflow.read("jobs")
        for line in text.splitlines():
            if re.match(r'^\s+\w+\("[^"]*Agent', line) and "kein Agent" not in line:
                self.fail(f"an agent step drawn as a plain box: {line.strip()}")

    def test_the_container_frame_is_light_and_in_the_legend(self) -> None:
        jobs = graph.jobs_section()
        self.assertEqual(jobs.count(graph.CONTAINER_STYLE), jobs.count('subgraph container["In container"]'))
        self.assertIn("fill-opacity:0.28", graph.CONTAINER_STYLE)
        self.assertIn('"clusterBkg": "#f3faff"', graph.INIT)
        legend = graph.legend_diagram()
        self.assertIn('subgraph container["In container (sandbox)"]', legend)
        self.assertIn(graph.CONTAINER_STYLE, legend)
        self.assertIn("sandbox", graph.LEGEND_TEXT)

    def test_the_page_styles_the_container_frame_itself(self) -> None:
        css = (ROOT / "ticketloop" / "flows_view" / "app.css").read_text(encoding="utf-8")
        self.assertIn("rect.subgraph", css)
        self.assertIn("rgba(224, 242, 254", css)

    def test_the_page_legend_knows_the_container(self) -> None:
        js = (ROOT / "ticketloop" / "flows_view" / "app.js").read_text(encoding="utf-8")
        self.assertIn("In container (sandbox)", js)

    def test_the_legend_shows_the_agent_shape(self) -> None:
        self.assertIn('agentNode{{"Implementer agent', graph.legend_diagram())


class DetailTest(unittest.TestCase):
    """What a selected node shows besides its text: effect, settings with the project's value, and what is behind a job."""

    def test_no_number_that_bounds_a_loop_stands_in_a_node(self) -> None:
        for flow in workflow.load_all().values():
            for node in flow.nodes.values():
                self.assertNotRegex(node.text, r"\bmax \d|\(max|\b\d+ (Fix-)?Versuche|\bmerge\.sub_pr =", f"{flow.name}:{node.id}")

    def test_every_setting_belongs_to_a_question_and_reads_the_project(self) -> None:
        for (name, node), setting in rules.SETTINGS.items():
            self.assertIn(node, workflow.load(name).conditions, node)
            self.assertIsNotNone(setting.value(CONFIG), node)
            self.assertTrue(setting.key and setting.meaning)

    def test_the_settings_table_shows_the_value_of_the_project_or_the_default(self) -> None:
        flow = workflow.load("pull-request")
        custom = dataclasses.replace(CONFIG, resolver_attempts=7, comment_rounds=9)
        project = graph.settings_table(flow, custom)
        self.assertIn("| `resolverLeft` | `limits.resolver_attempts` | 7 |", project)
        self.assertIn("| `commentRoundsLeft` | `limits.comment_rounds` | 9 |", project)
        self.assertIn("| `subMergeable` | `merge.sub_pr` | auto-merge |", project)
        core = graph.settings_table(flow, None)
        self.assertIn("| `resolverLeft` | `limits.resolver_attempts` | Default 2 |", core)
        self.assertIn("| `commentRoundsLeft` | `limits.comment_rounds` | Default 4 |", core)

    def test_a_job_shows_its_models_counters_limit_and_chain(self) -> None:
        info = graph.job_info("resolve", CONFIG)
        self.assertEqual(info["Models"], "resolver `opencode/m-resolve`, fixer `opencode/m`")
        self.assertEqual(info["Counters"], "`resolver_attempts`")
        self.assertEqual(info["Container"], "`resolve`")
        self.assertIn("`fix-comments`", graph.job_info("review", CONFIG)["Chaining"])
        self.assertIn("right after `review`", graph.job_info("fix-comments", CONFIG)["Chaining"])
        self.assertIn("two agent steps", graph.job_info("implement-issue", CONFIG)["Chaining"])
        self.assertEqual(graph.job_info("resolve", CONFIG)["Time limit"], f"{jobs.runtime_max_sec('resolve', CONFIG) // 60} min")

    def test_the_core_names_roles_and_the_formula_not_models(self) -> None:
        info = graph.job_info("review", None)
        self.assertEqual(info["Models"], "reviewer")
        self.assertEqual(info["Time limit"], "`agent_timeout_sec` × 3 × 2")

    def test_the_roles_of_a_job_are_the_models_the_pool_pauses(self) -> None:
        for kind in JOB_KINDS:
            roles = pool.ROLES[kind]
            self.assertEqual(
                pool.models_of(kind, CONFIG),
                frozenset(CONFIG.spec.models.spec(role).model for role in roles if CONFIG.spec.models.spec(role).model),
            )

    def test_every_job_has_roles_counters_and_flows(self) -> None:
        self.assertEqual(set(pool.ROLES), set(JOB_KINDS))
        self.assertEqual(set(jobs.COUNTERS), set(JOB_KINDS))

    def test_every_counter_a_job_names_is_written_by_the_supervisor(self) -> None:
        source = (ROOT / "ticketloop" / "flows.py").read_text(encoding="utf-8")
        for kind, counters in jobs.COUNTERS.items():
            for counter in counters:
                self.assertRegex(source, rf"\b{counter}\b", f"{kind}: {counter}")

    def test_the_markdown_carries_the_tables_the_page_reads(self) -> None:
        text = graph.render(CONFIG)
        self.assertIn("| Node | Setting | Value | Meaning |", text)
        self.assertIn("| Node | Job | Models | Counters | Time limit | Chaining | Container |", text)
        self.assertIn("| Node | Effect |", text)

    def test_the_page_shows_effect_settings_and_job_behind_a_node(self) -> None:
        sections = {diagram["title"]: diagram for diagram in flows_html.parse_markdown(graph.render(CONFIG), title="shop")["diagrams"]}
        nodes = {node["id"]: node for node in sections["Handle PR"]["nodes"]}
        self.assertIn("Closes the PR", nodes["discard"]["effect"])
        self.assertEqual(
            nodes["resolverLeft"]["settings"], [{"key": "limits.resolver_attempts", "value": "2", "meaning": "Resolver attempts per PR"}]
        )
        self.assertEqual(
            (nodes["resolve"]["job"], nodes["resolve"]["jobinfo"]["Models"]), ("resolve", "resolver opencode/m-resolve, fixer opencode/m")
        )
        self.assertIn("conflict", nodes["conflict"]["summary"])
        tick = {node["id"]: node for node in sections["Tick"]["nodes"]}
        self.assertIn("epic-finish", tick["finishEpic"]["effect"])

    def test_every_action_and_job_has_an_effect_in_the_page(self) -> None:
        for diagram in flows_html.parse_markdown(graph.render(CONFIG), title="shop")["diagrams"]:
            if diagram["group"] != "tick":
                continue
            for node in diagram["nodes"]:
                if node["kind"] in ("action", "job", "handoff"):
                    self.assertTrue(node["effect"], f"{diagram['title']}:{node['id']}")


class RenderTest(unittest.TestCase):
    def test_the_picture_has_a_section_for_every_workflow_and_every_job(self) -> None:
        text = graph.render(CONFIG)
        self.assertTrue(text.startswith(graph.HEADER))
        self.assertIn("# Agent loop flows: shop", text)
        self.assertIn("## Legend", text)
        for flow in workflow.load_all().values():
            self.assertIn(f"## {flow.title}\n", text)
        for kind in JOB_KINDS:
            self.assertIn(f"### {kind}\n", text)

    def test_a_project_picture_names_its_strategies_and_limits(self) -> None:
        text = graph.render(CONFIG, core_version="0123456789abcdef")
        self.assertIn("(0123456789ab)", text)
        self.assertIn("Sub-PRs into an epic are merged by: `auto-merge`", text)
        self.assertIn("comment rounds 4", text)

    def test_the_conditions_of_every_question_are_in_the_picture(self) -> None:
        text = graph.render(CONFIG)
        for flow in workflow.load_all().values():
            for node in flow.questions():
                self.assertIn(f"| `{node.id}` |", text, f"{flow.name}:{node.id}")

    def test_every_node_kind_is_drawn(self) -> None:
        kinds = {node.kind for flow in workflow.load_all().values() for node in flow.nodes.values()}
        self.assertEqual(kinds, {QUESTION, ACTION, SUBFLOW, END})

    def test_the_committed_core_picture_is_current(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--out", "docs/flows/README.md", "--check"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_committed_example_picture_is_current(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--config", "examples/spec-driven",
             "--out", "docs/flows/example/FLOWS.md", "--html", "docs/flows/example/FLOWS.html", "--check"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_local_configuration_can_be_drawn(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "ticketloop", "graph", "--config", "examples/criteria-driven"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )  # fmt: skip
        self.assertIn("# Agent loop flows: criteria-driven", result.stdout)


class HtmlTest(unittest.TestCase):
    def sections(self) -> dict[str, dict]:
        data = flows_html.parse_markdown(graph.render(CONFIG), title="shop")
        return {diagram["title"]: diagram for diagram in data["diagrams"]}

    def test_the_page_has_the_workflows_and_the_jobs(self) -> None:
        sections = self.sections()
        for title in ("Tick", "Cleanup", "Handle PR", "implement-issue", "live-review", "Hard gate"):
            self.assertIn(title, sections)
        self.assertEqual(sections["Tick"]["group"], "tick")
        self.assertEqual(sections["live-review"]["group"], "job")

    def test_a_question_shows_its_conditions_and_its_ways_on(self) -> None:
        pr = self.sections()["Handle PR"]
        node = next(item for item in pr["nodes"] if item["id"] == "pipelineError")
        self.assertIn("At least one check is red", node["summary"])
        self.assertEqual({edge["label"] for edge in pr["edges"] if edge["from"] == "pipelineError"}, {"yes", "no"})

    def test_a_job_opens_its_drawing_and_a_workflow_its_section(self) -> None:
        sections = self.sections()
        tick = sections["Tick"]
        finish = next(item for item in tick["nodes"] if item["id"] == "finishEpic")
        self.assertEqual((finish["kind"], finish["href"]), ("job", "epic-finish"))
        cleanup = next(item for item in tick["nodes"] if item["id"] == "cleanup")
        self.assertEqual(cleanup["href"], flows_html.slugify("Cleanup"))
        self.assertEqual(sections["Tick"]["start"], "workflowChanges")

    def test_every_link_in_the_page_has_a_target(self) -> None:
        # parse_markdown raises for a link nobody answers.
        html = flows_html.render(CONFIG, markdown=graph.render(CONFIG))
        self.assertIn("flows-data", html)
        self.assertIn("mermaid.min.js", html)

    def test_the_job_drawings_use_only_what_the_page_reads(self) -> None:
        for diagram in self.sections().values():
            ids = {node["id"] for node in diagram["nodes"]}
            for edge in diagram["edges"]:
                self.assertIn(edge["from"], ids, diagram["title"])
                self.assertIn(edge["to"], ids, diagram["title"])

    def test_the_action_and_handoff_kinds_are_known_to_the_page(self) -> None:
        js = (ROOT / "ticketloop" / "flows_view" / "app.js").read_text(encoding="utf-8")
        for kind in re.findall(r"class (\w+)$", graph.workflow_picture(workflow.load("pull-request")), flags=re.MULTILINE):
            self.assertRegex(js, rf"\b{kind}:", kind)


if __name__ == "__main__":
    unittest.main()
