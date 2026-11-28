# test-runners

Recipes for `delivery.tests.<repo>` in a project's config (`core/delivery-workflow/docs/tests.md`): how each common runner names a work item in a test, selects files, runs the full suite and reports a count. It's config and naming only, no code. The core stays free of runner names. This package groups several tools on purpose, because each recipe is a few lines and none has code of its own (decisions.md, "tests as the definition of done: decided by the agent").

Marks: *verified* means checked against the runner's docs or run here on 2026-11-28; *inferred* means try it once in the repo before relying on it. `test select` prints the command without running it, which is the cheap check.

## Naming a test after an item

| Runner | How a test names `T-1a2b3c4d` (criterion AC2) | Mark |
| --- | --- | --- |
| JUnit 5 | `@Tag("T-1a2b3c4d")` on the class or method, or `@DisplayName("[T-1a2b3c4d.AC2] …")`. A tag may hold `-` and `.`, but no spaces or `, ( ) & \| !` | inferred |
| Vitest, Jest (Vue, React, React Native, Taro) | `describe('[T-1a2b3c4d] cart', …)` and `it('[T-1a2b3c4d.AC2] adds one', …)`; `-t "\[T-1a2b3c4d"` also filters inside a file | verified (Jest `-t` matches the full describe-and-test name) |
| Playwright | `test('adds one @T-1a2b3c4d', …)` or `{ tag: '@T-1a2b3c4d' }` | verified |
| pytest | `@pytest.mark.item("T-1a2b3c4d.AC2")`, with `item` registered under `markers` and `--strict-markers` on | verified (markers), inferred (the `item` name is a loome convention) |
| unittest, `node --test` | the alias in the test's docstring, name or a comment: `# loome: T-1a2b3c4d.AC2` | inferred |

loome only scans the file text for the alias, so any of these forms works with any runner.

## Config by runner

### Maven, JUnit 5 (multi-module)

```json
{
  "files": ["**/src/test/java/**/*Test.java", "**/src/test/java/**/*Tests.java", "**/src/test/java/**/*IT.java"],
  "map": [{"from": "(.*)src/main/java/(.*)\\.java", "to": "\\1src/test/java/\\2Test.java"}],
  "full_triggers": ["**/pom.xml"],
  "ignore": ["**/*.md"],
  "commands": {
    "files": "mvn -q -Dtest={names} -Dsurefire.failIfNoSpecifiedTests=false test",
    "full": "mvn test"
  },
  "count": "^\\[\\w+\\] Tests run: (?P<total>\\d+), Failures: (?P<failed>\\d+), Errors: (?P<errors>\\d+), Skipped: (?P<skipped>\\d+)$"
}
```

- `-Dtest=A,B` selects classes. verified: https://maven.apache.org/surefire/maven-surefire-plugin/examples/single-test.html
- `-Dsurefire.failIfNoSpecifiedTests=false` keeps modules without a matching class from failing. inferred.
- The `count` pattern matches each module's summary line, which has no "Time elapsed", and the last match counts. In a multi-module build that is the last module only, so the count is a lower bound; check the per-module summaries in the log. inferred.
- With no surefire or failsafe configuration, `*IT` classes run in `test` like any other. A repo that wants to split them configures failsafe itself; that's the repo's change, not loome's.

### Vitest (Vue 3, React, Taro)

```json
{
  "files": ["src/**/*.test.ts", "src/**/*.test.tsx", "src/**/__test__/**/*.ts", "tests/**/*.test.ts"],
  "map": [{"from": "src/(.*)\\.(tsx?)", "to": "src/\\1.test.\\2"}],
  "full_triggers": ["package.json", "pnpm-lock.yaml", "yarn.lock", "vitest.config.*", "vite.config.*"],
  "commands": {"files": "npx vitest run {files}", "full": "npx vitest run"},
  "count": "^\\s*Tests\\s+.*\\((?P<total>\\d+)\\)"
}
```

- `vitest run <files>` runs those files. Changed files can also be traced through imports with `vitest related --run <changed files>`. verified: https://vitest.dev/guide/cli.html
- Use the repo's own package manager (`pnpm`, `yarn`) instead of `npx` when it has a `test` script.

### Jest (React Native)

```json
{
  "files": ["**/__tests__/**/*.js", "**/*.test.js", "**/*.test.jsx", "**/*.test.ts", "**/*.test.tsx"],
  "full_triggers": ["package.json", "yarn.lock", "jest.config.*", "babel.config.*"],
  "commands": {"files": "npx jest {files}", "full": "npx jest"},
  "count": "^Tests:\\s+.*?(?P<total>\\d+) total"
}
```

- Jest also selects by import graph (`--findRelatedTests <files>`, `--changedSince=<ref>`). verified: https://jestjs.io/docs/cli
- loome's own `--diff` selection is the same across stacks, so prefer it unless the repo's map rules miss too much.

### Playwright (E2E)

```json
{
  "files": ["e2e/**/*.spec.ts"],
  "commands": {"files": "npx playwright test {files}", "full": "npx playwright test"},
  "count": "^\\s+(?P<passed>\\d+) passed"
}
```

For a run against the test environment, set the base URL the repo uses. Then `test record --env "<env> <version>" --trigger release`, or `test run … --trigger release`.

### `node --test` (plain Node scripts)

```json
{
  "files": ["tests/**/*.test.js", "tests/**/*.test.mjs", "tests/**/*.test.ts"],
  "commands": {"files": "node --test {files}", "full": "node --test"},
  "count": "^ℹ tests (?P<total>\\d+)"
}
```

A script that only uses `assert` counts as one test per file under `node --test` (inferred). This is how a repo with hand-rolled scripts, such as a Vue 2 app with `tests/*.test.js`, gets counted runs without adding a framework.

### pytest

```json
{
  "files": ["tests/**/test_*.py", "tests/**/*_test.py"],
  "map": [{"from": "src/(?:.*/)?([^/]+)\\.py", "to": "tests/test_\\1.py"}],
  "full_triggers": ["pyproject.toml", "requirements*.txt", "conftest.py"],
  "commands": {"files": "python -m pytest -q {files}", "full": "python -m pytest -q"},
  "count": "(?P<passed>\\d+) passed"
}
```

verified: https://docs.pytest.org/en/stable/how-to/usage.html

### unittest (loome itself)

```json
{
  "files": ["dev/tests/test_*.py"],
  "map": [{"from": "core/delivery-workflow/testing\\.py", "to": "dev/tests/test_testing.py"}],
  "commands": {"files": "PYTHONPATH=dev/tests python3 -m unittest {files}", "full": "sh dev/check.sh"},
  "count": "^Ran (?P<total>\\d+) tests?"
}
```

`python -m unittest` takes file paths (verified: https://docs.python.org/3/library/unittest.html). loome's test modules import each other, so `PYTHONPATH=dev/tests` is needed (verified: run here on 2026-11-28). loome's own full suite is `dev/check.sh`, required before every merge into `main` (AGENTS.md).
