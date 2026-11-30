# ADR-0009: Monitoring as a side channel: OpenTelemetry into a self-hosted Grafana stack

## Status

Accepted · 2026-10-20

## Context

The operator cannot see across projects what runs right now, how long jobs and their steps take,
how many tokens each agent call uses, or what an agent actually did. Today there are three partial
views: the herdr mirror (the live log of each running job), the timeline comment on GitHub
(durations per job and gate round) and the agents' raw output under the job directory. None of
them records tokens; none of them answers questions across jobs or projects.

The work is meant to stand up to regulated practice (ISO 27001): changes must be traceable to
their origin (A.8.32), security-relevant events logged and watched (A.8.15, A.8.16), and evidence
kept for incidents (A.5.28). The agents run repository code with internet access, so their
transcripts have security value, not only debugging value.

Constraints: GitHub stays the only state (ADR-0001); the run container is untrusted (ADR-0003);
the core names no project or host; no inbound port on the agent server outside the overlay network.

## Considered options

- **Grafana with Prometheus, Loki and Tempo behind an OpenTelemetry Collector** (chosen): one UI
  for the live view, history, transcripts and alerting; OTel-native; the collector can later fan
  out to an LLM-tracing tool without a core change.
- Langfuse plus a small Prometheus/Grafana: the best LLM views, but two UIs and a heavy stack
  (Postgres, ClickHouse, Redis, object storage). Deferred: added as a second collector target only
  if transcripts in Grafana prove too hard to read.
- Arize Phoenix plus Prometheus/Grafana: lighter than Langfuse, weaker cost views, still two UIs.
- A trace backend alone: spans export when they end, so it cannot show what runs now.
- A hosted service: transcripts contain source code; self-hosting is required.

## Decision

- **Side channel.** Monitoring only receives. The loop never reads from it; an unavailable backend
  never stops or fails a job (as every observer, design §4.4). ADR-0001 is unchanged.
- **Live state as text files.** The tick and every job are short-lived processes, so there is no
  endpoint to scrape. Each writes Prometheus text files into `<root>/metrics/` (`ticketloop/metrics.py`):
  a job its own file while it runs (project, kind, target, run, current step, start, run-time
  limit), the tick the slots, model pauses, items in `needs-human`, the projects, the runs
  firewall and its own heartbeat. Alloy's textfile collector reads them. Without the directory
  nothing is written.
- **Traces: core emits, server routes.** An OpenTelemetry observer exports a trace per job
  (session: the GitHub item, `<project>#<number>`), a span per step and per agent call, with
  project, job kind, role, model, head SHA, outcome and token counts as attributes. Where to send
  is server configuration (`OTEL_EXPORTER_OTLP_ENDPOINT` in `config.env`); without it the observer
  does nothing.
- **Tokens and transcripts cross the trust boundary as files.** The runner switches the agent
  CLIs to structured output (Claude Code `--output-format stream-json`, opencode `--format json`)
  and writes it under `/job/steps`. The executor on the host reads it after the step, redacts
  known secret patterns, and exports it. The run container never talks to the monitoring stack.
  Values from the container are marked as reported by the run.
- **Cost** is tokens (input, output, cache read and write), a shadow price at API rates, and
  rate-limit pauses. Subscriptions are what is paid.
- **Denied tool calls** (permission denies, e.g. reading `.env`) are counted as their own metric.
- **A project switch** sends metadata only, without transcripts.
- **The stack** (`server/monitoring/`, Docker Compose): Grafana, Prometheus, Loki, Alloy (host
  metrics, the text files, the job logs, the loop's journal), later Tempo and the OTel Collector,
  with memory limits so it does not crowd out runs. It runs on the agent server; only Grafana
  listens, on the overlay network address, with personal accounts and no anonymous access.
  Dashboards and alert rules are files in the repo, provisioned on start.
- **Dashboards:** "Now" (running jobs, slot timeline, items waiting for a human, live log),
  "History & usage" (jobs by outcome, duration per job kind split into agent, gate and container,
  gate rounds, tokens per project and role, denied tool calls, most expensive jobs), "Job detail"
  (trace waterfall, span attributes, transcript).
- **Alerts by e-mail:** no tick for 15 minutes, a job near its run-time limit, a model paused for
  its quota, the runs firewall inactive or the daily isolation check failing, disk above 95 %.
- **Retention:** traces and transcripts 90 days, metrics 13 months, raw run data on the server
  (`runs/`, `logs/`, agent output) 14 days. Screenshots stay in the evidence repo (ADR-0008).
- **Provenance stays in GitHub.** Every commit a run brings back carries trailers, written by the
  host on import so no agent can leave them out: `Ticketloop-Run`, `Ticketloop-Job`, one
  `Ticketloop-Agent: <role> <model>` per agent of the run, `Ticketloop-Core`. The PR description
  gets a provenance block (per job: run, agents and models, tokens, duration, result, trace link).
  This outlives the 90 days.
- **What it replaces.** The herdr job mirror (`mirror.py`, `TICKETLOOP_HERDR_MIRROR`) goes once
  the "Now" dashboard runs; the timeline comment and the `timeline` marker entries go once
  "Job detail" and the provenance block run.
- **Built in four steps:** live view and alerts; traces and history; transcripts, tokens, job
  detail and provenance; usage and the clean-up of raw run data.

## Consequences

- One more stack to operate on the agent server, versioned in this repo and free of project values.
- Spans of an agent call appear only after its step ends; the live log covers the time before.
- The design's non-goal "a web UI" still holds for the core: Grafana is an operator tool beside it.
- Traceability for an audit rests on GitHub (trailers, PR block, reviews, human merge); the
  monitoring stack adds the detail for 90 days.
- Raw run data is deleted for the first time; until now `runs/` and `logs/` grew without bound.

## Amendment · 2026-11-02: the prompt is part of the transcript

The transcripts showed what an agent did, not what it was asked to do: neither CLI repeats its
prompt in its stream, and the prompt never left the run container.

- **The runner records it.** Each agent call's transcript starts with a `prompt` entry: the full
  rendered prompt (not the "read this file" instruction an oversized one is passed as), cut after
  100 KB so one Loki line stays below Loki's 256 KB.
- **Same path as the transcript.** Redacted on the host, written to the transcript file, sent to
  Loki, kept 90 days; a project with `monitoring.transcripts: false` sends no prompts either.
- **Job detail** shows the prompts in their own panel, below the transcript, which leaves them out.
- The role instructions (`runner/roles/`) and the CLIs' own system prompts are not recorded: the
  former are versioned with the core, the latter are the CLI's.
