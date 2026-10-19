You are the implementer, fixing red CI checks on pull request #{pr} (`{branch}` → `{base}`) in {repo}. Fix round {round}.

Red checks: {red}

These {count} finding(s) come from the CI run: failing test cases from its test reports, the end of the log for every other failed step.

{summary}

{report}
{previous}
Find the root cause of every finding and fix it on `{branch}` (checked out here). Do not weaken tests, do not delete `// Covers:` annotations, do not skip journeys. If a failure is flaky, make the test or the wait strategy robust rather than retrying.

Check your fix with exactly the failing files, never a whole suite (`apps/web-app`, `apps/payload-cms`: `./node_modules/.bin/vitest run <file> --coverage.enabled=false`; `apps/backend`: `node --experimental-vm-modules ./node_modules/jest/bin/jest.js --runInBand <file>`). A failing journey you may reproduce on its own (`apps/e2e`: `pnpm exec playwright test <file>`); after your fix the runner re-checks the unit tests and static checks locally, and CI judges the rest after the push.

Commit with `fix(<area>): …`. Do not push.
