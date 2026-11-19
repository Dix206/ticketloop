Make the red CI checks of pull request #{pr} of {repo} green: {red}. Fix round {round}, on `{branch}` (checked out here, into `{base}`).
{skill}
## Steps

1. Find the root cause of every finding below and fix it there.
2. {check_rule} A finding the container cannot re-run (a security scan, duplication, a coverage step) is fixed from its log; CI judges it after the push.
3. Commit with `fix(<area>): …`.

Done when every finding below is fixed at its root cause and committed. The runner re-checks locally, and CI judges the rest after the supervisor's push.

## Rules

- Start at the files the findings name: the report is complete. Understand the code around them as a fix needs it, but no unrelated clean-ups and no work the findings do not ask for.
- A test stays as strict as it is; a flaky one gets a robust test or wait strategy, never a retry.
- {workflow_rule}

## Findings

These {count} finding(s) come from the CI run: failing test cases from its test reports, the end of the log for every other failed step.

{summary}

{report}
{previous}