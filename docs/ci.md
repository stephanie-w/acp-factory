# Running `acp-factory` in CI/CD

`acp-factory` can run inside CI/CD pipelines (such as GitHub Actions) as a one-shot step per issue or pull request. Because orchestration state lives in GitHub labels and the issue body, stateless stages (`triage`, `spec`, `refactor-plan`, and standalone `review`) fit ephemeral CI runners cleanly, while worktree-backed stages (`build`, `review`, `refactor-apply`, `refactor-review`) require either a persistent runner or a single-job handoff.

See [`docs/scheduling.md`](scheduling.md) for local `cron`/`systemd` polling and [`docs/workflow.md`](workflow.md) for the full stage state machine.

## Choosing a CI Topology

| Topology | Stages in CI | `build` + `review` | Best for |
| :--- | :--- | :--- | :--- |
| **Hybrid (recommended)** | `triage`, `spec`, `refactor-plan` (event-driven on label) | Local (`acp-factory next`) or self-hosted runner | Ephemeral cloud runners (`ubuntu-latest`) with zero worktree persistence headaches |
| **Chained single job** | `triage` / `spec`, plus `build` → `review` in one job | Same CI job shares `.worktrees/issue-<id>` until PR publish | Fully cloud-hosted pipelines without self-hosted runners |
| **Self-hosted persistent runner** | All stages (`acp-factory next` or label-triggered) | Persistent checkout + `.worktrees/` on disk | Teams already running a dedicated runner or homelab host |
| **PR audit only** | `acp-factory review` on pull requests | Human / external coding workflow | Adding automated review reports to existing PRs |

### Why `build` → `review` Needs Care on Ephemeral Runners

`build` (and `refactor-apply`) commits locally to `.worktrees/issue-<id>` on branch `factory/issue-<id>` and intentionally does **not** push until `review` accepts and publishes the PR. On an ephemeral CI container, `.worktrees/issue-<id>` is discarded when the job finishes — so a separate `review` job would not see the commits from `build`.

Keeping `build` + `review` local (Hybrid), running both stages inside the same job, or using a persistent self-hosted runner avoids that gap.

> **Note on config filtering:** Omitting `[stages.build]` or `[stages.review]` from `.factory/config.toml` does **not** prevent `acp-factory next` from picking up `factory:build` / `factory:review` issues — actionable labels are derived from the active flows (`pr`, `refactor`). To restrict CI to stateless stages, trigger `acp-factory issue <n>` from label-filtered CI events (Recipe 1 below) rather than polling with `acp-factory next`.

## Runner Requirements

1. **Binaries on `PATH`**:
   - Python 3.14+, `uv`, `git`, and the GitHub CLI (`gh`).
   - Optional tools referenced by your repo's `pre` hooks or skills (for example `rg`, `just`, or `apm`).
   - Your configured ACP agent binary (for example `opencode`, `agy`, `kiro-cli`). Set explicit `command = [...]` in `.factory/config.toml` if the runner does not provision `~/.acpterm/config.json`.
2. **Full git history (`fetch-depth: 0`)**:
   - Shallow checkouts break `git merge-base`, `git diff main...HEAD`, and worktree checks.
3. **External resource catalogs (optional)**:
   - Bundled personas, prompts, and skills ship inside the `acp-factory` package. If your `.factory/config.toml` references an external catalog (such as `coding-ai-resources`), check it out in the job and point `FACTORY_RESOURCES_DIRS` (or `FACTORY_RESOURCES_DIR`) at it.

## Authentication & Secrets

