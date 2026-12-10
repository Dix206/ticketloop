"""Sentry: the project's collected errors, read and set by the supervisor only (ADR-0014).

The auth token stays on the host (registry `sentry_token_file`). What the triage agent in the run
container sees is one event without its user and with mail addresses, IP addresses and tokens
masked (`scrub`); what lands on GitHub is technical only (`technical`).

A ticket links its Sentry issue with the hidden line `<!-- sentry:<id> -->` in its body
(`link`, `linked_id`); GitHub's labels hold the rest of the state (sentry_sync.py).
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ticketloop.shell import log

# Every label the Sentry intake uses: on every intake ticket, then the one that says where it stands.
LABEL = "sentry"
TRIAGE = "sentry:triage"
NOISE = "sentry:noise"
# The ticket's state was carried over to Sentry (resolved or archived): an unresolved issue behind it now is a regression.
SYNCED = "sentry:synced"
DIGEST = "sentry:digest"
LABELS = {
    LABEL: ("362d59", "Came in from Sentry"),
    TRIAGE: ("c5def5", "A Sentry issue waiting for the triage agent"),
    NOISE: ("cfd3d7", "Triaged as noise: archived in Sentry until it escalates"),
    SYNCED: ("ededed", "Its state is carried over to Sentry"),
    DIGEST: ("362d59", "The weekly list of Sentry issues archived as noise"),
}

_LINK = re.compile(r"<!-- sentry:(\d+)(?: [a-z ]+)? -->")
# A letter-only top-level domain: `web@1.4.0` is a release, not an address.
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}\b")
_BEARER = re.compile(r"(?i)\b(bearer|token|apikey|api_key|password|secret)([\"'=: ]+)[^\s\"'&,;]{6,}")
# Request headers that carry who someone is, not what went wrong.
_PRIVATE_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "x-forwarded-for", "x-real-ip", "proxy-authorization"})
RETRY_DELAYS = (5, 20)
MAX_PAGES = 10
EVENT_CHARS = 60_000


class SentryError(RuntimeError):
    def __init__(self, status: int, message: str, call: str = "") -> None:
        # The call names which permission is missing when a token is refused (403).
        super().__init__(f"sentry: {call + ': ' if call else ''}HTTP {status}: {message[:500]}")
        self.status = status


def link(issue_id: str, *, backlog: bool = False) -> str:
    """The hidden line that ties a ticket to its Sentry issue."""
    return f"<!-- sentry:{issue_id}{' backlog' if backlog else ''} -->"


def linked_id(body: str | None) -> str | None:
    found = _LINK.search(body or "")
    return found.group(1) if found else None


def is_backlog(body: str | None) -> bool:
    found = _LINK.search(body or "")
    return bool(found and "backlog" in found.group(0))


def redact(text: str) -> str:
    """Mail addresses, IP addresses and tokens masked: what may be personal never leaves the host or the triage run."""
    text = _EMAIL.sub("<email>", text)
    text = _IPV4.sub("<ip>", text)
    text = _JWT.sub("<token>", text)
    return _BEARER.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_scrub_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_value(item) for key, item in value.items()}
    return value


def _scrub_headers(headers: Any) -> Any:
    if isinstance(headers, list):
        return [pair for pair in headers if not (isinstance(pair, list) and pair and str(pair[0]).lower() in _PRIVATE_HEADERS)]
    if isinstance(headers, dict):
        return {key: value for key, value in headers.items() if key.lower() not in _PRIVATE_HEADERS}
    return headers


def scrub(event: dict[str, Any]) -> dict[str, Any]:
    """The event as the triage agent sees it: no user, no cookies or credentials, personal strings masked."""
    event = {key: value for key, value in event.items() if key not in ("user", "_meta")}
    for entry in event.get("entries") or []:
        if isinstance(entry, dict) and entry.get("type") == "request" and isinstance(entry.get("data"), dict):
            data = {key: value for key, value in entry["data"].items() if key not in ("cookies", "env", "data")}
            data["headers"] = _scrub_headers(data.get("headers"))
            entry["data"] = data
        if isinstance(entry, dict) and entry.get("type") == "breadcrumbs" and isinstance(entry.get("data"), dict):
            # The last breadcrumbs tell what led to the error; the rest only cost room.
            crumbs = entry["data"].get("values") or []
            entry["data"] = {**entry["data"], "values": crumbs[-30:]}
    contexts = event.get("contexts")
    if isinstance(contexts, dict):
        event["contexts"] = {key: value for key, value in contexts.items() if key not in ("user", "geo")}
    tags = event.get("tags")
    if isinstance(tags, list):
        event["tags"] = [tag for tag in tags if not (isinstance(tag, dict) and str(tag.get("key", "")).startswith("user"))]
    return _scrub_value(event)


def event_text(event: dict[str, Any]) -> str:
    """The scrubbed event as JSON for the triage prompt, capped."""
    text = json.dumps(scrub(event), indent=1, ensure_ascii=False)
    return text if len(text) <= EVENT_CHARS else f"{text[:EVENT_CHARS]}\n… (cut at {EVENT_CHARS} characters)"


def _exceptions(event: dict[str, Any]) -> list[dict[str, Any]]:
    for entry in event.get("entries") or []:
        if isinstance(entry, dict) and entry.get("type") == "exception":
            return [value for value in (entry.get("data") or {}).get("values") or [] if isinstance(value, dict)]
    return []


def _frames(exception: dict[str, Any], limit: int = 12) -> list[str]:
    """The exception's in-app frames, innermost first: file, line, function."""
    frames = [frame for frame in ((exception.get("stacktrace") or {}).get("frames") or []) if isinstance(frame, dict)]
    in_app = [frame for frame in frames if frame.get("inApp")] or frames
    lines = []
    for frame in reversed(in_app[-limit:]):
        where = frame.get("filename") or frame.get("absPath") or frame.get("module") or "?"
        line = f":{frame['lineNo']}" if frame.get("lineNo") else ""
        lines.append(f"{where}{line} in {frame.get('function') or '?'}")
    return lines


