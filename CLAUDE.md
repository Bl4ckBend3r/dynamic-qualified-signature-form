## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- When graphify-out/graph.json exists, use the graph before your first grep, search or source-file read for a codebase question, and put this rule in every subagent prompt that explores code. For a precise structural lookup, run a terse `file:line` command — `graphify def NAME`, `graphify callers NAME` / `graphify callees NAME` (add `--depth 3` for callers of callers), `graphify chain FROM TO`, `graphify importers FILE`, `graphify tests NAME`, or `graphify outline FILE`; `callers` already cross-checks with rg, so do not grep again to confirm. Use `graphify query "<question>"` for a broad question about how a feature spans files. Read raw files only for the lines these commands point to. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. When the answer is under a Markdown heading, `graphify section "<heading>"` prints that section's text, so the .md need not be opened. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).

## Graphify local policy

This section takes precedence over the graphify section above and over the installed graphify skill.

- Local and code-only: build with `graphify extract . --code-only`, refresh with `graphify update .`. After adding files or large changes use `graphify update . --force`: 0.9.130 incremental updates can miss new uncommitted files and drop some INFERRED edges. The post-commit hook always runs a full pass. `.claude/settings.json` sets `GRAPHIFY_BACKEND=none` and denies LLM and network commands; do not work around it.
- When the user types `/graphify` without naming a mode, use those two commands. Do not run semantic extraction of documents, do not ask for or use LLM API keys, and do not use or suggest Graphify Cloud.
- graphify-out/ is a local, ignored artifact. Do not commit it and do not register the graph.json merge driver.
- Install git hooks only with `python scripts/maintenance/install_graphify_hooks.py`, not with a bare `graphify hook install`.
- Claude Code hook hints do not cover the PowerShell tool. Query the graph first there too; the `graphify` commands work in PowerShell.
- Never remove rules from .graphifyignore or use `--no-gitignore`. Details: docs/GRAPHIFY_INTEGRATION.md.

## Testing

- Use the project interpreter `.venv\Scripts\python.exe` (system Python lacks dependencies).
- Run only targeted tests for the modified functions and modules (find them with `graphify tests NAME`), plus the security regressions that the change needs (`tests/test_security_audit_regressions.py`). Prefer specific test functions and `-k` filters.
- Before every pytest command, check that it names explicit test files or test ids. Never run pytest without a scope: an empty list or variable makes it run everything.
- Check the arguments of helper functions and scripts that start tests; they must refuse an empty scope.
- Run at most 1–3 test files at a time; prefer single test functions. A dozen or more files is not a targeted run.
- Never run parallel copies of pytest. Do not run tests in the background, and do not wait idly for large suites to finish. Do not rerun the same tests when the code has not changed.
- Only the user runs broader integration tests, the full pytest suite, `tests/e2e` and the baseline reproduction, and shares the results for analysis. After implementing, give ready-to-run PowerShell or Git Bash commands that write the results to a file.
- Report missing full results as pending verification, never as passed tests.
- If a full test run you started is still running, stop only that process.
