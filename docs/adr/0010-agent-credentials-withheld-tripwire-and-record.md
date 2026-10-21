# ADR-0010: Agent credentials: withheld where not needed, a tripwire, and a record

## Status

Accepted · 2026-10-21

## Context

A run container is untrusted (ADR-0003): agents run repository code with internet access. Two
kinds of secrets reach it:

- the model credentials from `run.env` (e.g. `CLAUDE_CODE_OAUTH_TOKEN`), passed with
  `--env-file` and so in the environment of every process in the container, and opencode's login
  file;
- the trusted clone's untracked env files, copied into the workspace so tests run as on a
  developer machine (`runner/work.copy_env_files`). By the operations rule they hold test values
  only.

`runner/opencode.json` refused a few bash commands on env files (`cat .env*`, `grep .env*`, …).
`head .env` passed, and so did reading the process environment. A command deny list is never a
boundary: `cat .e''nv` passes any list (checked against opencode 1.18).

## Decision

- **Withhold what an agent does not need.** opencode agents (implementer, reviewer, resolver,
  fixer) start without `CLAUDE_CODE_*` and `ANTHROPIC_*` in their environment; opencode logs in
  with its own file (`runner/agents.FOREIGN_CREDENTIALS`). Claude Code keeps its token: it needs it.
- **A tripwire, said to be one.** The bash rules refuse every command that names an env file
  (examples included; the read tool still reads examples), `printenv`, a bare `env`,
  `/proc/*/environ`, `os.environ`, the model credential names and `auth.json`; the read, grep,
  glob and edit rules also refuse opencode's login file. This stops an agent that reads a secret
  by accident or on instruction; it does not stop one that sets out to get around it.
- **Enforce the rule on env files.** `bootstrap` fails when an env file the runs copy holds a
  value shaped like a real credential (a provider key, a GitHub token, an AWS key, a JWT, a
  private key; `ticketloop/transcripts.PATTERNS`).
- **Record and alert.** Every tool call whose input goes for an env file, the process
  environment or a credential is flagged, refused or not, after quotes and backslashes are taken
  out (`runner/telemetry.CREDENTIAL_HINT`). Each becomes a `flagged` span (ADR-0009), shows in
  History and the job's transcript, and fires the e-mail alert "Agent went for credentials".

## Consequences

- An agent that needs a value from an env file must get it through the code under test (tests
  load env files as before), not by printing it; a command that names `.env` is refused even when
  harmless (`cp .env.example .env`: use the read and write tools).
- The model credential of the CLI that runs stays readable to the commands that CLI runs; a
  determined agent can still read the Claude token inside a Claude Code run. The boundary remains
  the container, its egress rules and the absence of any GitHub token (ADR-0003); what is left
  is detected, not prevented.
- A flagged call is not proof of intent: an agent that tries to understand a failing test may
  look at an env file. The alert asks a human to read the transcript.