| Secret / Variable | Purpose | Notes |
| :--- | :--- | :--- |
| `FACTORY_GH_TOKEN` | GitHub API / `gh` mutations (labels, issue body, PR creation) | Automatically exported as `GH_TOKEN` for internal `gh` calls while agents stay on the read-only `gh` shim (see [`docs/guardrails.md`](guardrails.md)). Needs `issues: write`, `contents: write`, `pull-requests: write`. |
| LLM / Agent API keys | Model provider auth for the ACP agent (e.g. `DEEPSEEK_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) | Consumed by the ACP agent process; sensitive env vars are stripped from workspace shell subprocesses by default. |
| `FACTORY_RUNS_DIR` | Directory where `run.json`, transcripts, and `report.md` are written | Point at a workspace-local path (e.g. `./factory-runs`) so CI can upload run artifacts. |

### `FACTORY_GH_TOKEN` vs. GitHub Actions `GITHUB_TOKEN`

GitHub Actions intentionally suppresses cascading workflow triggers when an event (such as adding a label or opening a PR) is performed with the default `GITHUB_TOKEN`:

- With **`GITHUB_TOKEN`**: `triage` adding `factory:spec` will **not** automatically trigger the `factory:spec` workflow, and PRs opened by `review` will not trigger downstream CI checks.
- With a **GitHub App installation token** (preferred) or a dedicated bot **PAT** stored in `secrets.FACTORY_GH_TOKEN`: `factory:triage` → `factory:spec` chains automatically and stops at Human Gate 1 (`factory:spec-ready`), and factory-opened PRs trigger your normal CI checks.

## Concurrency & Safety Caps

- **Prevent concurrent runs on the same issue**: use a per-issue concurrency group (`concurrency: group: acp-factory-issue-${{ github.event.issue.number }}`, `cancel-in-progress: false`).
- **Bound runtime and spend**: set both a CI `timeout-minutes` and `[budget]` caps (`max_cost_usd`, `max_tokens_per_run`, `max_turns` in `.factory/config.toml` or via `--max-cost` / `--max-tokens` / `--max-turns`).
- **Test safely with `--dry-run`**: pass `--dry-run` when validating a new workflow to inspect proposed GitHub edits in `$FACTORY_RUNS_DIR/dry-run/` without mutating issues.

## Recipe 1 — Hybrid GitHub Actions (Stateless Stages in CI, `build` + `review` Local)

Runs `triage`, `spec`, and `refactor-plan` automatically when their labels are applied, stops at Human Gate 1 (`factory:spec-ready` / `factory:plan-ready`), and leaves `factory:build` / `factory:review` for your local `acp-factory next`:

```yaml
name: acp-factory (stateless stages)

on:
  issues:
    types: [labeled]

concurrency:
  group: acp-factory-issue-${{ github.event.issue.number }}
  cancel-in-progress: false

jobs:
  run-stage:
    if: >-
      github.event.label.name == 'factory:triage' ||
      github.event.label.name == 'factory:spec' ||
      github.event.label.name == 'factory:refactor-plan'
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Install uv
        uses: astral-sh/setup-uv@v5

      - name: Install acp-factory and agent CLI
        run: |
          uv tool install git+https://github.com/stephanie-w/acp-factory.git
          # Install your configured ACP agent binary (e.g. opencode / agy) here

      - name: Run factory stage for issue #${{ github.event.issue.number }}
        env:
          FACTORY_GH_TOKEN: ${{ secrets.FACTORY_GH_TOKEN }}
          FACTORY_RUNS_DIR: ${{ github.workspace }}/factory-runs
          DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
        run: |
          acp-factory issue ${{ github.event.issue.number }} \
            --max-cost 1.50 \
            --max-turns 10

      - name: Upload run artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: factory-run-issue-${{ github.event.issue.number }}-${{ github.run_id }}
          path: factory-runs/
          retention-days: 14
```

### How the handoff works

1. Apply `factory:triage` to an issue → CI runs `triage` and transitions the label to `factory:spec`.
2. Because `FACTORY_GH_TOKEN` is a bot PAT or GitHub App token, the label event triggers CI again for `factory:spec` → CI writes the spec and stops at `factory:spec-ready`.
3. You review the spec and apply `factory:build` → CI ignores `factory:build`, and your local `acp-factory next` (or `cron`/`systemd` timer) runs `build` and `review`.

## Recipe 2 — Standalone PR Review in CI

Run `acp-factory review` on pull requests without using the full issue state machine:

```yaml
name: acp-factory PR review

on:
  pull_request:
    types: [opened, synchronize, ready_for_review]

concurrency:
  group: acp-factory-pr-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  review:
    if: ${{ !github.event.pull_request.draft }}
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - uses: astral-sh/setup-uv@v5

      - name: Install acp-factory and agent CLI
        run: |
          uv tool install git+https://github.com/stephanie-w/acp-factory.git
          # Install your configured ACP agent binary here

      - name: Run review
        env:
          FACTORY_GH_TOKEN: ${{ secrets.FACTORY_GH_TOKEN }}
          FACTORY_RUNS_DIR: ${{ github.workspace }}/factory-runs
          DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}
        run: |
          acp-factory review --base origin/${{ github.base_ref }} --dry-run

      - name: Upload review artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: factory-review-pr-${{ github.event.pull_request.number }}
          path: factory-runs/
          retention-days: 14
```

Drop `--dry-run` once you are happy with the generated `report.md` and want `acp-factory` to post findings directly.
