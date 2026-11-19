"""Every runner test runs with an active project: the apps and checks the runner was built for."""

from __future__ import annotations

import pytest

from runner import project as P

JEST = P.Tests(
    runner="jest",
    command="node ./node_modules/jest/bin/jest.js",
    env={"NODE_OPTIONS": "--experimental-vm-modules --max-old-space-size=8192"},
    coverage=True,
)
VITEST = P.Tests(runner="vitest", command="./node_modules/.bin/vitest", coverage=True)

TEST_PROJECT = P.Project(
    apps=(
        P.App(
            name="backend",
            dir="apps/backend",
            static=(
                ("eslint", "pnpm exec eslint ."),
                ("typecheck", "pnpm typecheck"),
                ("knip", "pnpm run knip"),
                ("depcruise", "pnpm run depcruise"),
            ),
            format=("src/*.ts", "test/*.ts"),
            lint=("src/*.ts", "apps/*.ts", "libs/*.ts", "test/*.ts"),
            tests=JEST,
            suite_wide_paths=("src/test/", "test/jest.setup.ts", "test/mocks/"),
            suite_wide_names=("package.json", "pnpm-lock.yaml", "jest-e2e.json"),
        ),
        P.App(
            name="web-app",
            dir="apps/web-app",
            static=(
                ("eslint", "pnpm exec eslint ."),
                ("typecheck", "pnpm typecheck"),
                ("knip", "pnpm run knip"),
                ("depcruise", "pnpm run depcruise"),
            ),
            format=("src/*.ts", "src/*.tsx"),
            tests=VITEST,
            suite_wide_paths=("src/test/",),
        ),
        P.App(
            name="payload-cms",
            dir="apps/payload-cms",
            static=(("eslint", "pnpm exec eslint ."), ("typecheck", "pnpm typecheck")),
            tests=P.Tests(runner="vitest", command="./node_modules/.bin/vitest", args=("--config", "./vitest.config.mts")),
        ),
        P.App(
            name="keycloak",
            dir="apps/keycloak/keycloakify",
            static=(("eslint", "pnpm exec eslint ."), ("typecheck", "pnpm typecheck")),
            tests=P.Tests(runner="vitest", command="./node_modules/.bin/vitest"),
        ),
        P.App(
            name="e2e",
            dir="apps/e2e",
            static=(("eslint", "pnpm exec eslint ."),),
            tests=P.Tests(runner="playwright", command="pnpm exec playwright test"),
        ),
    ),
    contract="req-ids",
    ticket_types=("impl", "fix", "journey"),
    gate_checks=("static", "related-tests", "diff-coverage", "specs-coverage", "script-checks"),
    services_compose="apps/backend/docker-compose.test.yml",
    gate_env={"COVERAGE_THRESHOLDS": "off"},
    diff_coverage_script="scripts/quality/diff-coverage-check.sh",
    specs_coverage_script="scripts/quality/specs_coverage_check.sh",
    lint_warnings_fail=True,
    script_checks=(
        ("legal-documents", "scripts/quality/legal-documents-check.sh"),
        ("persisted-cache-fixture", "scripts/quality/persisted-cache-fixture-check.sh"),
    ),
    ci_check_apps=(
        ("backend", "backend"),
        ("web app", "web-app"),
        ("webapp", "web-app"),
        ("cms", "payload-cms"),
        ("e2e quality", "e2e"),
        ("playwright", "e2e"),
        ("keycloak", "keycloak"),
    ),
    ci_check_scripts=(
        ("legal document", "legal-documents"),
        ("persisted cache", "persisted-cache-fixture"),
        ("specs coverage", "specs-coverage"),
    ),
    journeys_app="e2e",
    journeys_glob="apps/e2e/tests/journeys/*.spec.ts",
    skills={"live-verify": ".agents/skills/verify-shop", "implement.journey": ".agents/skills/journey"},
    live_ui_paths=("apps/web-app/src",),
    protected=("develop", "stage", "main"),
)


@pytest.fixture(autouse=True)
def active_project():
    with P.use(TEST_PROJECT) as project:
        yield project


@pytest.fixture(autouse=True)
def no_container_setup(monkeypatch, tmp_path):
    """Tests never write roles into the real home or export into /vol."""
    from runner import work

    monkeypatch.setenv("RUNNER_OPENCODE_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.setenv("RUNNER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(work, "setup", lambda **kwargs: None)
