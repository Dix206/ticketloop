from __future__ import annotations

import json
import unittest

from ticketloop import contract, sentry
from ticketloop.flows import defect_body

EVENT = {
    "id": "e1",
    "user": {"email": "anna@schule.de", "ip_address": "203.0.113.9", "id": "u-77"},
    "contexts": {"user": {"id": "u-77"}, "browser": {"name": "Chrome"}},
    "tags": [{"key": "environment", "value": "production"}, {"key": "release", "value": "web@1.4.0"}, {"key": "user.email", "value": "x"}],
    "entries": [
        {
            "type": "exception",
            "data": {
                "values": [
                    {
                        "type": "TypeError",
                        "value": "Cannot read properties of undefined (reading 'name') for anna@schule.de",
                        "stacktrace": {
                            "frames": [
                                {"filename": "node_modules/react-dom.js", "lineNo": 1, "function": "render", "inApp": False},
                                {"filename": "src/features/classes/ClassCard.tsx", "lineNo": 42, "function": "ClassCard", "inApp": True},
                            ]
                        },
                    }
                ]
            },
        },
        {
            "type": "request",
            "data": {
                "url": "https://app.veridu.de/classes",
                "cookies": [["session", "abc"]],
                "headers": [["Authorization", "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlMTIz"], ["Accept", "text/html"]],
                "data": {"comment": "mein Name ist Anna"},
            },
        },
        {"type": "breadcrumbs", "data": {"values": [{"message": f"crumb {n}"} for n in range(50)]}},
    ],
}
ISSUE = {
    "id": "4711",
    "shortId": "VERIDU-WEBAPP-1A",
    "permalink": "https://veridu-ug.sentry.io/issues/4711/",
    "project": {"slug": "veridu-webapp"},
    "level": "error",
    "count": "12",
    "userCount": 3,
    "firstSeen": "2026-12-01T10:00:00Z",
    "lastSeen": "2026-12-09T10:00:00Z",
    "culprit": "ClassCard(src/features/classes/ClassCard)",
    "title": "TypeError: Cannot read properties of undefined",
}


class Scrub(unittest.TestCase):
    def test_the_triager_never_sees_who_it_happened_to(self):
        text = json.dumps(sentry.scrub(EVENT))
        for private in ("anna@schule.de", "203.0.113.9", "u-77", "session", "Bearer eyJ", "mein Name ist Anna", "user.email"):
            self.assertNotIn(private, text)
        self.assertIn("ClassCard.tsx", text)
        self.assertIn("Chrome", text)

    def test_only_the_last_breadcrumbs_stay(self):
        crumbs = next(entry for entry in sentry.scrub(EVENT)["entries"] if entry["type"] == "breadcrumbs")["data"]["values"]
        self.assertEqual(len(crumbs), 30)
        self.assertEqual(crumbs[-1]["message"], "crumb 49")

    def test_redact_masks_mail_ip_and_tokens(self):
        self.assertEqual(sentry.redact("a@b.de at 10.0.0.1 token=abcdef123"), "<email> at <ip> token=<redacted>")


class Technical(unittest.TestCase):
    def test_the_ticket_carries_the_error_and_where_not_the_person(self):
        text = sentry.technical(ISSUE, EVENT)
        self.assertIn("[VERIDU-WEBAPP-1A](https://veridu-ug.sentry.io/issues/4711/)", text)
        self.assertIn("`web@1.4.0`", text)
        self.assertIn("`production`", text)
        self.assertIn("**`TypeError`**", text)
        self.assertIn("src/features/classes/ClassCard.tsx:42 in ClassCard", text)
        self.assertNotIn("react-dom", text)
        self.assertNotIn("anna@schule.de", text)
        self.assertIn("<email>", text)


class Link(unittest.TestCase):
    def test_the_link_line_round_trips(self):
        self.assertEqual(sentry.linked_id(f"x\n{sentry.link('4711', backlog=True)}\n"), "4711")
        self.assertTrue(sentry.is_backlog(sentry.link("4711", backlog=True)))
        self.assertFalse(sentry.is_backlog(sentry.link("4711")))
        self.assertIsNone(sentry.linked_id("no link"))

    def test_next_cursor_only_while_there_are_results(self):
        more = '<https://x/?cursor=0:0:1>; rel="previous"; results="false"; cursor="0:0:1", <https://x/?cursor=0:100:0>; rel="next"; results="true"; cursor="0:100:0"'
        self.assertEqual(sentry._next_cursor(more), "0:100:0")
        self.assertEqual(sentry._next_cursor(more.replace('results="true"', 'results="false"')), "")


class DefectBody(unittest.TestCase):
    def test_a_defect_becomes_a_valid_fix_ticket(self):
        before = f"{sentry.link('4711', backlog=True)}\n\nThis Sentry issue regressed after the fix of #12.\n\nA Sentry issue; …"
        verdict = {
            "verdict": "defect",
            "observed": "The class card throws for anna@schule.de when a class has no teacher.",
            "expected": "The card shows the class without a teacher.",
            "steps": "Open the class overview with a class without teacher.",
        }
        body = defect_body(before, verdict, "| Sentry | x |")
        self.assertTrue(body.startswith(sentry.link("4711", backlog=True)))
        self.assertIn("This Sentry issue regressed after the fix of #12.", body)
        self.assertNotIn("anna@schule.de", body)
        self.assertNotIn("## Agent", body)
        parsed = contract.parse_ticket(body, "acceptance-criteria", ("impl", "fix"), (), issue_type="Bug")
        self.assertEqual(parsed.type, "fix")
        self.assertEqual(len(parsed.deliverables), 2)


if __name__ == "__main__":
    unittest.main()


class Client(unittest.TestCase):
    def test_a_refused_range_falls_back_to_sentrys_default(self):
        client = sentry.Sentry("https://de.sentry.io", "o", "t")
        seen: list[dict] = []

        def request(method, path, *, query=None, body=None):
            seen.append(dict(query or {}))
            if "statsPeriod" in (query or {}):
                raise sentry.SentryError(400, "invalid date range")
            return [{"id": "1"}], ""

        client._request = request  # type: ignore[method-assign]
        self.assertEqual(client.unresolved(["7"]), [{"id": "1"}])
        self.assertEqual(seen[0]["statsPeriod"], "90d")
        self.assertNotIn("statsPeriod", seen[1])

    def test_resolve_falls_back_to_plain_resolved_without_releases(self):
        client = sentry.Sentry("https://de.sentry.io", "o", "t")
        bodies: list[dict] = []

        def request(method, path, *, query=None, body=None):
            bodies.append(body)
            if body["statusDetails"]:
                raise sentry.SentryError(400, "no release")
            return None, ""

        client._request = request  # type: ignore[method-assign]
        client.resolve("9")
        self.assertEqual(
            bodies, [{"status": "resolved", "statusDetails": {"inNextRelease": True}}, {"status": "resolved", "statusDetails": {}}]
        )


class Refused(unittest.TestCase):
    def test_a_refused_call_names_itself(self):
        import urllib.error
        from unittest import mock

        error = urllib.error.HTTPError("https://x", 403, "Forbidden", {}, None)  # type: ignore[arg-type]
        error.read = lambda: b'{"detail":"You do not have permission"}'  # type: ignore[method-assign]
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(sentry.SentryError) as caught:
                sentry.Sentry("https://de.sentry.io", "o", "t").project_id("web")
        self.assertIn("GET projects/o/web/: HTTP 403", str(caught.exception))
        self.assertEqual(caught.exception.status, 403)
