Make the {count} red finding(s) of the hard gate green: fix round {round} of {rounds}.

{context}
{skill}
## Steps

1. Find the root cause of every finding in the report below and fix it there, within what the findings need.
2. {check_rule}

Done when every finding in the report would pass if its check ran again. The gate commits your changes after this round.

## Rules

- Start at the files the findings name: the report is complete. Understand the code around them as a fix needs it, but no unrelated clean-ups and no work the findings do not ask for.
- A **flaky** finding failed in a run and passed when re-run unchanged: the test is fragile under load. Make the test robust (wait for the state it asserts, fewer sequential awaits, no timing assumptions); the product code stays as it is.
- A `diff-coverage` finding names a changed source file whose lines no test runs: add tests that run those lines.
- A finding goes green through the code. Tests, thresholds and lint rules stay as strict as they are: no `eslint-disable`, no `@ts-expect-error`, no weaker or deleted test.
- {workflow_rule}

## Findings

{summary}

{report}
{previous}