def _tag(event: dict[str, Any], key: str) -> str:
    for tag in event.get("tags") or []:
        if isinstance(tag, dict) and tag.get("key") == key:
            return str(tag.get("value") or "")
    return ""


def technical(issue: dict[str, Any], event: dict[str, Any]) -> str:
    """What a ticket may carry of a Sentry issue: the error, where it happened, how often, no one's data."""
    project = (issue.get("project") or {}).get("slug", "")
    rows = [
        ("Sentry", f"[{issue.get('shortId', issue.get('id'))}]({issue.get('permalink', '')})"),
        ("Project", f"`{project}`"),
        ("Level", f"`{issue.get('level', '')}`"),
        ("Events", f"{issue.get('count', '?')} ({issue.get('userCount', '?')} users)"),
        ("First seen", str(issue.get("firstSeen", ""))),
        ("Last seen", str(issue.get("lastSeen", ""))),
        ("Release", f"`{_tag(event, 'release') or event.get('release') or '?'}`"),
        ("Environment", f"`{_tag(event, 'environment') or '?'}`"),
        ("Culprit", f"`{issue.get('culprit', '')}`"),
    ]
    text = ["| | |", "|---|---|", *(f"| {key} | {redact(value)} |" for key, value in rows)]
    for exception in _exceptions(event)[-2:]:
        text += ["", f"**`{exception.get('type', 'Error')}`**: {redact(str(exception.get('value') or ''))[:500]}"]
        frames = _frames(exception)
        if frames:
            text += ["", "```text", *(redact(frame) for frame in frames), "```"]
    if not _exceptions(event):
        message = (event.get("message") or (issue.get("metadata") or {}).get("value") or "").strip()
        if message:
            text += ["", f"Message: {redact(message)[:500]}"]
    return "\n".join(text)


