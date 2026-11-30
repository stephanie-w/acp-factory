# Justfile
# Unified task runner for puzzles-extractor
# Configuration

set shell := ["bash", "-uc"]

uv_run := "uv run --frozen"

# ========== DEFAULT ==========

# Show all available commands (default)
default:
    @just --list

# ========== DEVELOPMENT SET-UP ==========

# Set up development environment (sync deps and install pre-commit)
init: install-dev pre-commit-install
    @echo "Development environment initialized. ✅"

# Install package and dev dependencies using uv
install-dev:
    uv sync --all-groups

# Install package (production only)
install:
    uv sync --no-dev

# Enter development shell
shell:
    uv shell

# ========== CODE QUALITY & LINTING ==========

# [Check] Run all quality checks (formatting, linting, types)
check: format-check lint typecheck
    @echo "All quality checks passed! ✅"

# [Fix] Automatically fix formatting and linting issues
fix:
    {{ uv_run }} ruff format
    {{ uv_run }} ruff check --fix --unsafe-fixes

# Format code with ruff
format:
    {{ uv_run }} ruff format

# Check formatting without making changes
format-check:
    {{ uv_run }} ruff format --check

# Run linting with ruff
lint:
    {{ uv_run }} ruff check

# Run type checking with ty
typecheck:
    {{ uv_run }} ty check

# Run pre-commit on all files
pre-commit:
    {{ uv_run }} pre-commit run --all-files

# Install pre-commit hooks
pre-commit-install:
    {{ uv_run }} pre-commit install --install-hooks

# Update pre-commit hooks to latest versions
pre-commit-update:
    {{ uv_run }} pre-commit autoupdate

# Run pre-commit on all files (including uncommitted)
pre-commit-run-all:
    {{ uv_run }} pre-commit run --all-files --show-diff-on-failure

# ========== TESTING ==========

# [Test] Run tests with pytest
test:
    {{ uv_run }} pytest -v

# Run all tests (including coverage)
test-all: test-cov
    @echo "Full test suite completed! ✅"

# Run tests with coverage report
test-cov:
    {{ uv_run }} pytest -v --cov=src --cov-report=term-missing --cov-report=html

# Run fast tests only (skips slow markers)
test-fast:
    {{ uv_run }} pytest -v -m "not slow"

# ========== SECURITY ==========

# Run security checks with bandit
security-check:
    {{ uv_run }} bandit -r src -x tests

# Audit dependencies for known vulnerabilities
audit:
    uv export --format requirements --no-hashes | uv pip audit -

# ========== DEPENDENCIES ==========

# Update dependencies to latest compatible versions
update:
    uv lock --upgrade

# Update all dependencies to latest versions
update-all:
    uv lock --upgrade-package "*"

# ========== DOCUMENTATION ==========

# Build documentation
docs:
    {{ uv_run }} mkdocs build

# Serve documentation locally
docs-serve:
    {{ uv_run }} mkdocs serve

# Regenerate docs/acp-schema.json from the installed agent-client-protocol SDK
acp-schema:
    {{ uv_run }} python -c 'import importlib.metadata, inspect, json, pathlib, pydantic, acp.schema as s; from pydantic.json_schema import models_json_schema; models = [(o, "validation") for _, o in inspect.getmembers(s, inspect.isclass) if issubclass(o, pydantic.BaseModel) and o.__module__ == "acp.schema"]; _, top = models_json_schema(models, title="Agent Client Protocol (acp.schema)"); top["x-agent-client-protocol-version"] = importlib.metadata.version("agent-client-protocol"); pathlib.Path("docs/acp-schema.json").write_text(json.dumps(top, indent=2) + "\n", encoding="utf-8")'

# Launch up to `limit` admitted factory issues in parallel Herdr tabs (run inside Herdr)
# Respects native `blockedBy` dependencies, oldest-first order, and at most 1 branch-contending (`build`/`review`) tab.
factory-herdr limit="3" stage="" *issues:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "${HERDR_ENV:-}" != "1" ]; then
        echo "Error: run this recipe from inside a Herdr pane (HERDR_ENV=1)." >&2
        exit 1
    fi
    targets=()
    if [ -n "{{ issues }}" ]; then
        read -ra raw_issues <<< "{{ issues }}"
        for issue in "${raw_issues[@]}"; do
            targets+=("${issue} ")
        done
    else
        mapfile -t targets < <({{ uv_run }} python -c '
    import asyncio, sys
    from pathlib import Path
    from acp_factory.config import FactoryConfig
    from acp_factory.github import build_repo_admission, list_actionable_issues
    from acp_factory.task import extract_repo_slug

    limit = int(sys.argv[1])
    stage_filter = sys.argv[2].removeprefix("factory:")

    async def main() -> None:
        cwd = Path(".")
        cfg = FactoryConfig.discover(cwd, None)
        tasks = await list_actionable_issues(cwd, include_branch_contending=True, config=cfg)
        slug = next((s for t in tasks if (s := extract_repo_slug(t.url)) is not None), "")
        adm = build_repo_admission(slug, tasks, config=cfg)
        allowed_branch = set() if adm.has_pr_ready else {t.issue_number for t in adm.build_review_issues}
        selected = []
        for t in adm.actionable_issues:
            st = t.stage_for_config(cfg) or ""
            if cfg.is_branch_contending_stage(st) and t.issue_number not in allowed_branch:
                continue
            if stage_filter and st != stage_filter:
                continue
            selected.append((t.issue_number, st))
        for num, st in selected[:limit]:
            print(f"{num} {st}")

    asyncio.run(main())
    ' "{{ limit }}" "{{ stage }}")
    fi
    if [ "${#targets[@]}" -eq 0 ]; then
        stage_filter="{{ stage }}"
        echo "No admitted actionable issues found${stage_filter:+ for stage '${stage_filter}'}." >&2
        exit 1
    fi
    for entry in "${targets[@]}"; do
        read -r issue issue_stage <<< "$entry"
        tab_label="issue-#${issue}${issue_stage:+-$issue_stage}"
        pane=$(herdr tab create --cwd "$PWD" --label "$tab_label" --no-focus | jq -r '.result.root_pane.pane_id')
        herdr pane run "$pane" "acp-factory issue ${issue}"
        echo "Launched issue #${issue}${issue_stage:+ ($issue_stage)} in Herdr pane ${pane}"
        sleep 2
    done

# ========== BUILD & CLEAN ==========

# Clean all build artifacts, caches, and temporary files
clean:
    rm -rf build/ dist/ .pytest_cache/ .ty_cache/ .ruff_cache/ htmlcov/ .coverage
    find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
    find . -type f -name "*.pyc" -delete

# Build package using hatchling
build: clean
    uv build

# ========== CI & RELEASE ==========

# Run full CI suite (checks + tests)
ci: check test
    @echo "CI suite passed! 🚀"

# Prepare release (dry run)
release-dry: ci build
    @echo "Release ready! Run 'just publish' to publish to PyPI."

# Bump version and tag (patch, minor, or major)
version-bump level="patch":
    {{ uv_run }} bumpver update --{{ level }} --commit --tag

# Publish to the private artifactory
publish:
    uv publish --publish-url https://artifactory.dummy.com/pypi
