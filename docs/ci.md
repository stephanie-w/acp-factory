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

## Choosing an ACP Agent by Platform

| Platform / Auth Model | Recommended Agent | Why | CI Notes |
| :--- | :--- | :--- | :--- |
| **AWS (Bedrock / CodeBuild / IAM OIDC)** | **`opencode` (Amazon Bedrock)** *(recommended)* | Single native ACP binary (`opencode acp`), IAM role / OIDC auth (no static API keys), stays within AWS billing & VPC/data residency, supports `session/fork` (parallel review) and multi-family Bedrock models (cross-model review). | Allowlist AWS vars in `keep_env` (`env.py` strips `^AWS_`). |
| **AWS (Bedrock, Claude-only teams)** | **Claude Code (`@zed-industries/claude-code-acp`)** | Claude-tuned harness and prompt caching via `CLAUDE_CODE_USE_BEDROCK=1`; supports `session/fork` and effort levels. | Requires Node/npm ACP adapter in CI; Claude models only. |
| **AWS (Kiro / IAM Identity Center)** | **`kiro` (`kiro-cli acp`)** | AWS-native CLI when org standardizes on Kiro. | Auth is geared toward interactive SSO; no `session/fork`. |
| **GitHub Actions + Copilot Enterprise** | **`copilot`** | Reuses GitHub Copilot seats; auth via `COPILOT_GITHUB_TOKEN`. | Add `COPILOT_GITHUB_TOKEN` to `keep_env`; unbranched review + `read_only = false` (CI container or `[sandbox]` provides OS isolation). |
| **GCP / Direct API Keys** | **`opencode`** or **`agy`** | Direct API key or Google auth; `opencode` for parallel review, `agy` for `thought_level` planning. | Allowlist provider keys in `keep_env`. |

See [`docs/agents/README.md`](agents/README.md) for per-agent setup details.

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
| LLM / Agent API keys & AWS IAM vars | Model provider auth for the ACP agent (e.g. `DEEPSEEK_API_KEY`, `GEMINI_API_KEY`, `COPILOT_GITHUB_TOKEN`, `AWS_*`) | `build_workspace_env()` strips `*_API_KEY`, `*_TOKEN`, and `^AWS_` from **both** checks and the ACP agent subprocess by default (see [`docs/guardrails.md`](guardrails.md#3-subprocess-environment-isolation-envpy)). List the exact variables your agent needs in `keep_env` in `.factory/config.toml`. |
| `FACTORY_RUNS_DIR` | Directory where `run.json`, transcripts, and `report.md` are written | Point at an external runner temp path (e.g. `${{ runner.temp }}/factory-runs` or `/tmp/factory-runs`) outside the workspace so CI can upload run artifacts without exposing them inside the checkout. |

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
          FACTORY_RUNS_DIR: ${{ runner.temp }}/factory-runs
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
          path: ${{ runner.temp }}/factory-runs/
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
          FACTORY_RUNS_DIR: ${{ runner.temp }}/factory-runs
          DEEPSEEK_API_KEY: ${{ secrets.DEEPSEEK_API_KEY }}
        run: |
          acp-factory review --base origin/${{ github.base_ref }} --dry-run

      - name: Upload review artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: factory-review-pr-${{ github.event.pull_request.number }}
          path: ${{ runner.temp }}/factory-runs/
          retention-days: 14
```

Drop `--dry-run` once you are happy with the generated `report.md` and want `acp-factory` to post findings directly.

## Recipe 3 — AWS CodeBuild + Amazon Bedrock (`opencode`)

Running `acp-factory` in AWS CodeBuild with `opencode` + Amazon Bedrock keeps model inference inside your AWS account using IAM role credentials (no static LLM API keys). You can trigger CodeBuild directly from GitHub webhooks or from a lightweight GitHub Actions workflow (`aws-actions/aws-codebuild-run-build`) that forwards `ISSUE_NUMBER`.

### 1. Allowlist AWS IAM Variables in `.factory/config.toml`

Because `acp-factory` strips `^AWS_` variables by default, allowlist the CodeBuild / OIDC credential variables in `.factory/config.toml`:

```toml
# CodeBuild IAM role (container metadata) + optional GitHub Actions OIDC
keep_env = [
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
]

[agent]
name = "opencode"
command = ["opencode", "acp"]
timeout = 600
```

*(Only include the subset matching your runner: CodeBuild uses `AWS_REGION` + `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`; GitHub Actions OIDC with `aws-actions/configure-aws-credentials` exports `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_SESSION_TOKEN`.)*

### 2. Minimal `buildspec.yml`

```yaml
version: 0.2

env:
  secrets-manager:
    FACTORY_GH_TOKEN: "acp-factory/github-token:token"

phases:
  install:
    commands:
      - curl -LsSf https://astral.sh/uv/install.sh | sh
      - export PATH="$HOME/.local/bin:$PATH"
      - uv tool install git+https://github.com/stephanie-w/acp-factory.git
      # Install opencode binary (or bake uv, acp-factory, and opencode into a custom ECR image)
  build:
    commands:
      - export FACTORY_RUNS_DIR="/tmp/factory-runs"
      - acp-factory issue "$ISSUE_NUMBER" --max-turns 10 --max-cost 2.00

artifacts:
  base-directory: /tmp/factory-runs
  files:
    - "**/*"
  discard-paths: no
```

*(Ensure CodeBuild's source `gitCloneDepth` is set to `0` so full git history is available for `git diff` and worktrees. For corporate proxies, also add `"NODE_OPTIONS"` to `keep_env` if needed.)*

### 3. Cost Allocation Tags on Amazon Bedrock

Base Bedrock foundation model IDs cannot be tagged directly. To attribute Bedrock spend by repo, team, or stage in AWS Cost Explorer / CUR:

1. **Create a Bedrock Application Inference Profile** wrapping your target foundation model (or cross-region system inference profile) and attach your AWS cost allocation tags (e.g. `Project`, `Team`, `CostCenter`, `Stage`).
2. **Activate those tag keys** in **AWS Billing → Cost Allocation Tags** (propagation takes up to 24 hours).
3. **Configure OpenCode to invoke the Application Inference Profile ARN** (instead of the raw foundation model ID) in `opencode.json` under `provider.amazon-bedrock.models`, and reference that model ID in `.factory/config.toml`.
4. **Enforce via IAM (optional):** Restrict the CodeBuild IAM role's `bedrock:InvokeModel` / `bedrock:InvokeModelWithResponseStream` permissions to only your tagged Application Inference Profile ARNs so untagged model calls are denied.

*(Tag the CodeBuild project separately for compute cost attribution, and upload `factory-runs/` for per-issue / per-run token inspection via `acp-factory stats`.)*