@dataclass
class Sentry:
    """The organisation's API, with the project's token."""

    url: str
    org: str
    token: str

    def _request(self, method: str, path: str, *, query: dict[str, Any] | None = None, body: Any = None) -> tuple[Any, str]:
        address = f"{self.url}/api/0/{path.lstrip('/')}"
        if query:
            address += "?" + urllib.parse.urlencode(query, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        for attempt, delay in enumerate((*RETRY_DELAYS, None)):
            request = urllib.request.Request(address, data=data, method=method)
            request.add_header("Authorization", f"Bearer {self.token}")
            request.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    raw = response.read().decode() or "null"
                    return json.loads(raw), response.headers.get("Link", "")
            except urllib.error.HTTPError as error:
                text = error.read().decode(errors="replace")
                if error.code < 500 or delay is None:
                    raise SentryError(error.code, text, f"{method} {path}") from error
            except (urllib.error.URLError, TimeoutError) as error:
                if delay is None:
                    raise SentryError(0, str(error), f"{method} {path}") from error
            log(f"sentry unavailable, retry {attempt + 1} in {delay}s: {method} {path}")
            time.sleep(delay)
        raise AssertionError("unreachable")

    def get(self, path: str, **query: Any) -> Any:
        return self._request("GET", path, query=query or None)[0]

    def _pages(self, path: str, query: dict[str, Any]) -> Iterator[dict[str, Any]]:
        cursor = ""
        for _ in range(MAX_PAGES):
            data, links = self._request("GET", path, query={**query, **({"cursor": cursor} if cursor else {})})
            yield from (item for item in data or [] if isinstance(item, dict))
            cursor = _next_cursor(links)
            if not cursor:
                return

    def project_id(self, slug: str) -> str:
        return str(self.get(f"projects/{self.org}/{slug}/")["id"])

    def unresolved(self, project_ids: list[str]) -> list[dict[str, Any]]:
        """Every unresolved issue of these projects, in every environment, most recently seen first."""
        # statsPeriod is the time range searched (Sentry's default is 14 days); 90 days reaches the whole retention.
        query: dict[str, Any] = {
            "project": project_ids,
            "query": "is:unresolved",
            "sort": "date",
            "limit": 100,
            "statsPeriod": "90d",
            "groupStatsPeriod": "",
        }
        try:
            return list(self._pages(f"organizations/{self.org}/issues/", query))
        except SentryError as error:
            if error.status != 400:
                raise
            # A plan that keeps less than 90 days refuses the range: Sentry's default range then.
            del query["statsPeriod"]
            return list(self._pages(f"organizations/{self.org}/issues/", query))

    def issue(self, issue_id: str) -> dict[str, Any]:
        return self.get(f"organizations/{self.org}/issues/{issue_id}/")

    def latest_event(self, issue_id: str) -> dict[str, Any]:
        return self.get(f"organizations/{self.org}/issues/{issue_id}/events/latest/")

    def _update(self, issue_id: str, body: dict[str, Any]) -> None:
        self._request("PUT", f"organizations/{self.org}/issues/", query={"id": issue_id}, body=body)

    def archive(self, issue_id: str) -> None:
        """Archived until it escalates: Sentry brings it back by itself when it gets much more frequent."""
        self._update(issue_id, {"status": "ignored", "substatus": "archived_until_escalating", "statusDetails": {}})

    def resolve(self, issue_id: str) -> None:
        """Resolved in the next release, or plainly when the project has no releases; a later event is a regression."""
        try:
            self._update(issue_id, {"status": "resolved", "statusDetails": {"inNextRelease": True}})
        except SentryError as error:
            if error.status >= 500:
                raise
            self._update(issue_id, {"status": "resolved", "statusDetails": {}})


def _next_cursor(links: str) -> str:
    """The cursor of the next page from Sentry's Link header, empty when there are no more results."""
    for part in links.split(","):
        if 'rel="next"' in part and 'results="true"' in part:
            found = re.search(r'cursor="([^"]+)"', part)
            if found:
                return found.group(1)
    return ""
