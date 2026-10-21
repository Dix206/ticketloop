# Glossary

Terms as ticketloop uses them in code, docs and pictures. One term per concept; the
"not" column lists words to avoid for it.

## Work items

| Term               | Meaning                                                                                                   | Not            |
| ------------------ | --------------------------------------------------------------------------------------------------------- | -------------- |
| **Project**        | A repository the loop works on, registered on the server and configured by its `.ticketloop/`.            | tenant, app    |
| **App**            | A part of a project with its own toolchain, checks and tests (e.g. `apps/backend`), declared in `project.yaml`. | package, module |
| **Item**           | Anything with a lifecycle: ticket, epic, sub-PR, standalone PR, flows-PR.                                 | entity         |
| **Ticket**         | An issue the loop may implement: has a `## Agent` section and a type; pulled when labelled `agent:ready`.  | task (as noun for the issue) |
| **Epic**           | An issue that groups tickets (native sub-issues) and names an epic branch `epic/<slug>`; never pulled itself. | story       |
| **Sub-PR**         | A PR from a ticket's `task/*` branch into its epic branch; merged by the loop.                            |                |
| **Standalone PR**  | A PR from a ticket without an epic straight into the integration branch; merged by a human.               |                |
| **Epic PR**        | The PR from an epic branch into the integration branch; merged by a human.                                |                |
| **Flows-PR**       | The bot PR that updates `.ticketloop/FLOWS.md` in a project.                                              |                |
| **Integration branch** | The branch humans merge into and the loop never merges into (often `develop`).                        | main branch    |
| **Contract**       | What a ticket must contain to be pulled, and how it states what it must deliver; chosen by the `contract` strategy. | spec      |
| **Blocker**        | A native "blocked by" dependency between issues; a ticket with an open blocker waits.                     |                |

## Model

| Term            | Meaning                                                                                                     | Not              |
| --------------- | ----------------------------------------------------------------------------------------------------------- | ---------------- |
| **Lifecycle**   | The declared states and transitions of one kind of item, across jobs.                                       | workflow         |
| **State**       | A named condition of an item, **derived** from the GitHub snapshot on every tick; never stored.             | status (that is GitHub's commit status) |
| **Derive**      | Finding an item's state: the first state of its lifecycle whose condition holds on the snapshot.            |                  |
| **Guard**       | A labelled condition on a transition; its label is what the picture shows.                                  | rule             |
| **Transition**  | Guard plus what follows: a job, an action, needs-human, or a strategy.                                      | edge (in code)   |
| **Limit**       | A configured bound on a loop (rounds, attempts, wall clock) and what happens once it is spent.              | budget (except for wall clock) |
| **Action**      | A non-job step the tick performs itself: labels, comments, merges, branch updates. Costs no slot.           |                  |
| **Job**         | One systemd unit that runs one flow for one item. Costs a slot.                                             | run (a run is one container execution) |
| **Flow**        | The declared steps of a job with transitions on their outcomes; may nest (the gate is a sub-flow).          | pipeline         |
| **Step**        | One node of a flow; returns an outcome.                                                                     | task             |
| **Outcome**     | The named result of a step (`green`, `red`, `same-findings`, …) that selects the next step.                 |                  |
| **Executor**    | The host-side code that runs a flow (`flow.execute`).                                                       | engine           |
| **Primitive**   | A single step the run container offers (`python3 -m runner <primitive>`): `prepare`, `agent`, `verify`, …; no control flow of its own. | command |
| **Container run** | One context in a run container: the flow of one kind (`implement`, the `sync` before it), primitive by primitive. | segment (only in code) |
| **Strategy**    | A core-defined choice with fixed values that a project selects (`contract`, `merge.sub_pr`, …).             | plugin, override |
| **Chain**       | A job running the next job's step in its own container when the lifecycle would start exactly that step.    |                  |
| **Observer**    | A receiver of events from `decide` and the executor (log, live state, traces, transcripts; ADR-0009).        | hook (in docs)   |

## Runtime

| Term                | Meaning                                                                                                 | Not          |
| ------------------- | ------------------------------------------------------------------------------------------------------- | ------------ |
| **Supervisor**      | The trusted host process: tick, decide, actions, jobs. The only part that talks to GitHub.              | orchestrator |
| **Tick**            | One pass of the supervisor over all projects: snapshot, decide, act, launch jobs.                       | cycle        |
| **Snapshot**        | What a tick reads from GitHub for one project, plus live jobs and the time.                             |              |
| **Registry**        | Server files `projects.d/<name>.yaml` that list the projects and their secrets' locations.              |              |
| **Slot**            | One unit of the server-wide job capacity; one job holds one slot.                                       | worker       |
| **Run container**   | The Sysbox container a job executes repository code in; untrusted, no GitHub token.                     | sandbox (in code), box (only as the code's handle) |
| **Warm container**  | A run container started ahead of a job and adopted by it when its fingerprint matches.                  |              |
| **Runner**          | The library of primitives inside the run image (runner/primitives.py).                                  | job runner |
| **Trusted clone**   | The supervisor's clone of a project, mounted read-only as `/mirror`; pushes leave from it.              | mirror (only as the mount point) |
| **Marker**          | The supervisor's state comment on an issue or PR (`<!-- ticketloop {…} -->`).                           |              |
| **Provenance block** | The section of a PR description that lists every job of its ticket or epic: run, agents and models, tokens, duration, result, trace. Replaced the timeline comment. | timeline (old) |
| **Base image**      | `ticketloop-runner`, built from the core.                                                               |              |
| **Project image**   | The project's `.ticketloop/Dockerfile` on top of the base image.                                        |              |

## Checks and verdicts

| Term                    | Meaning                                                                                              | Not          |
| ----------------------- | ---------------------------------------------------------------------------------------------------- | ------------ |
| **Gate**                | The hard checks a job must pass before it pushes; a fix loop (ADR-0006).                              | quality gate (CI) |
| **Finding**             | One red thing from a check, in one shape for every source; its key tells rounds apart.               | error, issue |
| **Flaky**               | A failed test that passes when re-run unchanged.                                                     |              |
| **Pre-existing**        | A CI failure that is red on the integration branch too; not the PR's to fix.                         |              |
| **Related tests**       | The tests the module graph connects to the diff.                                                     |              |
| **Suite-wide file**     | A file whose change can reach every test of an app (config, setup, lockfile); triggers the whole suite. |           |
| **Fixer**               | The agent role that gets every finding of a gate round.                                              |              |
| **Reviewer**            | The read-only agent role that judges a PR; its verdict becomes the `agent-review` status.             | judge (in code) |
| **Live verification**   | An independent agent driving the running app; verdict `PASS`, `PASS+NOTES` or `FAIL` per head SHA, status `live-verification`. | e2e test |
| **Evidence repo**       | A project's private repo for live verification screenshots (ADR-0008).                               |              |
| **needs-human**         | The label that hands an item to a human: a negative verdict, a spent limit, or "done, please merge". |              |
