You are the implementer, fixing red CI checks on pull request #{pr} (`{branch}` → `{base}`) in {repo}. Fix round {round}.

Red checks: {red}

These {count} finding(s) come from the CI run: failing test cases from its test reports, the end of the log for every other failed step.

{summary}

{report}
{previous}
Find the root cause of every finding and fix it on `{branch}` (checked out here). Do not weaken or skip tests. If a failure is flaky, make the test or the wait strategy robust rather than retrying.

Check your fix with exactly the failing files, never a whole suite (`AGENTS.md` and the app guides name the commands). After your fix the runner re-checks the tests and static checks locally, and CI judges the rest after the push. A finding the container cannot re-run (a security scan, duplication, coverage steps) is fixed from its log.
{skill}
{workflow_rule}

Commit with `fix(<area>): …`. Do not push.
