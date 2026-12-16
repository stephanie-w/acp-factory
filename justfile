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
    {{ uv_run }} pytest -n auto -v

# Run all tests (including coverage)
test-all: test-cov
    @echo "Full test suite completed! ✅"

# Run tests with coverage report
test-cov:
    {{ uv_run }} pytest -v --cov=src --cov-report=term-missing --cov-report=html

# Run fast tests only (skips slow markers)
test-fast:
    {{ uv_run }} pytest -n auto -v -m "not slow"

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

# Remove acp-factory run history older than `days` (default: 7). Pass dry_run=true to preview.
clean-runs days="7" dry_run="false":
    #!/usr/bin/env bash
    set -euo pipefail
    {{ uv_run }} python - "{{ days }}" "{{ dry_run }}" <<'PY'
    import json, shutil, sys
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from acp_factory.config import resolve_runs_dir
    from acp_factory.history import candidate_runs_dirs

    days = int(sys.argv[1])
    if days < 0:
        raise SystemExit("days must be >= 0")
    dry_run = sys.argv[2].strip().lower() in ("1", "true", "yes", "--dry-run")
    cutoff = datetime.now(UTC) - timedelta(days=days)
    ws = Path(".").resolve()
    primary = resolve_runs_dir(ws).resolve()
    removed = 0
    kept = 0

    for runs_dir in candidate_runs_dirs(ws, primary):
        if not runs_dir.is_dir():
            continue
        latest_link = runs_dir / "latest"
        protected = (
            latest_link.resolve()
            if latest_link.is_symlink() and latest_link.exists()
            else None
        )
        for entry in sorted(runs_dir.iterdir()):
            if entry.is_symlink() or not entry.is_dir() or entry.name == "dry-run":
                continue
            run_json = entry / "run.json"
            if not run_json.is_file():
                continue
            if protected is not None and entry.resolve() == protected:
                kept += 1
                continue
            ts = None
            try:
                raw_ts = json.loads(run_json.read_text(encoding="utf-8")).get("timestamp")
                if isinstance(raw_ts, str):
                    ts = datetime.fromisoformat(raw_ts)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
            except Exception:
                ts = None
            if ts is None:
                ts = datetime.fromtimestamp(entry.stat().st_mtime, tz=UTC)
            if ts < cutoff:
                prefix = "[dry-run] Would remove" if dry_run else "Removing"
                ts_label = ts.strftime("%Y-%m-%d %H:%M UTC")
                print(f"{prefix}: {entry} ({ts_label})")
                if not dry_run:
                    shutil.rmtree(entry)
                removed += 1
            else:
                kept += 1
        # Prune broken latest-*.md symlinks left behind after deletions.
        for link in sorted(runs_dir.glob("latest*")):
            if link.is_symlink() and not link.exists():
                prefix = (
                    "[dry-run] Would prune broken symlink"
                    if dry_run
                    else "Pruning broken symlink"
                )
                print(f"{prefix}: {link}")
                if not dry_run:
                    link.unlink()

    verb = "Would remove" if dry_run else "Removed"
    print(f"{verb} {removed} run(s) older than {days} day(s); kept {kept}.")
    PY

# Preview run history cleanup without deleting anything
clean-runs-dry days="7": (clean-runs days "true")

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
