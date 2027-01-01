"""Thin wrapper over the `gh` CLI. Every call carries the project's bot token (`GH_TOKEN`)."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ticketloop import marker
from ticketloop.model import LABELS, LIVE_CONTEXT
from ticketloop.shell import CommandError, log, run


def _decode_pages(text: str) -> Any:
    """`gh api --paginate` prints one JSON document per page; arrays are flattened."""
    decoder = json.JSONDecoder()
    position, documents = 0, []
    text = text.strip()
    while position < len(text):
        document, position = decoder.raw_decode(text, position)
        documents.append(document)
        while position < len(text) and text[position].isspace():
            position += 1
    if len(documents) == 1:
        return documents[0]
    if all(isinstance(document, list) for document in documents):
        return [item for document in documents for item in document]
    return documents


# Job conclusions that, with no step behind them, mean GitHub never started the job.
_NEVER_STARTED = ("failure", "startup_failure")


def _status_state(state: str) -> str:
    state = (state or "").lower()
    return {"expected": "pending", "error": "failure"}.get(state, state)


_ISSUE_TYPES_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { issueTypes(first: 50) { nodes { name isEnabled } } }
}
"""

_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          resolvedBy { login }
          path
          line
          comments(first: 20) { nodes { author { login } body url } }
        }
      }
    }
  }
}
"""
_REPLY_MUTATION = """
mutation($id: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $id, body: $body}) { comment { id } }
}
"""
_RESOLVE_MUTATION = """
mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } }
}
"""


# GitHub's own outages: 503 means the request was not served, so it is retried whatever it does; a 502 or 504 may
# have been served after all, so only a read is retried. Without this one hiccup crashes the job into needs-human.
_UNAVAILABLE = re.compile(r"HTTP 503\b|No server is currently available")
_GATEWAY = re.compile(r"HTTP 50[24]\b")
RETRY_DELAYS = (5, 20)


def _transient(cmd: Sequence[str], output: str) -> bool:
    if _UNAVAILABLE.search(output):
        return True
    return bool(_GATEWAY.search(output)) and list(cmd[:4]) == ["gh", "api", "-X", "GET"]


def _items(data: Any, key: str) -> list[dict[str, Any]]:
    """The `key` list of an object endpoint, whether `--paginate` returned one page or several."""
    pages = data if isinstance(data, list) else [data or {}]
    return [item for page in pages for item in page.get(key, [])]


def _second_after(stamp: str) -> str:
    """`2026-11-15T23:55:25Z` → `2026-11-15T23:55:26`: lines up to the end of the step's last second belong to it."""
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ") + timedelta(seconds=1)
    except ValueError:
        return ""
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class GitHub:
    def __init__(self, repo: str, token: str = "") -> None:
        self.repo = repo
        # One process serves several projects: the token goes with every call, never into os.environ.
        self.token = token
        self._me = ""
        self._trusted: dict[str, bool] = {}

    def _run(self, cmd: list[str], **kwargs: Any) -> Any:
        env = {"GH_TOKEN": self.token} if self.token else None
        for delay in RETRY_DELAYS:
            try:
                return run(cmd, env=env, **kwargs)
            except CommandError as error:
                if not _transient(cmd, error.output):
                    raise
                log(f"github unavailable, retrying in {delay}s: {' '.join(cmd[:4])} ...")
                time.sleep(delay)
        return run(cmd, env=env, **kwargs)

    # ── transport ────────────────────────────────────────────────────────────

    def api(self, path: str, *, method: str = "GET", body: dict[str, Any] | None = None, paginate: bool = False) -> Any:
        cmd = ["gh", "api", "-X", method, path.replace("{repo}", self.repo)]
        if paginate:
            cmd.append("--paginate")
        if body is not None:
            cmd += ["--input", "-"]
        result = self._run(cmd, input_text=json.dumps(body) if body is not None else None)
        return _decode_pages(result.stdout) if result.stdout.strip() else None

    def api_or_none(self, path: str) -> Any:
        try:
            return self.api(path)
        except CommandError as error:
            if "HTTP 404" in error.output:
                return None
            raise

    # ── issues ───────────────────────────────────────────────────────────────

    def open_issues(self) -> list[dict[str, Any]]:
        items = self.api("repos/{repo}/issues?state=open&per_page=100", paginate=True) or []
        return [item for item in items if "pull_request" not in item]

    def issue(self, number: int) -> dict[str, Any]:
        return self.api(f"repos/{{repo}}/issues/{number}")

    def parent(self, number: int) -> dict[str, Any] | None:
        return self.api_or_none(f"repos/{{repo}}/issues/{number}/parent")

    def sub_issues(self, number: int) -> list[dict[str, Any]]:
        return self.api(f"repos/{{repo}}/issues/{number}/sub_issues?per_page=100", paginate=True) or []

    def blocked_by(self, number: int) -> list[dict[str, Any]]:
        return self.api_or_none(f"repos/{{repo}}/issues/{number}/dependencies/blocked_by?per_page=100") or []

    def comment(self, number: int, body: str) -> dict[str, Any] | None:
        return self.api(f"repos/{{repo}}/issues/{number}/comments", method="POST", body={"body": body})

    def issue_comments(self, number: int) -> list[dict[str, Any]]:
        return self.api(f"repos/{{repo}}/issues/{number}/comments?per_page=100", paginate=True) or []

    def add_labels(self, number: int, *labels: str) -> None:
        self.api(f"repos/{{repo}}/issues/{number}/labels", method="POST", body={"labels": list(labels)})

    def remove_label(self, number: int, label: str) -> None:
        try:
            self.api(f"repos/{{repo}}/issues/{number}/labels/{label.replace(':', '%3A')}", method="DELETE")
        except CommandError as error:
            if "HTTP 404" not in error.output:
                raise

    def close_issue(self, number: int, comment: str) -> None:
        self.comment(number, comment)
        self.api(f"repos/{{repo}}/issues/{number}", method="PATCH", body={"state": "closed", "state_reason": "completed"})

    def labelled_issues(self, label: str) -> list[dict[str, Any]]:
        """Every issue with `label`, open and closed, pull requests left out."""
        path = f"repos/{{repo}}/issues?labels={quote(label, safe='')}&state=all&per_page=100"
        return [item for item in self.api(path, paginate=True) or [] if "pull_request" not in item]

    def create_issue(self, *, title: str, body: str, labels: Sequence[str]) -> int:
        created = self.api("repos/{repo}/issues", method="POST", body={"title": title, "body": body, "labels": list(labels)})
        return int(created["number"])

    def edit_issue(self, number: int, *, title: str | None = None, body: str | None = None) -> None:
        changes = {key: value for key, value in (("title", title), ("body", body)) if value is not None}
        self.api(f"repos/{{repo}}/issues/{number}", method="PATCH", body=changes)

    def set_issue_type(self, number: int, issue_type: str) -> None:
        """Set the issue's GitHub issue type (contract.ISSUE_TYPES) by its name."""
        self.api(f"repos/{{repo}}/issues/{number}", method="PATCH", body={"type": issue_type})

    def issue_types(self) -> list[str]:
        """The names of the issue types the repository's organization offers (enabled ones only)."""
        owner, name = self.repo.split("/", 1)
        data = self.graphql(_ISSUE_TYPES_QUERY, owner=owner, name=name)
        nodes = ((data.get("repository") or {}).get("issueTypes") or {}).get("nodes") or []
        return [str(node["name"]) for node in nodes if node.get("isEnabled", True)]

    def close_not_planned(self, number: int) -> None:
        self.api(f"repos/{{repo}}/issues/{number}", method="PATCH", body={"state": "closed", "state_reason": "not_planned"})

    def ensure_labels(self, labels: dict[str, tuple[str, str]] | None = None) -> list[str]:
        existing = {label["name"] for label in self.api("repos/{repo}/labels?per_page=100", paginate=True) or []}
        created = []
        for name, (color, description) in (labels or LABELS).items():
            if name not in existing:
                self.api("repos/{repo}/labels", method="POST", body={"name": name, "color": color, "description": description})
                created.append(name)
        return created

    # ── marker comment ───────────────────────────────────────────────────────

    def read_marker(self, number: int) -> tuple[int | None, dict[str, Any]]:
        comments = self.api(f"repos/{{repo}}/issues/{number}/comments?per_page=100", paginate=True) or []
        for item in comments:
            state = marker.parse(item.get("body", ""))
            if state is not None:
                return item["id"], state
        return None, {}

    def write_marker(self, number: int, state: dict[str, Any]) -> None:
        comment_id, _ = self.read_marker(number)
        body = marker.render(state, marker.summarize(state))
        if comment_id is None:
            self.comment(number, body)
        else:
            self.api(f"repos/{{repo}}/issues/comments/{comment_id}", method="PATCH", body={"body": body})

    def tagged_comment(self, number: int, tag: str) -> dict[str, Any] | None:
        comments = self.api(f"repos/{{repo}}/issues/{number}/comments?per_page=100", paginate=True) or []
        return next((item for item in comments if (item.get("body") or "").startswith(tag)), None)

    def upsert_tagged_comment(self, number: int, tag: str, body: str) -> None:
        """One comment per issue that starts with `tag`, edited in place."""
        existing = self.tagged_comment(number, tag)
        if existing is None:
            self.comment(number, body)
        else:
            self.api(f"repos/{{repo}}/issues/comments/{existing['id']}", method="PATCH", body={"body": body})

    def update_marker(self, number: int, **changes: Any) -> dict[str, Any]:
        _, state = self.read_marker(number)
        state = {**state, **changes}
        self.write_marker(number, state)
        return state

    # ── pull requests ────────────────────────────────────────────────────────

    def open_pull_requests(self) -> list[dict[str, Any]]:
        return self.api("repos/{repo}/pulls?state=open&per_page=100", paginate=True) or []

    def pull_request(self, number: int) -> dict[str, Any]:
        return self.api(f"repos/{{repo}}/pulls/{number}")

    def recently_closed(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.api(f"repos/{{repo}}/pulls?state=closed&sort=updated&direction=desc&per_page={limit}") or []

    def recently_merged(self, limit: int = 50) -> list[dict[str, Any]]:
        return [item for item in self.recently_closed(limit) if item.get("merged_at")]

    def behind_by(self, *, base: str, head: str) -> int:
        """Commits on `base` that `head` does not contain yet."""
        return int((self.api(f"repos/{{repo}}/compare/{base}...{head}") or {}).get("behind_by", 0))

    def merged_base_parent(self, sha: str) -> str | None:
        """The PR head a merge commit continues (its first parent), or None when `sha` is no two-parent merge."""
        parents = (self.api(f"repos/{{repo}}/commits/{sha}") or {}).get("parents", [])
        return parents[0]["sha"] if len(parents) == 2 else None

    def pull_request_blobs(self, *, base: str, head: str) -> dict[str, str] | None:
        """File → blob SHA of what `head` changes against `base`; None when the list may be cut (one page of 100)."""
        files = (self.api(f"repos/{{repo}}/compare/{base}...{head}?per_page=100") or {}).get("files", [])
        return {item["filename"]: item.get("sha", "") for item in files} if 0 < len(files) < 100 else None

    def update_branch(self, number: int, *, head_sha: str) -> None:
        """Merge the base into the PR head on GitHub's side (only for unprotected heads)."""
        self.api(f"repos/{{repo}}/pulls/{number}/update-branch", method="PUT", body={"expected_head_sha": head_sha})

    def create_pull_request(self, *, head: str, base: str, title: str, body: str) -> int:
        created = self.api("repos/{repo}/pulls", method="POST", body={"head": head, "base": base, "title": title, "body": body})
        return created["number"]

    def set_pull_request_body(self, number: int, body: str) -> None:
        self.api(f"repos/{{repo}}/pulls/{number}", method="PATCH", body={"body": body})

    def pull_request_files(self, number: int) -> list[str]:
        return [item["filename"] for item in self.api(f"repos/{{repo}}/pulls/{number}/files?per_page=100", paginate=True) or []]

    def find_pull_request(self, *, head: str, base: str) -> int | None:
        owner = self.repo.split("/")[0]
        items = self.api(f"repos/{{repo}}/pulls?state=open&head={owner}:{head}&base={base}") or []
        return items[0]["number"] if items else None

    def merge(self, number: int, *, method: str, auto: bool = False) -> None:
        cmd = ["gh", "pr", "merge", str(number), f"--{method}", "--repo", self.repo]
        if auto:
            cmd.append("--auto")
        self._run(cmd)

    def merge_head(self, number: int, *, sha: str, method: str) -> None:
        """Merge the PR only if its head is still `sha` (the commit the verdict belongs to)."""
        self.api(f"repos/{{repo}}/pulls/{number}/merge", method="PUT", body={"merge_method": method, "sha": sha})

    def close_pull_request(self, number: int, comment: str) -> None:
        self.comment(number, comment)
        self.api(f"repos/{{repo}}/pulls/{number}", method="PATCH", body={"state": "closed"})

    def post_review(self, number: int, *, sha: str, body: str, comments: list[dict[str, Any]]) -> None:
        payload: dict[str, Any] = {"commit_id": sha, "body": body, "event": "COMMENT"}
        if comments:
            payload["comments"] = comments
        try:
            self.api(f"repos/{{repo}}/pulls/{number}/reviews", method="POST", body=payload)
        except CommandError:
            # A finding outside the diff makes GitHub reject the whole review; keep them all as text.
            listing = "\n".join(f"- `{c['path']}:{c.get('line', '?')}` — {c['body']}" for c in comments)
            self.api(
                f"repos/{{repo}}/pulls/{number}/reviews",
                method="POST",
                body={"commit_id": sha, "body": f"{body}\n\n{listing}", "event": "COMMENT"},
            )

    # ── review threads (GraphQL) ─────────────────────────────────────────────

    def graphql(self, query: str, **variables: Any) -> dict[str, Any]:
        data = self.api("graphql", method="POST", body={"query": query, "variables": variables}) or {}
        if data.get("errors"):
            raise CommandError(["gh", "api", "graphql"], 1, json.dumps(data["errors"])[:2000])
        return data.get("data") or {}

    def review_threads(self, number: int) -> list[dict[str, Any]]:
        """Every review thread of a PR: id, whether it is resolved, where it sits, and its comments (author, text)."""
        owner, _, name = self.repo.partition("/")
        threads: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            data = self.graphql(_THREADS_QUERY, owner=owner, name=name, number=number, after=cursor)
            page = ((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
            for node in page.get("nodes") or []:
                comments = [
                    {
                        "author": ((item.get("author") or {}).get("login") or ""),
                        "body": item.get("body") or "",
                        "url": item.get("url") or "",
                    }
                    for item in (node.get("comments") or {}).get("nodes") or []
                ]
                threads.append(
                    {
                        "id": node["id"],
                        "resolved": bool(node.get("isResolved")),
                        "outdated": bool(node.get("isOutdated")),
                        "resolved_by": ((node.get("resolvedBy") or {}).get("login") or ""),
                        "path": node.get("path") or "",
                        "line": node.get("line") or 0,
                        "comments": comments,
                    }
                )
            info = page.get("pageInfo") or {}
            if not info.get("hasNextPage"):
                return threads
            cursor = info.get("endCursor")

    def me(self) -> str:
        """The login the project's token acts as: what the supervisor's own comments and reviews are written by."""
        if not self._me:
            self._me = str((self.api("user") or {}).get("login") or "")
        return self._me

    def trusts(self, login: str) -> bool:
        """Whether `login` is the supervisor itself or may write to the repository. Anyone else may comment, but is no input for an agent."""
        if not login:
            return False
        if login not in self._trusted:
            if login == self.me():
                self._trusted[login] = True
            else:
                try:
                    permission = (self.api(f"repos/{{repo}}/collaborators/{login}/permission") or {}).get("permission")
                except CommandError:
                    permission = None
                self._trusted[login] = permission in ("admin", "maintain", "write")
        return self._trusted[login]

    def trusted_threads(self, number: int) -> list[dict[str, Any]]:
        """The open review threads a trusted author started, each with only its trusted comments.

        What the fixer reads and answers: text from anyone who can merely comment would be a prompt
        for an agent that writes code into the PR."""
        return self._trusted_threads(number, resolved=False)

    def settled_threads(self, number: int) -> list[dict[str, Any]]:
        """The resolved review threads a trusted author started, each with only its trusted comments: what the next review must know."""
        return self._trusted_threads(number, resolved=True)

    def _trusted_threads(self, number: int, *, resolved: bool) -> list[dict[str, Any]]:
        found = []
        for thread in self.review_threads(number):
            if thread["resolved"] is not resolved or not thread["comments"] or not self.trusts(thread["comments"][0]["author"]):
                continue
            found.append({**thread, "comments": [c for c in thread["comments"] if self.trusts(c["author"])]})
        return found

    def open_thread_count(self, number: int) -> int:
        return len(self.trusted_threads(number))

    def reply_to_thread(self, thread_id: str, body: str) -> None:
        self.graphql(_REPLY_MUTATION, id=thread_id, body=body)

    def resolve_thread(self, thread_id: str) -> None:
        self.graphql(_RESOLVE_MUTATION, id=thread_id)

    # ── statuses and checks ──────────────────────────────────────────────────

    def statuses(self, sha: str) -> dict[str, str]:
        """Status context → state of a commit, as GitHub reports it (`pending`, `success`, `failure`, `error`)."""
        combined = self.api(f"repos/{{repo}}/commits/{sha}/status") or {}
        return {status.get("context", ""): status.get("state", "") for status in combined.get("statuses", [])}

    def status_of(self, sha: str, context: str) -> str | None:
        return self.statuses(sha).get(context)

    def set_status(self, sha: str, *, context: str, state: str, description: str) -> None:
        self.api(
            f"repos/{{repo}}/statuses/{sha}",
            method="POST",
            body={"state": state, "context": context, "description": description[:140]},
        )

    def ci_state(self, sha: str) -> dict[str, tuple[str, str]]:
        """Check name → (conclusion, job URL) of a commit, read without the Checks API.

        A fine-grained PAT cannot read check runs (there is no such permission), which is what
        `gh pr view --json statusCheckRollup` needs. Workflow jobs (Actions: Read) carry the same
        names as the check runs, so this is the same picture; commit statuses come on top.
        Of several runs of one workflow (push and pull_request) the newest job wins.
        """
        runs = _items(self.api(f"repos/{{repo}}/actions/runs?head_sha={sha}&per_page=100", paginate=True), "workflow_runs")
        state: dict[str, tuple[str, str]] = {}
        for item in sorted(runs, key=lambda run_: run_.get("created_at", "")):
            jobs = _items(self.api(f"repos/{{repo}}/actions/runs/{item['id']}/jobs?per_page=100", paginate=True), "jobs")
            if not jobs:
                # Queued, or ended before any job existed (startup_failure): the run stands in for them.
                done = item.get("status") == "completed"
                state[item.get("name", "")] = ((item.get("conclusion") or "").lower() if done else "pending", item.get("html_url", ""))
            for job in jobs:
                done = job.get("status") == "completed"
                state[job.get("name", "")] = ((job.get("conclusion") or "").lower() if done else "pending", job.get("html_url", ""))
        for status in (self.api(f"repos/{{repo}}/commits/{sha}/status") or {}).get("statuses", []):
            state[status.get("context", "")] = (_status_state(status.get("state", "")), "")
        state.pop(LIVE_CONTEXT, None)
        return state

    def _head_sha(self, number: int) -> str:
        return self.api(f"repos/{{repo}}/pulls/{number}")["head"]["sha"]

    def pr_checks(self, number: int, head_sha: str | None = None) -> dict[str, str]:
        return {name: conclusion for name, (conclusion, _) in self.ci_state(head_sha or self._head_sha(number)).items()}

    def check_links(self, number: int, head_sha: str | None = None) -> dict[str, str]:
        """Check name → its Actions job URL (empty for statuses)."""
        return {name: link for name, (_, link) in self.ci_state(head_sha or self._head_sha(number)).items()}

    # ── Actions ──────────────────────────────────────────────────────────────

    def checks_that_never_ran(self, number: int, names: Sequence[str]) -> list[str]:
        """Of the red checks `names` of a PR, those whose Actions job ended without running a single step.

        That is not a code problem: GitHub did not start the job (an exhausted Actions budget or spending
        limit, a failed payment, no runner), so there is no log and nothing a fixer could change.
        Statuses (no job behind them) and checks that cannot be read count as having run.
        """
        links = self.check_links(number)
        never: list[str] = []
        for name in names:
            job = re.search(r"/actions/runs/\d+/job/(\d+)", links.get(name, ""))
            run_only = re.search(r"/actions/runs/(\d+)$", links.get(name, ""))
            try:
                if job:
                    data = self.api_or_none(f"repos/{{repo}}/actions/jobs/{job.group(1)}") or {}
                    if data.get("conclusion") in _NEVER_STARTED and not data.get("steps"):
                        never.append(name)
                elif run_only:
                    data = self.api_or_none(f"repos/{{repo}}/actions/runs/{run_only.group(1)}") or {}
                    if data.get("conclusion") == "startup_failure":
                        never.append(name)
            except CommandError as error:
                log(f"could not tell whether check {name!r} ran: {error.output[-200:]}")
        return never

    def failed_log(self, run_id: str, job_id: str) -> str:
        """`gh run view --log-failed` of one job: "<job>\t<step>\t<line>" for every failed step."""
        result = self._run(["gh", "run", "view", run_id, "--job", job_id, "--log-failed", "--repo", self.repo], check=False)
        text = result.stdout
        if not text.strip():
            # `--log-failed` prints nothing (exit 0) for jobs of reusable workflows ("Backend Quality / Code Quality").
            # The job's own log through the REST API is there, so cut the failed steps out of it.
            try:
                text = self.failed_log_from_job(job_id)
            except CommandError as error:
                log(f"log of job {job_id} not readable through the API: {error.output[-200:]}")
        return text or result.stderr

    def failed_log_from_job(self, job_id: str) -> str:
        """The failed steps of one job as `--log-failed` would print them, from `actions/jobs/<id>` and its raw log.

        Log lines are assigned to a step by their timestamp (the API times steps to the second)."""
        job = self.api(f"repos/{{repo}}/actions/jobs/{job_id}") or {}
        failed = [step for step in job.get("steps") or [] if step.get("conclusion") == "failure"]
        if not failed:
            return ""
        raw = self._run(["gh", "api", f"repos/{self.repo}/actions/jobs/{job_id}/logs"]).stdout
        windows = [
            (str(step.get("started_at") or "")[:19], _second_after(str(step.get("completed_at") or "")), str(step.get("name") or ""))
            for step in failed
        ]
        name = str(job.get("name") or "")
        lines: list[str] = []
        for line in raw.lstrip("\ufeff").splitlines():
            stamp = line[:19]
            for start, end, step in windows:
                if start and end and start <= stamp < end:
                    lines.append(f"{name}\t{step}\t{line}")
                    break
        return "\n".join(lines) + "\n" if lines else ""

    def download_test_reports(self, run_id: str, directory: Path) -> None:
        """The run's *-test-report artifacts (JSON test results). A run without them is fine."""
        directory.mkdir(parents=True, exist_ok=True)
        self._run(
            ["gh", "run", "download", run_id, "--repo", self.repo, "--dir", str(directory), "--pattern", "*-test-report"],
            check=False,
        )

    # ── files in another repo ────────────────────────────────────────────────

    def put_file(
        self,
        repo: str,
        path: str,
        content: bytes,
        *,
        message: str,
        branch: str = "",
        sha: str = "",
        committer: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Write a file in `repo` as one commit (default branch unless `branch`); `sha`: the blob it replaces.

        The response names its URL."""
        body: dict[str, Any] = {"message": message, "content": base64.b64encode(content).decode("ascii")}
        if branch:
            body["branch"] = branch
        if sha:
            body["sha"] = sha
        if committer:
            body["committer"] = committer
        return self.api(f"repos/{repo}/contents/{quote(path, safe='/')}", method="PUT", body=body)

    def put_files(
        self,
        repo: str,
        files: dict[str, bytes],
        *,
        message: str,
        branch: str,
        committer: dict[str, str] | None = None,
    ) -> None:
        """Write several files in `repo` as one commit on `branch` (Git Data API)."""
        ref = self.api(f"repos/{repo}/git/ref/heads/{branch}")
        base_sha = ref["object"]["sha"]
        base_commit = self.api(f"repos/{repo}/git/commits/{base_sha}")
        tree = [
            {
                "path": path,
                "mode": "100644",
                "type": "blob",
                "sha": self.api(
                    f"repos/{repo}/git/blobs",
                    method="POST",
                    body={"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"},
                )["sha"],
            }
            for path, content in sorted(files.items())
        ]
        new_tree = self.api(
            f"repos/{repo}/git/trees",
            method="POST",
            body={"base_tree": base_commit["tree"]["sha"], "tree": tree},
        )
        commit_body: dict[str, Any] = {
            "message": message,
            "tree": new_tree["sha"],
            "parents": [base_sha],
        }
        if committer:
            commit_body["committer"] = committer
            commit_body["author"] = committer
        new_commit = self.api(f"repos/{repo}/git/commits", method="POST", body=commit_body)
        self.api(f"repos/{repo}/git/refs/heads/{branch}", method="PATCH", body={"sha": new_commit["sha"], "force": True})

    # ── refs ─────────────────────────────────────────────────────────────────

    def force_branch(self, branch: str, sha: str) -> None:
        """Point `branch` at `sha`, creating it if needed (only for the supervisor's own branches)."""
        try:
            self.api(f"repos/{{repo}}/git/refs/heads/{branch}", method="PATCH", body={"sha": sha, "force": True})
        except CommandError as error:
            if "HTTP 422" not in error.output and "HTTP 404" not in error.output:
                raise
            self.api("repos/{repo}/git/refs", method="POST", body={"ref": f"refs/heads/{branch}", "sha": sha})

    def delete_branch(self, branch: str) -> None:
        try:
            self.api(f"repos/{{repo}}/git/refs/heads/{branch}", method="DELETE")
        except CommandError as error:
            if "HTTP 422" not in error.output and "HTTP 404" not in error.output:
                raise
