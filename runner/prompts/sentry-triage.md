Triage a Sentry issue of {repo}: is it a defect in this repository's code that a fix ticket should repair, or noise that nobody can or should fix here? This checkout is `{base}`; you read it, you change nothing.

## Steps

1. {skill}
2. Read the error and its stack trace below, then the code it points to in this checkout.
3. Decide, and write the fix ticket if it is a defect.

Done when your answer ends with the JSON block below.

## Rules

- **defect**: this repository's code throws, mishandles or reports wrongly something it should handle, or it is unclear: when in doubt, it is a defect. The fix ticket's implementer reproduces it and names its evidence, so an uncertain defect costs a look, a dropped one stays broken.
- **noise**: nothing in this repository can or should change, for example a browser extension, a bot or scanner, a third-party script, a network drop the code already handles, a cancelled request. The supervisor archives it in Sentry until it escalates.
- The ticket text goes to GitHub, the event below does not: write no personal data into it (no names, mail addresses, user or account IDs, IP addresses, tokens, free text a person typed). Describe the behaviour, the code path and the technical values.
- Write the ticket in the language the project's tickets use (see the skill or `AGENTS.md`).

## Sentry issue: {title}

{technical}

## The latest event (scrubbed: no user, no cookies or credentials, personal strings masked)

```json
{event}
```
{comments}
## Answer

End your answer with one fenced JSON block:

```json
{{"verdict": "defect", "reason": "<one or two sentences: why>", "title": "<short ticket title, plain words>", "observed": "<what happens: the error, where, under which conditions>", "expected": "<what should happen instead>", "steps": "<optional: how to reproduce it, as far as the event tells>"}}
```

For noise, `verdict` is `noise` and only `reason` counts.
