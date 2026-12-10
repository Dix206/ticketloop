from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from tests.ticketloop.fixtures import CONFIG
from ticketloop import sentry, sentry_sync
from ticketloop.config import Config
from ticketloop.project import SentrySpec

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC).timestamp()  # a Monday
DAY = 24 * 3600


def _stamp(seconds_ago: float) -> str:
    return datetime.fromtimestamp(NOW - seconds_ago, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self.issues = issues
        self.created: list[dict[str, Any]] = []
        self.labelled: list[tuple[int, tuple[str, ...]]] = []

    def ensure_labels(self, labels: dict[str, Any] | None = None) -> list[str]:
        return []

    def labelled_issues(self, label: str) -> list[dict[str, Any]]:
        return [issue for issue in self.issues if label in {item["name"] for item in issue.get("labels", [])}]

    def add_labels(self, number: int, *labels: str) -> None:
        self.labelled.append((number, labels))

    def create_issue(self, *, title: str, body: str, labels: list[str]) -> int:
        number = 1000 + len(self.created)
        self.created.append({"number": number, "title": title, "body": body, "labels": labels})
        return number


class FakeSentry:
    def __init__(self, unresolved: list[dict[str, Any]]) -> None:
        self.open = unresolved
        self.calls: list[tuple[str, str]] = []

    def project_id(self, slug: str) -> str:
        return {"veridu-webapp": "1", "veridu-backend": "2"}[slug]

    def unresolved(self, project_ids: list[str]) -> list[dict[str, Any]]:
        return self.open

    def latest_event(self, issue_id: str) -> dict[str, Any]:
        return {"tags": [{"key": "environment", "value": "production"}]}

    def archive(self, issue_id: str) -> None:
        self.calls.append(("archive", issue_id))

    def resolve(self, issue_id: str) -> None:
        self.calls.append(("resolve", issue_id))


def _ticket(
    number: int,
    issue_id: str,
    *labels: str,
    state: str = "open",
    reason: str | None = None,
    backlog: bool = False,
    created: float = 3 * DAY,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Sentry: {issue_id}",
        "body": f"{sentry.link(issue_id, backlog=backlog)}\n\ntext",
        "labels": [{"name": name} for name in (sentry.LABEL, *labels)],
        "state": state,
        "state_reason": reason,
        "created_at": _stamp(created),
        "closed_at": _stamp(DAY) if state == "closed" else None,
    }


def _issue(issue_id: str, first_seen: float) -> dict[str, Any]:
    return {"id": issue_id, "title": f"Error {issue_id}", "firstSeen": _stamp(first_seen), "project": {"slug": "veridu-webapp"}}


def _config(backlog_per_day: int = 10) -> Config:
    spec = SentrySpec(
        url="https://de.sentry.io", org="veridu-ug", projects=("veridu-webapp", "veridu-backend"), backlog_per_day=backlog_per_day
    )
    return replace(CONFIG, sentry_token="t", spec=replace(CONFIG.spec, sentry=spec))


class Sync(unittest.TestCase):
    def _run(
        self, tickets: list[dict[str, Any]], unresolved: list[dict[str, Any]], **kw: Any
    ) -> tuple[sentry_sync.Report, FakeGitHub, FakeSentry]:
        github, client = FakeGitHub(tickets), FakeSentry(unresolved)
        report = sentry_sync.sync(_config(**kw), github, client, now=NOW)  # type: ignore[arg-type]
        return report, github, client

    def test_a_merged_fix_resolves_and_a_dropped_ticket_archives(self):
        tickets = [
            _ticket(1, "11", state="closed", reason="completed"),
            _ticket(2, "22", state="closed", reason="not_planned"),
            _ticket(3, "33", sentry.SYNCED, state="closed", reason="completed"),
            _ticket(4, "44"),
        ]
        report, github, client = self._run(tickets, [])
        self.assertEqual(client.calls, [("resolve", "11"), ("archive", "22")])
        self.assertEqual(report.synced, [1, 2])
        self.assertEqual(github.labelled, [(1, (sentry.SYNCED,)), (2, (sentry.SYNCED,))])

    def test_a_new_issue_becomes_a_triage_ticket_and_an_open_one_is_left_alone(self):
        report, github, _ = self._run([_ticket(4, "44")], [_issue("44", 2 * DAY), _issue("55", 3600)])
        self.assertEqual(len(github.created), 1)
        created = github.created[0]
        self.assertEqual(created["labels"], [sentry.LABEL, sentry.TRIAGE])
        self.assertEqual(sentry.linked_id(created["body"]), "55")
        self.assertFalse(sentry.is_backlog(created["body"]))
        self.assertEqual(created["title"], "Sentry: Error 55")

    def test_the_backlog_comes_in_at_most_its_daily_share(self):
        already = [_ticket(n, str(n), state="open", backlog=True, created=3600) for n in (1, 2)]
        old = [_issue(str(100 + n), 30 * DAY) for n in range(5)]
        _, github, _ = self._run(already, [*old, _issue("200", 60)], backlog_per_day=3)
        linked = [sentry.linked_id(issue["body"]) for issue in github.created]
        self.assertEqual(linked, ["100", "200"])
        self.assertTrue(sentry.is_backlog(github.created[0]["body"]))

    def test_an_unresolved_issue_after_a_synced_fix_is_a_regression(self):
        tickets = [_ticket(7, "77", sentry.SYNCED, state="closed", reason="completed")]
        _, github, _ = self._run(tickets, [_issue("77", 30 * DAY)])
        self.assertEqual(len(github.created), 1)
        self.assertIn("regressed after the fix of #7", github.created[0]["body"])
        # A regression is never held back by the backlog share.
        self.assertFalse(sentry.is_backlog(github.created[0]["body"]))

    def test_escalated_noise_comes_back_naming_the_old_ticket(self):
        tickets = [_ticket(8, "88", sentry.SYNCED, sentry.NOISE, state="closed", reason="not_planned")]
        _, github, _ = self._run(tickets, [_issue("88", 30 * DAY)])
        self.assertIn("escalated after it was archived as noise in #8", github.created[0]["body"])

    def test_the_digest_lists_last_weeks_noise_once(self):
        noise = _ticket(8, "88", sentry.SYNCED, sentry.NOISE, state="closed", reason="not_planned")
        noise["closed_at"] = _stamp(3 * DAY)  # Friday of last week
        report, github, _ = self._run([noise], [])
        self.assertEqual(report.digest, 1000)
        self.assertEqual(github.created[0]["title"], "Sentry noise of 2026-W50")
        self.assertIn("- #8 Sentry: 88", github.created[0]["body"])
        digest = {**github.created[0], "labels": [{"name": sentry.LABEL}, {"name": sentry.DIGEST}]}
        report, github, _ = self._run([noise, digest], [])
        self.assertIsNone(report.digest)


class Due(unittest.TestCase):
    def test_a_pass_runs_at_most_every_ten_minutes(self):
        with TemporaryDirectory() as tmp:
            stamp = Path(tmp) / sentry_sync.STAMP
            self.assertTrue(sentry_sync._due(stamp, NOW))
            stamp.touch()
            now = stamp.stat().st_mtime
            self.assertFalse(sentry_sync._due(stamp, now + 60))
            self.assertTrue(sentry_sync._due(stamp, now + sentry_sync.EVERY_SEC))


if __name__ == "__main__":
    unittest.main()
