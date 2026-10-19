# ADR-0008: Live verification screenshots inline in the PR, via a private evidence repo

## Status

Accepted · 2026-10-19

## Context

The live verification takes screenshots, but a path on the agent server helps nobody who
decides about a merge. GitHub has no API to attach an image to a comment or a PR body. And
screenshots of the verified scenarios alone do not tell whether every changed UI file was seen.

## Considered options

- **Private evidence repo per project, embedded via `blob/…?raw=true`** (chosen): rendered for
  everyone who can read the repo, no expiry, no public URL, the main repo stays free of blobs.
- Orphan branch in the main repo: every clone, including each run container, fetches the blobs.
- Object storage: GitHub's image proxy needs a public URL; presigned URLs expire.
- Actions artifacts or the browser-only upload: no preview, or unstable.

## Decision

- After a live verification, the supervisor uploads its screenshots through the Contents API
  to the project's evidence repo (registry field `evidence_repo`) under
  `pr-<n>/<sha8>-<run>/` and keeps them. Without an evidence repo they stay on the server.
- The live comment links each step's evidence, shows a UI coverage table and a collapsible
  gallery. The PR description gets a "UI screenshots" section, replaced on every new run.
- **UI coverage:** the verifier lists every changed file under the project's UI paths
  (`live.ui_paths`, tests excluded) with a screenshot or a reason. A shared component needs one
  screenshot, a changed page its own. Desktop only, no before/after. A file without screenshot
  and reason caps the verdict at `PASS+NOTES`, never `FAIL`. A file counts as shown only if the
  named screenshot exists.
- A failed upload is logged and noted in the comment; the verdict stands.

## Consequences

- One extra private repo per project; the bot token needs Contents: write there.
- Images do not appear in e-mail notifications.
- A before/after comparison remains open; it would need a second run on the base.
