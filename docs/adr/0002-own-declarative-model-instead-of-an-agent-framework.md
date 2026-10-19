# ADR-0002: Own declarative model for lifecycles and flows, no agent framework

## Status

Accepted · 2026-10-19

## Context

The loop's rules lived as code in one large decision function and one large module of job
functions. Two goals pushed for a change: the flows must be easy to extend, and they must be
visible as a picture that shows where decisions are made and where to change what.

LangGraph was the obvious candidate: graphs with conditional edges, Mermaid rendering, a
studio, a Langfuse callback handler. But the loop has two levels:

- the **lifecycle** of an item across jobs, whose state is derived from GitHub every tick
  (ADR-0001), and
- the **flow** inside one job (gate fix loop, CI fix rounds), which is a real graph with loops
  and limits.

LangGraph fits only the second level. Its strengths (checkpointing, interrupts, token streaming,
tool-calling agent loops in Python) are either excluded by ADR-0001 or unused: the agents are
CLI processes (opencode, Claude Code), black boxes to any framework. Its rendering shows
conditional edges without their conditions and cannot show limits or strategies.

## Considered options

- **LangGraph** for job flows: covers half the picture in a different style, heavy dependency.
- **`transitions`** (Python state machine library with hierarchical states and Mermaid output):
  event-driven with machine-held state; fighting it to evaluate derived state.
- **Workflow engines** (Temporal, Prefect): their own server and their own state, a second
  source of truth.
- **Own small declarative model** (chosen).

## Decision

Lifecycles (`Lifecycle`, `State`, `Guard`, transitions, `Limit`, `Job`/`Action`/`NeedsHuman`,
`Strategy`) and flows (`Flow`, `Step`, outcomes, `Limit`, sub-flows) are declared as plain
Python data in the core. From one declaration come: `decide` (generic evaluation), the job
execution (a small executor), the pictures (Mermaid, with guard labels, limits, strategy
points and source links, drill-down from lifecycle to flow) and structural tests (every state
reachable, every cycle limited, every edge labelled).

An observer hook in `decide` and the executor reports events; tracing (OpenTelemetry,
Langfuse) attaches there later.

## Consequences

- One notation and one picture across both levels, exactly as needed.
- A few hundred lines of model, executor and renderer to own.
- No external standard to point to; the glossary and the structural tests carry the meaning.
- Should agents ever run as Python API agents with tool loops, a flow can be compiled to an
  agent framework for those steps.
