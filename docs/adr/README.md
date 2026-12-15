# Architecture decision records

Why ticketloop is built the way it is. Format: Status, Context, (Considered options), Decision,
Consequences. A superseded record stays and names its successor.

| ADR                                                                  | Decision                                                                 |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| [0001](0001-github-is-the-only-state.md)                             | GitHub is the only state; the supervisor is a reconciler                 |
| [0002](0002-own-declarative-model-instead-of-an-agent-framework.md)  | Own declarative model for lifecycles and flows, no agent framework       |
| [0003](0003-trusted-host-untrusted-run-containers.md)                | Trusted host, untrusted run containers (Sysbox)                          |
| [0004](0004-one-process-for-all-projects.md)                         | One supervisor process for all projects, registry on the server          |
| [0005](0005-variants-as-core-strategies-one-core-version.md)         | Project variants as core strategies; one core version for all projects   |
| [0006](0006-hard-gate-as-a-fix-loop.md)                              | The hard gate is a fix loop over related tests; CI on the PR is the full check |
| [0007](0007-a-human-merges-into-the-integration-branch.md)           | A human merges into the integration branch                               |
| [0008](0008-live-verification-evidence-in-a-private-repo.md)         | Live verification screenshots inline in the PR, via a private evidence repo |
| [0009](0009-monitoring-as-a-side-channel.md)                         | Monitoring as a side channel: OpenTelemetry into a self-hosted Grafana stack |
| [0010](0010-agent-credentials-withheld-tripwire-and-record.md)       | Agent credentials: withheld where not needed, a tripwire, and a record   |
| [0011](0011-workflows-as-drawings-the-tick-runs.md)                  | Workflows as drawings the tick runs                                      |
| [0012](0012-project-skills-per-task-from-the-integration-branch.md)  | Project skills per agent task, read from the integration branch          |
| [0013](0013-fix-tickets-name-their-evidence.md)                     | Fix tickets name their evidence; an unproven fix waits for a human        |
| [0014](0014-sentry-issues-become-tickets.md)                         | Sentry issues become tickets; their outcome goes back to Sentry           |
| [0015](0015-the-issue-type-says-what-a-ticket-is.md)                | The issue type says what a ticket is; the body holds only data            |
