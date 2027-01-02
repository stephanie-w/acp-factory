"""CLI entrypoint for acp-factory."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .audit import render_audit_report, run_audit
from .config import (
    FactoryConfig,
    SandboxBackend,
    SchemaFormat,
    SchemaTarget,
    render_schema,
)
from .github import (
    RepoAdmission,
    build_repo_admission,
    list_actionable_issues,
    list_all_factory_issues,
)
from .history import list_fleet_run_history, list_run_history, select_retro_runs
from .inspect import (
    compute_attempt_stats,
    compute_branched_run_stats,
    compute_runs_stats,
    compute_transcript_stats,
    discover_run_branches,
    extract_tool_duration,
    extract_tool_exit_code,
    extract_tool_output,
    filter_tool_calls,
    load_transcript,
    resolve_run_dir,
    resolve_transcript_path,
    search_text_lines,
)
from .repo import resolve_main_repo_root
from .resources import load_bundled_text
from .runner import run_factory
from .runner.loop import run_branch_review, run_issue_stage
from .runner.prompts import build_retro_prompt
from .runner.worktree import (
    GitSyncError,
    WorktreeManager,
    ensure_workspace_git_sync,
)
from .scaffold import (
    format_acpterm_readiness_hint,
    inspect_acpterm_readiness,
    parse_stage_agent_overrides,
    render_multi_stage_config,
    resolve_agent_profile,
)
from .task import (
    IssueBlocker,
    TaskContext,
    extract_repo_slug,
    format_blocker_ref,
)
from .ui.display import FactoryDisplay, _safe_markup, console

app = typer.Typer(
    name="acp-factory",
    help="ACP-driven automated coding runner with multi-stage workflows, personas, APM skills, and self-healing retry loops (powered by acpterm).",
    add_completion=False,
    no_args_is_help=False,
)

_SandboxBackendOption = Annotated[
    SandboxBackend | None,
    typer.Option(
        "--sandbox",
        help="Override the OS sandbox backend for this run: 'none', 'bwrap', or 'podman'.",
    ),
]
_SandboxImageOption = Annotated[
    str | None,
    typer.Option(
        "--sandbox-image",
        help="Override [sandbox].image (e.g. 'localhost/rust-sandbox:arch').",
    ),
]
_SandboxRoOption = Annotated[
    list[str] | None,
    typer.Option(
        "--sandbox-ro",
        help="Append a read-only host mount path to [sandbox].extra_ro_paths (repeatable; supports ~ and $ENV_VAR).",
    ),
]
_SandboxRwOption = Annotated[
    list[str] | None,
    typer.Option(
        "--sandbox-rw",
        help="Append a read-write host mount path to [sandbox].extra_rw_paths (repeatable; supports ~ and $ENV_VAR).",
    ),
]


@app.callback()
def _budget_callback(
    ctx: typer.Context,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=1,
            help="Cumulative token cap across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost",
            min=0.0,
            help="Cumulative cost cap in USD across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_turns: Annotated[
        int | None,
        typer.Option(
            "--max-turns",
            min=1,
            help="Maximum number of agent turns allowed in a run (overrides the budget configuration section).",
        ),
    ] = None,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Keep banners and show a spinner + truncated response instead of streaming ACP output.",
        ),
    ] = False,
) -> None:
    """Execution budget guardrails overriding the `[budget]` configuration section."""
    ctx.obj = {
        "max_tokens": max_tokens,
        "max_cost": max_cost,
        "max_turns": max_turns,
        "quiet": quiet,
    }


def _quiet_display(ctx: typer.Context) -> FactoryDisplay | None:
    """Return a quiet FactoryDisplay when `-q`/`--quiet` is set, else None."""
    if (ctx.obj or {}).get("quiet"):
        return FactoryDisplay(quiet=True)
    return None


def _resolve_use_fleet(
    fleet: bool | None,
    fleet_config_file: Path | None,
    base_cfg: FactoryConfig,
) -> bool:
    """Decide whether fleet mode is active for `next`, `status`, and `history`.

    An explicit `--fleet-config` enables fleet mode unless `--no-fleet` is passed;
    otherwise an explicit `--fleet`/`--no-fleet` wins, falling back to whether the
    resolved config already declares a `[fleet]` section.
    """
    if fleet_config_file is not None:
        return fleet is not False
    if fleet is not None:
        return fleet
    return base_cfg.fleet is not None


# Starter config templates are bundled with the package and written verbatim.
_SCAFFOLD_TEMPLATE_FILES: dict[str, str] = {
    "factory.yaml": "templates/factory.yaml",
    "config.toml": "templates/config.toml",
    "apm.yml": "templates/apm.yml",
}


@app.command("run")
def run_cmd(
    ctx: typer.Context,
    task_arg: Annotated[
        str | None,
        typer.Argument(
            help="Optional task description (overrides 'task' in configuration)."
        ),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to .factory/config.toml or factory.yaml configuration file.",
        ),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to load (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config.",
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Target workspace directory.",
        ),
    ] = Path("."),
    stage: Annotated[
        str | None,
        typer.Option(
            "--stage",
            "-s",
            help="Named stage to execute (e.g. 'triage', 'spec', 'build', 'review').",
        ),
    ] = None,
    task_opt: Annotated[
        str | None,
        typer.Option(
            "--task",
            "-t",
            help="Task prompt override.",
        ),
    ] = None,
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            "-a",
            help="acpterm agent name (e.g. 'opencode', 'kiro', 'agy').",
        ),
    ] = None,
    agent_cmd: Annotated[
        str | None,
        typer.Option(
            "--agent-cmd",
            help="Explicit ACP agent command string (e.g. 'kiro-cli acp' or 'copilot acp').",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Override the active LLM model for the ACP session.",
        ),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode",
            help="Override the active agent mode for the ACP session.",
        ),
    ] = None,
    thought_level: Annotated[
        str | None,
        typer.Option(
            "--thought-level",
            help=(
                "Override the ACP agent reasoning/thinking level for the session "
                "(agent-defined values, e.g. 'low', 'medium', 'high')."
            ),
        ),
    ] = None,
    read_only: Annotated[
        bool | None,
        typer.Option(
            "--read-only/--no-read-only",
            help="Run the agent in read-only mode (disables file writes).",
        ),
    ] = None,
    suppress_reads: Annotated[
        bool | None,
        typer.Option(
            "--suppress-reads/--no-suppress-reads",
            help=(
                "Collapse noisy file-read payloads in live terminal streaming into "
                "compact line/size summaries."
            ),
        ),
    ] = None,
    persona: Annotated[
        str | None,
        typer.Option(
            "--persona",
            help="Path to a persona Markdown file (or inline role instructions).",
        ),
    ] = None,
    skill: Annotated[
        list[str] | None,
        typer.Option(
            "--skill",
            help="Skill path (SKILL.md) or APM skill package name to attach (repeatable).",
        ),
    ] = None,
    setup: Annotated[
        list[str] | None,
        typer.Option(
            "--setup",
            help="Pre-execution setup shell command(s) (repeatable, e.g. --setup 'uv sync').",
        ),
    ] = None,
    check: Annotated[
        list[str] | None,
        typer.Option(
            "--check",
            "-k",
            help="Validation check name(s) or shell command(s) to run sequentially (repeatable).",
        ),
    ] = None,
    review: Annotated[
        list[str] | None,
        typer.Option(
            "--review",
            help="Agent review prompt check(s) (repeatable).",
        ),
    ] = None,
    max_attempts: Annotated[
        int | None,
        typer.Option(
            "--max-attempts",
            "--attempts",
            "-n",
            help="Maximum worker retry attempts.",
        ),
    ] = None,
    timeout: Annotated[
        int | None,
        typer.Option(
            "--timeout",
            help="Per-turn agent timeout in seconds.",
        ),
    ] = None,
    worktree: Annotated[
        bool | None,
        typer.Option(
            "--worktree/--no-worktree",
            help="Run inside an isolated temporary git worktree.",
        ),
    ] = None,
    keep_worktree: Annotated[
        bool | None,
        typer.Option(
            "--keep-worktree",
            help="Always preserve the temporary git worktree after completion.",
        ),
    ] = None,
    export: Annotated[
        Path | None,
        typer.Option(
            "--export",
            help="Export Markdown session transcripts to the specified file path.",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Log raw ACP JSON-RPC messages.",
        ),
    ] = False,
    dry_run: Annotated[
        bool | None,
        typer.Option(
            "--dry-run/--no-dry-run",
            help="Disable automatic GitHub writes; save output files and print manual gh commands.",
        ),
    ] = None,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=1,
            help="Cumulative token cap across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost",
            min=0.0,
            help="Cumulative cost cap in USD across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_turns: Annotated[
        int | None,
        typer.Option(
            "--max-turns",
            min=1,
            help="Maximum number of agent turns allowed in a run (overrides the budget configuration section).",
        ),
    ] = None,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Skip pre-flight git fetch and upstream branch sync.",
        ),
    ] = False,
    stop_on_denial: Annotated[
        bool,
        typer.Option(
            "--stop-on-denial",
            help="Cancel the active turn and exit non-zero on the first observed permission denial.",
        ),
    ] = False,
    strict_denials: Annotated[
        bool,
        typer.Option(
            "--strict-denials",
            help=(
                "Imply --stop-on-denial and also abort on intentional guardrail "
                "redirect nudges (lockfile dumps, grep/find alternatives)."
            ),
        ),
    ] = False,
    sandbox_backend: _SandboxBackendOption = None,
    sandbox_image: _SandboxImageOption = None,
    sandbox_ro_paths: _SandboxRoOption = None,
    sandbox_rw_paths: _SandboxRwOption = None,
) -> None:
    """Execute the [Setup -> Worker Agent -> Checks -> Feedback Loop] workflow."""
    resolved_workspace = workspace.resolve()
    if not offline:
        try:
            asyncio.run(ensure_workspace_git_sync(resolved_workspace, offline=offline))
        except GitSyncError as exc:
            console.print(f"[bold red]Git Sync Error:[/bold red] {exc}")
            raise typer.Exit(code=1) from exc

    try:
        cfg = FactoryConfig.discover(
            resolved_workspace, config_file, profile=profile, factory=factory
        )
        effective_task = task_opt or task_arg
        budget = ctx.obj or {}
        eff_max_tokens = (
            max_tokens if max_tokens is not None else budget.get("max_tokens")
        )
        eff_max_cost = max_cost if max_cost is not None else budget.get("max_cost")
        eff_max_turns = max_turns if max_turns is not None else budget.get("max_turns")
        cfg = cfg.with_overrides(
            stage=stage,
            workspace=resolved_workspace,
            task=effective_task,
            agent_name=agent,
            agent_command=agent_cmd,
            model=model,
            mode=mode,
            thought_level=thought_level,
            read_only=read_only,
            suppress_reads=suppress_reads,
            persona=persona,
            skills=skill,
            timeout=timeout,
            checks=check,
            review_prompts=review,
            setup_cmds=setup,
            max_attempts=max_attempts,
            max_tokens=eff_max_tokens,
            max_cost=eff_max_cost,
            max_turns=eff_max_turns,
            worktree=worktree,
            keep_worktree=keep_worktree,
            dry_run=dry_run,
            sandbox_backend=sandbox_backend,
            sandbox_image=sandbox_image,
            sandbox_ro_paths=sandbox_ro_paths,
            sandbox_rw_paths=sandbox_rw_paths,
        )
    except Exception as exc:
        console.print(f"[bold red]Configuration Error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    if not cfg.task.strip():
        console.print(
            "[bold red]Error:[/bold red] No task specified. Provide a task in configuration, "
            "select a `--stage` with a prompt file, or pass a task via CLI "
            '(e.g. `acp-factory run "Implement feature X" --stage build`).'
        )
        raise typer.Exit(code=1)

    try:
        outcome = asyncio.run(
            run_factory(
                cfg,
                resolved_workspace,
                display=_quiet_display(ctx),
                verbose=verbose,
                export_transcript=export,
                stop_on_denial=stop_on_denial or strict_denials,
                strict_denials=strict_denials,
            )
        )
    except KeyboardInterrupt as exc:
        console.print(
            "\n[yellow]Interrupted by user (SIGINT). Child processes cleaned up.[/yellow]"
        )
        raise typer.Exit(code=130) from exc
    except Exception as exc:
        console.print(f"[bold red]Run Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc

    if outcome.retro_report_path:
        console.print(
            f"[bold cyan]Retro Report:[/bold cyan] {outcome.retro_report_path}"
        )
    raise typer.Exit(code=outcome.exit_code)


@app.command("retro")
def retro_cmd(
    ctx: typer.Context,
    targets: Annotated[
        list[str] | None,
        typer.Argument(
            help=(
                "Explicit run target(s): 'latest' or one or more run IDs / "
                "unambiguous prefixes."
            )
        ),
    ] = None,
    last: Annotated[
        int | None,
        typer.Option(
            "--last",
            "-n",
            min=1,
            help="Select the last N matching non-retro runs.",
        ),
    ] = None,
    issue: Annotated[
        int | None,
        typer.Option(
            "--issue",
            min=1,
            help="Select non-retro runs belonging to GitHub issue #N.",
        ),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            "-b",
            help="Select non-retro runs recorded for branch <name>.",
        ),
    ] = None,
    stage: Annotated[
        str | None,
        typer.Option(
            "--stage",
            "-s",
            help="Filter selected runs to a single stage (e.g. 'build').",
        ),
    ] = None,
    focus: Annotated[
        str | None,
        typer.Option(
            "--focus",
            help="Optional focus note appended to the retro prompt.",
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to configuration file."),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to load (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config.",
        ),
    ] = None,
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            "-a",
            help="acpterm agent name (e.g. 'opencode', 'kiro', 'agy').",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Override the active LLM model for the ACP session.",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Log raw ACP JSON-RPC messages."),
    ] = False,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=1,
            help="Cumulative token cap across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost",
            min=0.0,
            help="Cumulative cost cap in USD across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_turns: Annotated[
        int | None,
        typer.Option(
            "--max-turns",
            min=1,
            help="Maximum number of agent turns allowed in a run (overrides the budget configuration section).",
        ),
    ] = None,
    sandbox_backend: _SandboxBackendOption = None,
    sandbox_image: _SandboxImageOption = None,
    sandbox_ro_paths: _SandboxRoOption = None,
    sandbox_rw_paths: _SandboxRwOption = None,
) -> None:
    """Run a retrospective against deterministically selected local factory runs."""
    resolved_workspace = workspace.resolve()
    try:
        base_cfg = FactoryConfig.discover(
            resolved_workspace, config_file, profile=profile, factory=factory
        )
    except Exception as exc:
        console.print(f"[bold red]Configuration Error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    try:
        records = list_run_history(
            resolved_workspace,
            runs_dir=base_cfg.resolve_runs_dir(resolved_workspace),
        )
    except Exception as exc:
        console.print(
            f"[bold red]Configuration Error:[/bold red] {_safe_markup(str(exc))}"
        )
        raise typer.Exit(code=1) from exc
    try:
        selected_runs = select_retro_runs(
            records,
            targets=tuple(targets or ()),
            last=last,
            issue=issue,
            branch=branch,
            stage=stage,
        )
    except ValueError as exc:
        console.print(f"[bold red]Selection Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc

    if not selected_runs:
        console.print("No matching runs found for retrospective.")
        raise typer.Exit(code=0)

    budget = ctx.obj or {}
    eff_max_tokens = max_tokens if max_tokens is not None else budget.get("max_tokens")
    eff_max_cost = max_cost if max_cost is not None else budget.get("max_cost")
    eff_max_turns = max_turns if max_turns is not None else budget.get("max_turns")

    try:
        common_overrides: dict[str, Any] = {
            "workspace": resolved_workspace,
            "agent_name": agent,
            "model": model,
            "max_tokens": eff_max_tokens,
            "max_cost": eff_max_cost,
            "max_turns": eff_max_turns,
            "sandbox_backend": sandbox_backend,
            "sandbox_image": sandbox_image,
            "sandbox_ro_paths": sandbox_ro_paths,
            "sandbox_rw_paths": sandbox_rw_paths,
        }
        if "retro" in base_cfg.stages:
            cfg = base_cfg.with_overrides(stage="retro", **common_overrides)
            base_prompt = cfg.task
        else:
            base_prompt = load_bundled_text("prompts/retro.md").strip()
            cfg = base_cfg.with_overrides(
                task=base_prompt,
                read_only=True,
                persona="agents/architect.agent.md",
                skills=["retro"],
                **common_overrides,
            )
            cfg.active_stage = "retro"
        cfg = cfg.with_overrides(
            task=build_retro_prompt(base_prompt, selected_runs, focus=focus)
        )
    except Exception as exc:
        console.print(
            f"[bold red]Configuration Error:[/bold red] {_safe_markup(str(exc))}"
        )
        raise typer.Exit(code=1) from exc

    try:
        outcome = asyncio.run(
            run_factory(
                cfg,
                resolved_workspace,
                display=_quiet_display(ctx),
                verbose=verbose,
            )
        )
    except KeyboardInterrupt as exc:
        console.print(
            "\n[yellow]Interrupted by user (SIGINT). Child processes cleaned up.[/yellow]"
        )
        raise typer.Exit(code=130) from exc
    except Exception as exc:
        console.print(f"[bold red]Retro Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc

    if outcome.retro_report_path:
        console.print(
            f"[bold cyan]Retro Report:[/bold cyan] {outcome.retro_report_path}"
        )
    raise typer.Exit(code=outcome.exit_code)


@app.command("issue")
def issue_cmd(
    ctx: typer.Context,
    issue_number: Annotated[
        int,
        typer.Argument(help="GitHub Issue number to process (e.g. 42)."),
    ],
    stage: Annotated[
        str | None,
        typer.Option(
            "--stage",
            "-s",
            help="Explicit stage override (defaults to the issue's current `factory:*` label).",
        ),
    ] = None,
    flow: Annotated[
        str | None,
        typer.Option(
            "--flow",
            "-f",
            help="Explicit flow override (e.g. 'pr', 'refactor'; defaults to `flow:<name>` label or unique stage inference).",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Bypass pre-flight guards (mismatched/CLOSED --stage overrides and open dependency blockers).",
        ),
    ] = False,
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to configuration file."),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to load (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config.",
        ),
    ] = None,
    dry_run: Annotated[
        bool | None,
        typer.Option(
            "--dry-run/--no-dry-run",
            help="Run the ACP stage live, save output files locally, and print manual gh commands without mutating GitHub.",
        ),
    ] = None,
    suppress_reads: Annotated[
        bool | None,
        typer.Option(
            "--suppress-reads/--no-suppress-reads",
            help=(
                "Collapse noisy file-read payloads in live terminal streaming into "
                "compact line/size summaries."
            ),
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Log raw ACP JSON-RPC messages."),
    ] = False,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=1,
            help="Cumulative token cap across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost",
            min=0.0,
            help="Cumulative cost cap in USD across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_turns: Annotated[
        int | None,
        typer.Option(
            "--max-turns",
            min=1,
            help="Maximum number of agent turns allowed in a run (overrides the budget configuration section).",
        ),
    ] = None,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Skip pre-flight git fetch and upstream branch sync.",
        ),
    ] = False,
    stop_on_denial: Annotated[
        bool,
        typer.Option(
            "--stop-on-denial",
            help="Cancel the active turn and exit non-zero on the first observed permission denial.",
        ),
    ] = False,
    strict_denials: Annotated[
        bool,
        typer.Option(
            "--strict-denials",
            help=(
                "Imply --stop-on-denial and also abort on intentional guardrail "
                "redirect nudges (lockfile dumps, grep/find alternatives)."
            ),
        ),
    ] = False,
    sandbox_backend: _SandboxBackendOption = None,
    sandbox_image: _SandboxImageOption = None,
    sandbox_ro_paths: _SandboxRoOption = None,
    sandbox_rw_paths: _SandboxRwOption = None,
) -> None:
    """Inspect a GitHub Issue's `factory:*` label, run its stage, update its body in-place, and transition its label."""
    try:
        budget = ctx.obj or {}
        eff_max_tokens = (
            max_tokens if max_tokens is not None else budget.get("max_tokens")
        )
        eff_max_cost = max_cost if max_cost is not None else budget.get("max_cost")
        eff_max_turns = max_turns if max_turns is not None else budget.get("max_turns")
        outcome = asyncio.run(
            run_issue_stage(
                workspace.resolve(),
                issue_number,
                stage_override=stage,
                flow_override=flow,
                force=force,
                config_file=config_file,
                factory=factory,
                profile=profile,
                dry_run=dry_run,
                display=_quiet_display(ctx),
                verbose=verbose,
                max_tokens=eff_max_tokens,
                max_cost=eff_max_cost,
                max_turns=eff_max_turns,
                offline=offline,
                stop_on_denial=stop_on_denial or strict_denials,
                strict_denials=strict_denials,
                suppress_reads=suppress_reads,
                sandbox_backend=sandbox_backend,
                sandbox_image=sandbox_image,
                sandbox_ro_paths=sandbox_ro_paths,
                sandbox_rw_paths=sandbox_rw_paths,
            )
        )
    except KeyboardInterrupt as exc:
        console.print(
            "\n[yellow]Interrupted by user (SIGINT). Child processes cleaned up.[/yellow]"
        )
        raise typer.Exit(code=130) from exc
    except GitSyncError as exc:
        console.print(f"[bold red]Git Sync Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        console.print(
            f"[bold red]Issue Stage Error:[/bold red] {_safe_markup(str(exc))}"
        )
        raise typer.Exit(code=1) from exc

    if outcome.stage_verdict:
        v = outcome.stage_verdict
        console.print(
            f"[bold green]✓ Issue #{issue_number}[/bold green] stage [cyan]{_safe_markup(v.stage)}[/cyan] "
            f"-> label [bold yellow]{_safe_markup(v.target_label)}[/bold yellow] ({_safe_markup(v.summary)})"
        )
    elif outcome.failure_reason:
        console.print(
            f"[bold red]Issue #{issue_number} stage failed:[/bold red] "
            f"{_safe_markup(outcome.failure_reason)}"
        )
    if outcome.report_path:
        console.print(f"[bold cyan]Review Report:[/bold cyan] {outcome.report_path}")
    if outcome.build_notes_path:
        console.print(f"[bold cyan]Build Notes:[/bold cyan] {outcome.build_notes_path}")
    raise typer.Exit(code=outcome.exit_code)


@app.command("review")
def review_cmd(
    ctx: typer.Context,
    description: Annotated[
        str | None,
        typer.Argument(
            help="Optional description of the change (checked as a claim against the diff)."
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            "-b",
            help="Branch to review (defaults to currently checked-out branch in workspace).",
        ),
    ] = None,
    base: Annotated[
        str | None,
        typer.Option(
            "--base",
            help=(
                "Base branch to compare against (defaults to the configured "
                "base_branch or the auto-detected repository default branch)."
            ),
        ),
    ] = None,
    create_pr: Annotated[
        bool,
        typer.Option(
            "--create-pr/--no-create-pr",
            help="Push branch and open/update a standalone GitHub Pull Request if review passes.",
        ),
    ] = False,
    title: Annotated[
        str | None,
        typer.Option(
            "--title",
            help="Explicit Pull Request title when used with --create-pr.",
        ),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to configuration file."),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to load (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config.",
        ),
    ] = None,
    dry_run: Annotated[
        bool | None,
        typer.Option(
            "--dry-run/--no-dry-run",
            help="Run the review live, save the PR/review body locally, and print manual git/gh commands.",
        ),
    ] = None,
    suppress_reads: Annotated[
        bool | None,
        typer.Option(
            "--suppress-reads/--no-suppress-reads",
            help=(
                "Collapse noisy file-read payloads in live terminal streaming into "
                "compact line/size summaries."
            ),
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Log raw ACP JSON-RPC messages."),
    ] = False,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Skip pre-flight git fetch and upstream branch sync.",
        ),
    ] = False,
    sandbox_backend: _SandboxBackendOption = None,
    sandbox_image: _SandboxImageOption = None,
    sandbox_ro_paths: _SandboxRoOption = None,
    sandbox_rw_paths: _SandboxRwOption = None,
) -> None:
    """Review a working branch without a GitHub Issue and optionally open a standalone Pull Request."""
    try:
        outcome = asyncio.run(
            run_branch_review(
                workspace.resolve(),
                description=description,
                branch=branch,
                base=base,
                create_pr=create_pr,
                pr_title=title,
                config_file=config_file,
                factory=factory,
                profile=profile,
                dry_run=dry_run,
                display=_quiet_display(ctx),
                verbose=verbose,
                offline=offline,
                suppress_reads=suppress_reads,
                sandbox_backend=sandbox_backend,
                sandbox_image=sandbox_image,
                sandbox_ro_paths=sandbox_ro_paths,
                sandbox_rw_paths=sandbox_rw_paths,
            )
        )
    except KeyboardInterrupt as exc:
        console.print(
            "\n[yellow]Interrupted by user (SIGINT). Child processes cleaned up.[/yellow]"
        )
        raise typer.Exit(code=130) from exc
    except GitSyncError as exc:
        console.print(f"[bold red]Git Sync Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        console.print(
            f"[bold red]Branch Review Error:[/bold red] {_safe_markup(str(exc))}"
        )
        raise typer.Exit(code=1) from exc

    if outcome.stage_verdict:
        v = outcome.stage_verdict
        color = "green" if v.status == "accepted" else "yellow"
        console.print(
            f"[bold {color}]Review Verdict:[/bold {color}] "
            f"[cyan]{_safe_markup(v.status)}[/cyan] ({_safe_markup(v.summary)})"
        )
    elif outcome.failure_reason:
        console.print(
            f"[bold red]Review failed:[/bold red] {_safe_markup(outcome.failure_reason)}"
        )
    if outcome.report_path:
        console.print(f"[bold cyan]Review Report:[/bold cyan] {outcome.report_path}")
    raise typer.Exit(code=outcome.exit_code)


def _print_cycle_warnings(admission: RepoAdmission) -> None:
    """Print one yellow warning line per dependency cycle detected during admission."""
    for cycle in admission.dependency_cycles:
        console.print(
            "[bold yellow]⚠ Dependency cycle detected: "
            f"{' -> '.join(cycle)}[/bold yellow]"
        )


@app.command("next")
def next_cmd(
    ctx: typer.Context,
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to configuration file."),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to load (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config.",
        ),
    ] = None,
    fleet: Annotated[
        bool | None,
        typer.Option(
            "--fleet/--no-fleet",
            help="Run one fleet pass across all 'fleet.repositories' entries (auto-enabled when a fleet section is configured).",
        ),
    ] = None,
    fleet_config_file: Annotated[
        Path | None,
        typer.Option(
            "--fleet-config",
            help="Path to an operator-level fleet YAML/TOML file (overrides repo-local and user-level fleet definitions).",
        ),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            min=1,
            help="Maximum number of actionable issues to process across the run (defaults to 1 without --all, or all with --all).",
        ),
    ] = None,
    all_issues: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Process all currently actionable issues sequentially instead of just the first one.",
        ),
    ] = False,
    dry_run: Annotated[
        bool | None,
        typer.Option(
            "--dry-run/--no-dry-run",
            help="Run the ACP stage live, save output files locally, and print manual gh commands without mutating GitHub.",
        ),
    ] = None,
    suppress_reads: Annotated[
        bool | None,
        typer.Option(
            "--suppress-reads/--no-suppress-reads",
            help=(
                "Collapse noisy file-read payloads in live terminal streaming into "
                "compact line/size summaries."
            ),
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Log raw ACP JSON-RPC messages."),
    ] = False,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=1,
            help="Cumulative token cap across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost",
            min=0.0,
            help="Cumulative cost cap in USD across all turns in a run (overrides the budget configuration section).",
        ),
    ] = None,
    max_turns: Annotated[
        int | None,
        typer.Option(
            "--max-turns",
            min=1,
            help="Maximum number of agent turns allowed in a run (overrides the budget configuration section).",
        ),
    ] = None,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Skip pre-flight git fetch and upstream branch sync.",
        ),
    ] = False,
    sandbox_backend: _SandboxBackendOption = None,
    sandbox_image: _SandboxImageOption = None,
    sandbox_ro_paths: _SandboxRoOption = None,
    sandbox_rw_paths: _SandboxRwOption = None,
) -> None:
    """Find open GitHub Issues with actionable `factory:*` labels and run their current stage."""
    resolved_workspace = workspace.resolve()

    async def _run_next() -> int:
        budget = ctx.obj or {}
        eff_max_tokens = (
            max_tokens if max_tokens is not None else budget.get("max_tokens")
        )
        eff_max_cost = max_cost if max_cost is not None else budget.get("max_cost")
        eff_max_turns = max_turns if max_turns is not None else budget.get("max_turns")
        base_cfg = FactoryConfig.discover(
            resolved_workspace, config_file, profile=profile, factory=factory
        )
        use_fleet = _resolve_use_fleet(fleet, fleet_config_file, base_cfg)

        if use_fleet:
            from .runner.loop import run_fleet_next

            base_cfg = base_cfg.with_fleet_overlay(fleet_config_file).with_overrides(
                max_tokens=eff_max_tokens,
                max_cost=eff_max_cost,
                max_turns=eff_max_turns,
                sandbox_backend=sandbox_backend,
                sandbox_image=sandbox_image,
                sandbox_ro_paths=sandbox_ro_paths,
                sandbox_rw_paths=sandbox_rw_paths,
            )
            effective_limit = (
                limit if limit is not None else (None if all_issues else 1)
            )
            results = await run_fleet_next(
                base_cfg,
                limit=effective_limit,
                dry_run=dry_run,
                verbose=verbose,
                display=_quiet_display(ctx),
                suppress_reads=suppress_reads,
            )
            if not results:
                console.print(
                    "[dim]No fleet repositories configured ([fleet.repositories] is empty).[/dim]"
                )
                return 0
            exit_code = 0
            for res in results:
                if res.admission is not None:
                    _print_cycle_warnings(res.admission)
                if res.error:
                    console.print(
                        f"[bold red]✗ {res.repo_slug}[/bold red]: {res.error}"
                    )
                    exit_code = 1
                elif res.deferred_kind is not None:
                    console.print(
                        f"[yellow]⚠ {res.repo_slug}: deferred "
                        f"({_safe_markup(str(res.deferred_kind))}) — "
                        f"{_safe_markup(res.deferred_reason or 'provider deferred')}"
                        "[/yellow]"
                    )
                    exit_code = 1
                else:
                    console.print(
                        f"[bold green]✓ {res.repo_slug}[/bold green]: "
                        f"{res.issues_processed} issue(s) advanced"
                    )
            return exit_code

        tasks = await list_actionable_issues(resolved_workspace, config=base_cfg)
        if not tasks:
            console.print(
                "[dim]No open GitHub issues with actionable `factory:*` labels "
                "(triage, spec, build, review, done) found.[/dim]"
            )
            return 0

        repo_slug = next(
            (
                slug
                for task in tasks
                if (slug := extract_repo_slug(task.url)) is not None
            ),
            "",
        )
        admission = build_repo_admission(repo_slug, tasks, config=base_cfg)
        _print_cycle_warnings(admission)
        if not admission.actionable_issues:
            if admission.blocked_issues:
                details = "; ".join(
                    f"#{blocked.task.issue_number} "
                    f"({', '.join(b.ref for b in blocked.blockers)})"
                    for blocked in admission.blocked_issues
                )
                console.print(
                    "[yellow]"
                    f"{len(admission.blocked_issues)} actionable issue(s) blocked "
                    f"by open prerequisites: {details}"
                    "[/yellow]"
                )
            return 0

        if limit is not None:
            targets = admission.actionable_issues[:limit]
        elif all_issues:
            targets = admission.actionable_issues
        else:
            targets = admission.actionable_issues[:1]

        exit_code = 0
        for t in targets:
            console.print(
                f"\n[bold cyan]→ Processing Issue #{t.issue_number}:[/bold cyan] "
                f"{_safe_markup(t.title)} [dim](stage: {_safe_markup(t.current_stage or '')})[/dim]"
            )
            outcome = await run_issue_stage(
                resolved_workspace,
                t.issue_number,
                config_file=config_file,
                factory=factory,
                profile=profile,
                dry_run=dry_run,
                display=_quiet_display(ctx),
                verbose=verbose,
                max_tokens=eff_max_tokens,
                max_cost=eff_max_cost,
                max_turns=eff_max_turns,
                offline=offline,
                suppress_reads=suppress_reads,
                sandbox_backend=sandbox_backend,
                sandbox_image=sandbox_image,
                sandbox_ro_paths=sandbox_ro_paths,
                sandbox_rw_paths=sandbox_rw_paths,
            )
            if outcome.stage_verdict:
                v = outcome.stage_verdict
                console.print(
                    f"[bold green]✓ Issue #{t.issue_number}[/bold green] "
                    f"-> [bold yellow]{_safe_markup(v.target_label)}[/bold yellow] ({_safe_markup(v.summary)})"
                )
            if outcome.report_path:
                console.print(
                    f"[bold cyan]Review Report:[/bold cyan] {outcome.report_path}"
                )
            if outcome.build_notes_path:
                console.print(
                    f"[bold cyan]Build Notes:[/bold cyan] {outcome.build_notes_path}"
                )
            if outcome.is_provider_deferred:
                kind = (
                    str(outcome.failure_kind)
                    if outcome.failure_kind is not None
                    else "provider_deferred"
                )
                console.print(
                    f"[bold yellow]Provider deferral ({_safe_markup(kind)}) on "
                    f"Issue #{t.issue_number}: "
                    f"{_safe_markup(outcome.failure_reason or 'provider deferred')}. "
                    "Issue label was preserved; remaining queued issues were "
                    "skipped.[/bold yellow]"
                )
                exit_code = 1
                break
            if outcome.exit_code != 0:
                exit_code = outcome.exit_code
                if (
                    not outcome.is_provider_deferred
                    and outcome.stage_verdict is None
                    and outcome.failure_reason
                ):
                    console.print(
                        f"[bold red]Issue #{t.issue_number} stage failed:[/bold red] "
                        f"{_safe_markup(outcome.failure_reason)}"
                    )
                if not all_issues and limit is None:
                    break
        return exit_code

    try:
        rc = asyncio.run(_run_next())
    except KeyboardInterrupt as exc:
        console.print(
            "\n[yellow]Interrupted by user (SIGINT). Child processes cleaned up.[/yellow]"
        )
        raise typer.Exit(code=130) from exc
    except GitSyncError as exc:
        console.print(f"[bold red]Git Sync Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        console.print(f"[bold red]Error:[/bold red] {_safe_markup(str(exc))}")
        raise typer.Exit(code=1) from exc

    raise typer.Exit(code=rc)


def _blocker_map(
    admission: RepoAdmission | None,
) -> dict[int, list[IssueBlocker]]:
    """Map blocked issue numbers to their open blockers from a repo admission."""
    if admission is None:
        return {}
    return {
        blocked.task.issue_number: blocked.blockers
        for blocked in admission.blocked_issues
    }


def _state_description(
    t: TaskContext,
    *,
    config: FactoryConfig | None = None,
    blockers: list[IssueBlocker] | None = None,
    repo_slug: str | None = None,
) -> str:
    """Render a human-gate/stage description for a task's `factory:*` labels."""
    fac_labels = [lbl for lbl in t.labels if lbl.startswith("factory:")]
    if t.state.upper() != "CLOSED" and len(fac_labels) > 1:
        return (
            f"[bold red]⚠️ Multiple factory labels ({', '.join(fac_labels)})[/bold red]"
        )
    active_stage = t.stage_for_config(config)
    if active_stage:
        if blockers:
            refs = ", ".join(
                format_blocker_ref(blocker, current_repo_slug=repo_slug)
                for blocker in blockers
            )
            return f"[yellow]Blocked ({active_stage}; blocked by {refs})[/yellow]"
        return f"[green]Actionable ({active_stage})[/green]"
    if "factory:spec-ready" in fac_labels:
        return "[bold magenta]🛑 Human Gate 1 (Spec Approval)[/bold magenta]"
    if "factory:plan-ready" in fac_labels:
        return "[bold magenta]🛑 Human Gate 1 (Plan Approval)[/bold magenta]"
    if "factory:pr-ready" in fac_labels:
        return "[bold magenta]🛑 Human Gate 2 (PR Review & Merge)[/bold magenta]"
    if "factory:needs-human" in fac_labels:
        return "[bold red]⚠️ Needs Human Input[/bold red]"
    if "factory:completed" in fac_labels:
        return "[dim]Completed[/dim]"
    return "[dim]Idle[/dim]"


def _task_flow_label(t: TaskContext, *, config: FactoryConfig) -> str:
    """Return the display flow name for an issue in `status` tables."""
    if t.flow_label:
        return t.flow_label
    stage = t.stage_for_config(config)
    try:
        flow_name, _ = config.resolve_issue_flow(t.labels, stage=stage)
        return flow_name
    except ValueError:
        return "pr"


@app.command("status")
def status_cmd(
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to configuration file."),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to load (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config.",
        ),
    ] = None,
    fleet: Annotated[
        bool | None,
        typer.Option(
            "--fleet/--no-fleet",
            help="Show a per-repository fleet status table (auto-enabled when a fleet section is configured).",
        ),
    ] = None,
    fleet_config_file: Annotated[
        Path | None,
        typer.Option(
            "--fleet-config",
            help="Path to an operator-level fleet YAML/TOML file (overrides repo-local and user-level fleet definitions).",
        ),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            min=1,
            help="Maximum number of issues to display per repository (defaults to 50).",
        ),
    ] = None,
) -> None:
    """Display open `factory:*` GitHub Issues, their current stage/human gate, and local `.worktrees/`."""
    resolved_workspace = workspace.resolve()

    async def _show_status() -> None:
        base_cfg = FactoryConfig.discover(
            resolved_workspace, config_file, profile=profile, factory=factory
        )
        use_fleet = _resolve_use_fleet(fleet, fleet_config_file, base_cfg)

        if use_fleet:
            from .runner.loop import collect_fleet_status

            base_cfg = base_cfg.with_fleet_overlay(fleet_config_file)
            table = Table(title="acp-factory Fleet Status")
            table.add_column("Repository", style="bold cyan")
            table.add_column("Issue", justify="right", style="cyan")
            table.add_column("Flow", style="magenta", no_wrap=True)
            table.add_column("Title")
            table.add_column("Factory Label(s)", style="yellow")
            table.add_column("State / Gate")

            repo_cols = await collect_fleet_status(base_cfg, limit=limit or 50)
            any_rows = False
            for entry in repo_cols:
                repo_slug = entry.repo_slug
                if entry.error:
                    table.add_row(
                        repo_slug,
                        "-",
                        "-",
                        "-",
                        "-",
                        f"[bold red]Error: {entry.error}[/bold red]",
                    )
                    any_rows = True
                    continue
                if not entry.tasks:
                    table.add_row(repo_slug, "-", "-", "-", "-", "[dim]Idle[/dim]")
                    any_rows = True
                    continue
                blocked_map = _blocker_map(entry.admission)
                for t in entry.tasks:
                    fac_labels = [lbl for lbl in t.labels if lbl.startswith("factory:")]
                    state_desc = _state_description(
                        t,
                        config=base_cfg,
                        blockers=blocked_map.get(t.issue_number),
                        repo_slug=repo_slug,
                    )
                    table.add_row(
                        repo_slug,
                        f"#{t.issue_number}",
                        _task_flow_label(t, config=base_cfg),
                        t.title,
                        ", ".join(fac_labels),
                        state_desc,
                    )
                    any_rows = True
            console.print(table if any_rows else "[dim]No fleet issues found.[/dim]")
            for entry in repo_cols:
                if entry.admission is not None:
                    _print_cycle_warnings(entry.admission)
            return

        tasks = await list_all_factory_issues(
            resolved_workspace, limit=limit or 50, config=base_cfg
        )
        repo_slug = next(
            (
                slug
                for task in tasks
                if (slug := extract_repo_slug(task.url)) is not None
            ),
            "",
        )
        admission = build_repo_admission(repo_slug, tasks, config=base_cfg)
        blocked_map = _blocker_map(admission)
        main_root = resolve_main_repo_root(resolved_workspace)
        table = Table(title="acp-factory GitHub Issues & Worktrees")
        table.add_column("Issue", style="bold cyan", justify="right")
        table.add_column("Flow", style="magenta", no_wrap=True)
        table.add_column("Title")
        table.add_column("Factory Label(s)", style="yellow")
        table.add_column("State / Gate")
        table.add_column("Local Worktree")

        for t in tasks:
            fac_labels = [lbl for lbl in t.labels if lbl.startswith("factory:")]
            state_desc = _state_description(
                t,
                config=base_cfg,
                blockers=blocked_map.get(t.issue_number),
                repo_slug=repo_slug,
            )

            wt_path = WorktreeManager.issue_worktree_path(main_root, t.issue_number)
            wt_status = str(wt_path.relative_to(main_root)) if wt_path.exists() else "-"
            table.add_row(
                f"#{t.issue_number}",
                _task_flow_label(t, config=base_cfg),
                t.title,
                ", ".join(fac_labels),
                state_desc,
                wt_status,
            )

        if not tasks:
            console.print(
                "[dim]No open GitHub issues with `factory:*` labels found.[/dim]"
            )
        else:
            console.print(table)
        _print_cycle_warnings(admission)

    try:
        asyncio.run(_show_status())
    except Exception as exc:
        console.print(f"[bold red]Status Error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc


@app.command("init")
def init_cmd(
    path: Annotated[
        Path,
        typer.Option(
            "--path",
            "-p",
            help="Target directory or file path for initialization.",
        ),
    ] = Path("."),
    multi_stage: Annotated[
        bool,
        typer.Option(
            "--multi-stage",
            help="Compatible no-op; .factory/config.toml is scaffolded by default.",
        ),
    ] = False,
    single_stage: Annotated[
        bool,
        typer.Option(
            "--single-stage",
            help="Scaffold the legacy single-file factory.yaml instead.",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Overwrite existing configuration files if present.",
        ),
    ] = False,
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            help="Scaffold .factory/config.toml for a single agent (defaults to opencode).",
        ),
    ] = None,
    stage_agent: Annotated[
        list[str] | None,
        typer.Option(
            "--stage-agent",
            help="Override a stage agent as <stage>=<agent> (repeatable).",
        ),
    ] = None,
) -> None:
    """Create starter acp-factory configuration (.factory/ multi-stage by default)."""
    if multi_stage and single_stage:
        console.print(
            "[bold red]--multi-stage and --single-stage are mutually exclusive.[/bold red]"
        )
        raise typer.Exit(code=1)

    if single_stage and (agent is not None or stage_agent):
        console.print(
            "[bold red]--single-stage cannot be combined with --agent or "
            "--stage-agent.[/bold red]"
        )
        raise typer.Exit(code=1)

    if not single_stage:
        try:
            stage_overrides = parse_stage_agent_overrides(stage_agent)
            default_agent = "opencode" if agent is None else agent
            resolve_agent_profile(default_agent)
        except ValueError as exc:
            console.print(f"[bold red]Invalid agent configuration:[/bold red] {exc}")
            raise typer.Exit(code=1) from exc

        base_dir = (
            path.resolve()
            if path.is_dir() or not path.suffix
            else path.resolve().parent
        )
        factory_dir = base_dir / ".factory"
        config_toml = factory_dir / "config.toml"
        if config_toml.exists() and not force:
            console.print(
                f"[yellow]File already exists:[/yellow] {config_toml} (use --force to overwrite)"
            )
            raise typer.Exit(code=1)

        # Load the bundled templates up front so a broken package fails before any
        # scaffolded file (or directory) is written. Core personas, prompts, and
        # skills stay bundled; local .factory/ overrides are opt-in.
        try:
            template_contents = {
                name: load_bundled_text(_SCAFFOLD_TEMPLATE_FILES[name])
                for name in ("config.toml", "apm.yml")
            }
        except (OSError, ValueError) as exc:
            console.print(
                f"[bold red]Failed to load bundled scaffold resources:[/bold red] {exc}"
            )
            raise typer.Exit(code=1) from exc

        if agent is None and not stage_overrides:
            config_text = template_contents["config.toml"]
            referenced_agents = ("opencode",)
        else:
            config_text = render_multi_stage_config(default_agent, stage_overrides)
            referenced_agents = (default_agent, *stage_overrides.values())

        factory_dir.mkdir(parents=True, exist_ok=True)
        config_toml.write_text(config_text, encoding="utf-8")
        console.print(f"[bold green]✓ Created[/bold green] {config_toml}")

        apm_file = base_dir / "apm.yml"
        if not apm_file.exists() or force:
            apm_file.write_text(template_contents["apm.yml"], encoding="utf-8")
            console.print(f"[bold green]✓ Created[/bold green] {apm_file}")

        readiness = inspect_acpterm_readiness(referenced_agents)
        hint = format_acpterm_readiness_hint(readiness)
        if hint is not None:
            console.print(hint, markup=False, soft_wrap=True)
        return

    target = (path / "factory.yaml").resolve() if path.is_dir() else path.resolve()
    if target.exists() and not force:
        console.print(
            f"[yellow]File already exists:[/yellow] {target} (use --force to overwrite)"
        )
        raise typer.Exit(code=1)

    try:
        starter_config = load_bundled_text(_SCAFFOLD_TEMPLATE_FILES["factory.yaml"])
    except (OSError, ValueError) as exc:
        console.print(
            f"[bold red]Failed to load bundled scaffold resources:[/bold red] {exc}"
        )
        raise typer.Exit(code=1) from exc

    target.write_text(starter_config, encoding="utf-8")
    console.print(f"[bold green]✓ Created[/bold green] {target}")


@app.command("history")
def history_cmd(
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    config_file: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to configuration file."),
    ] = None,
    fleet: Annotated[
        bool | None,
        typer.Option(
            "--fleet/--no-fleet",
            help="Aggregate run history from all 'fleet.repositories' entries (auto-enabled when a fleet section is configured).",
        ),
    ] = None,
    fleet_config_file: Annotated[
        Path | None,
        typer.Option(
            "--fleet-config",
            help="Path to an operator-level fleet YAML/TOML file (overrides repo-local and user-level fleet definitions).",
        ),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            min=1,
            help="Maximum number of runs to display after merging fleet results (defaults to 50).",
        ),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Print run metadata as JSON instead of a table.",
        ),
    ] = False,
    short: Annotated[
        bool,
        typer.Option(
            "--short",
            "-s",
            help="Display a compact table (Run ID, Flow, Stage, Issue, Result; plus Repo with --fleet).",
        ),
    ] = False,
) -> None:
    """Show a chronological history of local factory runs (`.factory/runs/*/run.json`).

    Use `--fleet` to merge runs from every repository in the fleet configuration into
    a single timeline, newest first.
    """
    resolved_workspace = workspace.resolve()
    base_cfg = FactoryConfig.discover(resolved_workspace, config_file)
    use_fleet = _resolve_use_fleet(fleet, fleet_config_file, base_cfg)

    runs_dir = base_cfg.resolve_runs_dir(resolved_workspace)
    if use_fleet:
        records = list_fleet_run_history(base_cfg.with_fleet_overlay(fleet_config_file))
    else:
        records = list_run_history(resolved_workspace, runs_dir=runs_dir)

    limited = records[: limit or 50]
    if json_output:
        console.print(json.dumps(limited, indent=2), soft_wrap=True, markup=False)
        return

    if not records:
        if use_fleet:
            console.print("[dim]No factory runs found across fleet repositories.[/dim]")
        else:
            console.print(f"[dim]No factory runs found under `{runs_dir}`.[/dim]")
        return

    table = Table(title="acp-factory Run History")
    if short:
        table.add_column("Run ID", style="dim", no_wrap=True)
        table.add_column("Flow", style="magenta", no_wrap=True)
        table.add_column("Stage", style="cyan", no_wrap=True)
        table.add_column("Issue", justify="right", style="bold cyan", no_wrap=True)
        if use_fleet:
            table.add_column("Repo")
        table.add_column("Result", no_wrap=True)
    else:
        table.add_column("Run ID", style="dim")
        table.add_column("Flow", style="magenta", no_wrap=True)
        table.add_column("Stage", style="cyan", no_wrap=True)
        table.add_column("Model")
        table.add_column("Issue", justify="right", style="bold cyan", no_wrap=True)
        table.add_column("Repo")
        table.add_column("Branch", style="yellow")
        table.add_column("Attempts", justify="right", no_wrap=True)
        table.add_column("Dur", justify="right", no_wrap=True)
        table.add_column("Turns", justify="right", no_wrap=True)
        table.add_column("Tokens", justify="right", no_wrap=True)
        table.add_column("Cost", justify="right", no_wrap=True)
        table.add_column("Result", no_wrap=True)

    for rec in limited:
        issue = rec.get("issue_number")
        result = rec.get("succeeded")
        if result is True:
            result_cell = "[green]✓[/green]"
        elif result is False:
            result_cell = "[red]✗[/red]"
        else:
            result_cell = "-"
        run_id_cell = str(rec.get("run_id") or "-")
        flow_cell = str(rec.get("flow") or "-")
        stage_cell = str(rec.get("stage") or "-")
        issue_cell = f"#{issue}" if issue is not None else "-"
        repo_cell = str(rec.get("repo_slug") or "-")
        if short:
            short_row = [run_id_cell, flow_cell, stage_cell, issue_cell]
            if use_fleet:
                short_row.append(repo_cell)
            short_row.append(result_cell)
            table.add_row(*short_row)
            continue

        dur = rec.get("duration_seconds")
        usage = rec.get("usage") or {}
        telemetry = usage.get("telemetry_available") is True
        turns = usage.get("total_turns")
        tokens = usage.get("total_tokens")
        cost = usage.get("total_cost_usd")
        turns_cell = str(turns) if isinstance(turns, int) else "-"
        tokens_cell = (
            f"{int(tokens):,}"
            if telemetry and isinstance(tokens, (int, float))
            else "-"
        )
        cost_cell = (
            f"${cost:.4f}" if telemetry and isinstance(cost, (int, float)) else "-"
        )
        model_cell = str(rec.get("model") or "-")
        attempts_used = rec.get("attempts_used")
        max_attempts = rec.get("max_attempts")
        attempts_used_is_int = isinstance(attempts_used, int) and not isinstance(
            attempts_used, bool
        )
        max_attempts_is_int = isinstance(max_attempts, int) and not isinstance(
            max_attempts, bool
        )
        if attempts_used_is_int and max_attempts_is_int:
            attempts_cell = f"{attempts_used}/{max_attempts}"
        elif attempts_used_is_int:
            attempts_cell = str(attempts_used)
        else:
            attempts_cell = "-"
        table.add_row(
            run_id_cell,
            flow_cell,
            stage_cell,
            model_cell,
            issue_cell,
            repo_cell,
            str(rec.get("branch") or "-"),
            attempts_cell,
            f"{dur:.0f}s" if isinstance(dur, (int, float)) else "-",
            turns_cell,
            tokens_cell,
            cost_cell,
            result_cell,
        )
    console.print(table)


def _build_tool_calls_table(
    title: str, rows: list[tuple[int, dict[str, Any]]]
) -> Table:
    """Build a Rich summary table for matched tool calls."""
    table = Table(title=title)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("Kind", style="cyan", no_wrap=True)
    table.add_column("Name", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Exit", justify="right", no_wrap=True)
    table.add_column("Dur", justify="right", no_wrap=True)
    table.add_column("Chars", justify="right", style="magenta", no_wrap=True)
    table.add_column("Title")
    for idx, tc in rows:
        ec = extract_tool_exit_code(tc)
        dur = extract_tool_duration(tc)
        out_len = len(extract_tool_output(tc))
        table.add_row(
            str(idx),
            Text(str(tc.get("kind") or "-")),
            Text(str(tc.get("name") or "-")),
            Text(str(tc.get("status") or "-")),
            str(ec) if ec is not None else "-",
            f"{dur:.2f}s" if dur is not None else "-",
            f"{out_len:,}" if out_len > 0 else "-",
            Text(str(tc.get("title") or "-")),
        )
    return table


def _echo_raw_text(text: str) -> None:
    """Write text verbatim to stdout, without Rich markup or box borders."""
    if not text:
        return
    typer.echo(text, nl=not text.endswith("\n"))


def _print_panel_or_plain(body: str, *, title: str, border_style: str) -> None:
    """Render a titled panel for terminals, or unboxed text when piped."""
    if console.is_terminal:
        console.print(Panel(Text(body), title=title, border_style=border_style))
    else:
        console.print(Text(body), soft_wrap=True)


def _render_branched_stats(stats: dict[str, Any]) -> None:
    """Render aggregated branched-run stats as a summary plus Rich tables."""
    dur = stats.get("duration_seconds")
    dur_str = f"{dur:.2f}s" if isinstance(dur, (int, float)) else "-"
    bd = stats["estimated_tokens_breakdown"]
    console.print(
        f"[dim]Run:[/dim] {stats['run_dir']} "
        f"({len(stats['transcripts'])} transcripts across "
        f"{len(stats['branches'])} branches)\n"
        f"[bold]Turn Duration:[/bold] {dur_str} | "
        f"[bold]Tool Calls:[/bold] {stats['tool_call_count']} "
        f"([red]{stats['failed_count']} failed[/red]) | "
        f"[bold]Output:[/bold] {stats['total_output_chars']:,} chars\n"
        f"[bold]Tokens:[/bold] {stats['tokens']:,} "
        f"[dim](~{stats['estimated_tokens']:,} est.)[/dim] | "
        f"[bold]Cost:[/bold] ${stats['cost_usd']:.4f}\n"
        f"[dim]~Est. Breakdown: prompt {bd['prompt']:,} | "
        f"thought {bd['thought']:,} | "
        f"response {bd['response']:,} | "
        f"tool output {bd['tool_output']:,}[/dim]"
    )

    branch_table = Table(title="Stats by Branch")
    branch_table.add_column("Branch", style="cyan", no_wrap=True)
    branch_table.add_column("Attempts", justify="right")
    branch_table.add_column("Dur", justify="right")
    branch_table.add_column("Calls", justify="right")
    branch_table.add_column("Failed", justify="right")
    branch_table.add_column("Tokens", justify="right", style="magenta")
    branch_table.add_column("~Est. Tok", justify="right", style="dim")
    branch_table.add_column("Cost", justify="right", style="green")
    for row in stats["branches"]:
        row_dur = row["duration_seconds"]
        branch_table.add_row(
            row["branch"],
            str(len(row["attempts"])),
            f"{row_dur:.2f}s" if isinstance(row_dur, (int, float)) else "-",
            str(row["tool_call_count"]),
            str(row["failed_count"]),
            f"{row['tokens']:,}" if row["tokens"] > 0 else "-",
            f"~{row['estimated_tokens']:,}",
            f"${row['cost_usd']:.4f}",
        )
    console.print(branch_table)

    kind_table = Table(title="Tool Calls by Kind")
    kind_table.add_column("Kind", style="cyan", no_wrap=True)
    kind_table.add_column("Count", justify="right")
    kind_table.add_column("Failed", justify="right")
    kind_table.add_column("Total Dur", justify="right")
    kind_table.add_column("Max Dur", justify="right")
    kind_table.add_column("Output Chars", justify="right")
    kind_table.add_column("~Est. Tok", justify="right", style="dim")
    for row in stats["by_kind"]:
        tot_d = f"{row['total_duration_seconds']:.2f}s" if row["timed_count"] else "-"
        max_d = (
            f"{row['max_duration_seconds']:.2f}s"
            if row["max_duration_seconds"] is not None
            else "-"
        )
        kind_table.add_row(
            row["kind"],
            str(row["count"]),
            str(row["failed"]),
            tot_d,
            max_d,
            f"{row['total_output_chars']:,}",
            f"~{row['estimated_tokens']:,}",
        )
    console.print(kind_table)

    if stats["slowest_calls"]:
        slow_table = Table(title=f"Top {len(stats['slowest_calls'])} Slowest Calls")
        slow_table.add_column("Branch", style="cyan", no_wrap=True)
        slow_table.add_column("Attempt", style="dim", no_wrap=True)
        slow_table.add_column("#", justify="right", style="dim")
        slow_table.add_column("Kind", style="cyan", no_wrap=True)
        slow_table.add_column("Dur", justify="right", style="yellow")
        slow_table.add_column("Title")
        for row in stats["slowest_calls"]:
            slow_table.add_row(
                row["branch"],
                row["attempt"],
                str(row["index"]),
                row["kind"],
                f"{row['duration_seconds']:.3f}s",
                row["title"],
            )
        console.print(slow_table)

    if stats["largest_calls"]:
        big_table = Table(title=f"Top {len(stats['largest_calls'])} Largest Outputs")
        big_table.add_column("Branch", style="cyan", no_wrap=True)
        big_table.add_column("Attempt", style="dim", no_wrap=True)
        big_table.add_column("#", justify="right", style="dim")
        big_table.add_column("Kind", style="cyan", no_wrap=True)
        big_table.add_column("Chars", justify="right", style="magenta")
        big_table.add_column("~Est. Tok", justify="right", style="dim")
        big_table.add_column("Title")
        for row in stats["largest_calls"]:
            big_table.add_row(
                row["branch"],
                row["attempt"],
                str(row["index"]),
                row["kind"],
                f"{row['output_chars']:,}",
                f"~{row['output_chars'] // 4:,}",
                row["title"],
            )
        console.print(big_table)


def _inspect_other_branches(
    target: str | None,
    *,
    transcript_path: Path,
    workspace: Path,
    runs_dir: Path,
) -> list[str]:
    """Return sibling branch slugs when `inspect` implicitly defaulted to `prime`."""
    try:
        run_dir = resolve_run_dir(target, workspace=workspace, runs_dir=runs_dir)
    except FileNotFoundError:
        return []
    if run_dir is None:
        return []
    prime_dir = run_dir / "prime"
    try:
        if not transcript_path.resolve().is_relative_to(prime_dir.resolve()):
            return []
    except OSError:
        return []
    return [slug for slug in discover_run_branches(run_dir) if slug != "prime"]


def _print_transcript_header(transcript_path: Path, other_branches: list[str]) -> None:
    """Print the resolved transcript path and an optional sibling-branch hint."""
    console.print(f"[dim]Transcript:[/dim] {transcript_path}")
    if other_branches:
        branches_str = ", ".join(other_branches)
        console.print(
            f"[dim]Other branches: {branches_str} "
            "(use --branch <slug> to inspect)[/dim]"
        )


@app.command("inspect")
def inspect_cmd(
    target: Annotated[
        str | None,
        typer.Argument(
            help="Run ID (or prefix), run/attempt directory, or transcript JSON file. Defaults to the latest run.",
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    attempt: Annotated[
        int,
        typer.Option("--attempt", "-a", min=1, help="Attempt number to inspect."),
    ] = 1,
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            "-b",
            help="Branch slug to inspect in a branched run (e.g. prime).",
        ),
    ] = None,
    check: Annotated[
        str | None,
        typer.Option(
            "--check",
            help="Prompt check slug, 1-based index, or directory name to inspect.",
        ),
    ] = None,
    thoughts: Annotated[
        bool,
        typer.Option("--thoughts", "-t", help="Show agent thought text."),
    ] = False,
    calls: Annotated[
        bool,
        typer.Option("--calls", "-c", help="List tool calls."),
    ] = False,
    call_index: Annotated[
        int | None,
        typer.Option(
            "--call",
            min=0,
            help="Inspect a single tool call by index in full detail.",
        ),
    ] = None,
    response: Annotated[
        bool,
        typer.Option("--response", "-r", help="Show agent response text."),
    ] = False,
    kind: Annotated[
        str | None,
        typer.Option(
            "--kind",
            "-k",
            help="Filter tool calls by kind (e.g. execute, read, edit).",
        ),
    ] = None,
    failed: Annotated[
        bool,
        typer.Option(
            "--failed",
            help="Only show failed or non-zero-exit tool calls.",
        ),
    ] = False,
    grep: Annotated[
        str | None,
        typer.Option(
            "--grep",
            "-g",
            help="Case-insensitive regex search across thoughts, tool calls, and response.",
        ),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print the selected view as JSON."),
    ] = False,
    raw_output: Annotated[
        bool,
        typer.Option(
            "--raw",
            help="Print raw unboxed text to stdout without headers or panel borders.",
        ),
    ] = False,
) -> None:
    """Explore thoughts, tool calls, and responses from a local transcript."""
    resolved_workspace = workspace.resolve()
    runs_dir = FactoryConfig.discover(resolved_workspace).resolve_runs_dir(
        resolved_workspace
    )
    try:
        transcript_path = resolve_transcript_path(
            target,
            workspace=resolved_workspace,
            attempt=attempt,
            branch=branch,
            check=check,
            runs_dir=runs_dir,
        )
        data = load_transcript(transcript_path)
    except Exception as exc:
        console.print(f"[bold red]Inspect Error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    raw_calls = data.get("tool_calls")
    tool_calls: list[dict[str, Any]] = (
        [tc for tc in raw_calls if isinstance(tc, dict)]
        if isinstance(raw_calls, list)
        else []
    )
    thought_text = str(data.get("thought_text") or data.get("thought_preview") or "")
    response_text = str(data.get("response_text") or data.get("response_preview") or "")

    if call_index is not None:
        if call_index >= len(tool_calls):
            console.print(
                f"[bold red]Inspect Error:[/bold red] Tool call index {call_index} "
                f"out of range (0..{max(len(tool_calls) - 1, 0)})."
            )
            raise typer.Exit(code=1)
        tc = tool_calls[call_index]
        if json_output:
            typer.echo(json.dumps(tc, indent=2))
            return
        if raw_output:
            _echo_raw_text(extract_tool_output(tc))
            return
        exit_code = extract_tool_exit_code(tc)
        exit_str = f" (exit {exit_code})" if exit_code is not None else ""
        dur = extract_tool_duration(tc)
        dur_str = f" | duration: {dur:.3f}s" if dur is not None else ""
        output = extract_tool_output(tc)
        header = f"id: {tc.get('id')}\n"
        if tc.get("name"):
            header += f"name: {tc.get('name')}\n"
        header += (
            f"kind: {tc.get('kind')} | status: {tc.get('status')}{exit_str}{dur_str}"
            f" | output: {len(output):,} chars\n"
            f"title: {tc.get('title')}"
        )
        if tc.get("raw_input"):
            header += f"\nraw_input: {json.dumps(tc.get('raw_input'))}"
        body = f"{header}\n\n{output}" if output else header
        _print_panel_or_plain(
            body, title=f"Tool Call #{call_index}", border_style="cyan"
        )
        return

    other_branches = (
        _inspect_other_branches(
            target,
            transcript_path=transcript_path,
            workspace=resolved_workspace,
            runs_dir=runs_dir,
        )
        if branch is None and not json_output and not raw_output
        else []
    )

    matched_calls = filter_tool_calls(tool_calls, kind=kind, failed=failed, grep=grep)

    if grep is not None and not (thoughts or calls or response):
        thought_hits = search_text_lines(thought_text, grep) if thought_text else []
        response_hits = search_text_lines(response_text, grep) if response_text else []
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "transcript": str(transcript_path),
                        "pattern": grep,
                        "thought_matches": [
                            {"line": ln, "text": txt} for ln, txt in thought_hits
                        ],
                        "tool_call_matches": [
                            {"index": idx, **tc} for idx, tc in matched_calls
                        ],
                        "response_matches": [
                            {"line": ln, "text": txt} for ln, txt in response_hits
                        ],
                    },
                    indent=2,
                )
            )
            return
        if raw_output:
            if thought_hits:
                _echo_raw_text("\n".join(f"{ln}: {txt}" for ln, txt in thought_hits))
            if matched_calls:
                console.print(
                    _build_tool_calls_table(
                        f"Tool Calls matching /{grep}/ ({len(matched_calls)})",
                        matched_calls,
                    )
                )
            if response_hits:
                _echo_raw_text("\n".join(f"{ln}: {txt}" for ln, txt in response_hits))
            if not (thought_hits or matched_calls or response_hits):
                console.print(f"[dim]No matches for /{grep}/.[/dim]")
            return
        _print_transcript_header(transcript_path, other_branches)
        if thought_hits:
            _print_panel_or_plain(
                "\n".join(f"{ln}: {txt}" for ln, txt in thought_hits),
                title=f"Thoughts matching /{grep}/ ({len(thought_hits)})",
                border_style="magenta",
            )
        if matched_calls:
            console.print(
                _build_tool_calls_table(
                    f"Tool Calls matching /{grep}/ ({len(matched_calls)})",
                    matched_calls,
                )
            )
        if response_hits:
            _print_panel_or_plain(
                "\n".join(f"{ln}: {txt}" for ln, txt in response_hits),
                title=f"Response matching /{grep}/ ({len(response_hits)})",
                border_style="green",
            )
        if not (thought_hits or matched_calls or response_hits):
            console.print(f"[dim]No matches for /{grep}/.[/dim]")
        return

    if json_output:
        payload: dict[str, Any] = {"transcript": str(transcript_path)}
        if thoughts:
            payload["thought_text"] = thought_text
        if response:
            payload["response_text"] = response_text
        if calls or not (thoughts or response):
            payload["tool_calls"] = [{"index": idx, **tc} for idx, tc in matched_calls]
        typer.echo(json.dumps(payload, indent=2))
        return

    if raw_output and (thoughts or response):
        _echo_raw_text(
            "\n\n".join(
                part
                for part in [
                    thought_text if thoughts else "",
                    response_text if response else "",
                ]
                if part
            )
        )
        return

    _print_transcript_header(transcript_path, other_branches)

    if thoughts:
        _print_panel_or_plain(
            thought_text or "(empty)", title="Thoughts", border_style="magenta"
        )

    if response:
        _print_panel_or_plain(
            response_text or "(empty)", title="Response", border_style="green"
        )

    if calls or not (thoughts or response):
        if not matched_calls:
            console.print("[dim]No matching tool calls.[/dim]")
            return
        console.print(
            _build_tool_calls_table(
                f"Tool Calls ({len(matched_calls)}/{len(tool_calls)})",
                matched_calls,
            )
        )


@app.command("stats")
def stats_cmd(
    target: Annotated[
        str | None,
        typer.Argument(
            help="Optional run ID (or prefix), run/attempt dir, or transcript JSON file. Omit to aggregate across recent runs.",
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option("--workspace", "-w", help="Target workspace directory."),
    ] = Path("."),
    attempt: Annotated[
        int | None,
        typer.Option(
            "--attempt",
            "-a",
            min=1,
            help="Attempt number (when target is given). Omit to aggregate all attempts for a branched run.",
        ),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            "-b",
            help="Branch slug to report in a branched run (e.g. prime).",
        ),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", min=1, help="Max recent runs to aggregate."),
    ] = 20,
    top: Annotated[
        int,
        typer.Option(
            "--top", min=1, help="Number of top slowest/largest items to show."
        ),
    ] = 10,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print stats as JSON."),
    ] = False,
) -> None:
    """Analyze run durations, tool-call mix, slowest calls, and largest outputs."""
    resolved_workspace = workspace.resolve()
    runs_dir = FactoryConfig.discover(resolved_workspace).resolve_runs_dir(
        resolved_workspace
    )
    if target is None and branch is not None:
        console.print(
            "[bold red]Stats Error:[/bold red] --branch requires a target run."
        )
        raise typer.Exit(code=1)
    if target is not None:
        try:
            run_dir = resolve_run_dir(
                target, workspace=resolved_workspace, runs_dir=runs_dir
            )
            is_branched = (
                branch is None
                and run_dir is not None
                and not (run_dir / f"attempt-{attempt or 1}").is_dir()
                and bool(discover_run_branches(run_dir))
            )
            if is_branched and run_dir is not None:
                branched_stats = compute_branched_run_stats(
                    run_dir, attempt=attempt, top=top
                )
                if json_output:
                    typer.echo(json.dumps(branched_stats, indent=2))
                    return
                _render_branched_stats(branched_stats)
                return
            transcript_path = resolve_transcript_path(
                target,
                workspace=resolved_workspace,
                attempt=attempt or 1,
                branch=branch,
                runs_dir=runs_dir,
            )
            if Path(target).expanduser().is_file():
                stats = compute_transcript_stats(
                    load_transcript(transcript_path), top=top
                )
            else:
                stats = compute_attempt_stats(transcript_path, top=top)
        except Exception as exc:
            console.print(f"[bold red]Stats Error:[/bold red] {exc}")
            raise typer.Exit(code=1) from exc
        if json_output:
            typer.echo(
                json.dumps({"transcript": str(transcript_path), **stats}, indent=2)
            )
            return

        dur = stats.get("duration_seconds")
        dur_str = f"{dur:.2f}s" if isinstance(dur, (int, float)) else "-"
        bd = stats["estimated_tokens_breakdown"]
        check_count = len(stats.get("check_transcripts", []))
        check_note = f" (+{check_count} prompt check(s))" if check_count else ""
        console.print(
            f"[dim]Transcript:[/dim] {transcript_path}{check_note}\n"
            f"[bold]Turn Duration:[/bold] {dur_str} | "
            f"[bold]Tool Calls:[/bold] {stats['tool_call_count']} "
            f"([red]{stats['failed_count']} failed[/red]) | "
            f"[bold]Output:[/bold] {stats['total_output_chars']:,} chars\n"
            f"[bold]Tokens:[/bold] {stats['tokens']:,} "
            f"[dim](~{stats['estimated_tokens']:,} est.)[/dim] | "
            f"[bold]Cost:[/bold] ${stats['cost_usd']:.4f}\n"
            f"[dim]~Est. Breakdown: prompt {bd['prompt']:,} | "
            f"thought {bd['thought']:,} | "
            f"response {bd['response']:,} | "
            f"tool output {bd['tool_output']:,}[/dim]"
        )

        kind_table = Table(title="Tool Calls by Kind")
        kind_table.add_column("Kind", style="cyan", no_wrap=True)
        kind_table.add_column("Count", justify="right")
        kind_table.add_column("Failed", justify="right")
        kind_table.add_column("Total Dur", justify="right")
        kind_table.add_column("Max Dur", justify="right")
        kind_table.add_column("Output Chars", justify="right")
        kind_table.add_column("~Est. Tok", justify="right", style="dim")
        for row in stats["by_kind"]:
            tot_d = (
                f"{row['total_duration_seconds']:.2f}s" if row["timed_count"] else "-"
            )
            max_d = (
                f"{row['max_duration_seconds']:.2f}s"
                if row["max_duration_seconds"] is not None
                else "-"
            )
            kind_table.add_row(
                row["kind"],
                str(row["count"]),
                str(row["failed"]),
                tot_d,
                max_d,
                f"{row['total_output_chars']:,}",
                f"~{row['estimated_tokens']:,}",
            )
        console.print(kind_table)

        if stats["slowest_calls"]:
            slow_table = Table(title=f"Top {len(stats['slowest_calls'])} Slowest Calls")
            slow_table.add_column("#", justify="right", style="dim")
            slow_table.add_column("Kind", style="cyan", no_wrap=True)
            slow_table.add_column("Dur", justify="right", style="yellow")
            slow_table.add_column("Title")
            for row in stats["slowest_calls"]:
                slow_table.add_row(
                    str(row["index"]),
                    row["kind"],
                    f"{row['duration_seconds']:.3f}s",
                    row["title"],
                )
            console.print(slow_table)

        if stats["largest_calls"]:
            big_table = Table(
                title=f"Top {len(stats['largest_calls'])} Largest Outputs"
            )
            big_table.add_column("#", justify="right", style="dim")
            big_table.add_column("Kind", style="cyan", no_wrap=True)
            big_table.add_column("Chars", justify="right", style="magenta")
            big_table.add_column("~Est. Tok", justify="right", style="dim")
            big_table.add_column("Title")
            for row in stats["largest_calls"]:
                big_table.add_row(
                    str(row["index"]),
                    row["kind"],
                    f"{row['output_chars']:,}",
                    f"~{row['output_chars'] // 4:,}",
                    row["title"],
                )
            console.print(big_table)
        return

    agg = compute_runs_stats(
        resolved_workspace, limit=limit, top=top, runs_dir=runs_dir
    )
    if json_output:
        typer.echo(json.dumps(agg, indent=2))
        return

    if agg["total_runs"] == 0:
        console.print(f"[dim]No factory runs found under `{runs_dir}`.[/dim]")
        return

    def _tok_cell(tokens: int, est_tokens: int) -> str:
        return f"{tokens:,}" if tokens > 0 else f"~{est_tokens:,}"

    def _result_icon(succeeded: bool | None) -> str:
        if succeeded is True:
            return "[green]✓[/green]"
        if succeeded is False:
            return "[red]✗[/red]"
        return "-"

    avg_tok = _tok_cell(agg["avg_tokens_per_run"], agg["avg_estimated_tokens_per_run"])
    console.print(
        f"[bold]Runs:[/bold] {agg['total_runs']} "
        f"([green]{agg['succeeded_runs']} passed[/green], "
        f"[red]{agg['failed_runs']} failed[/red]) | "
        f"[bold]Total Dur:[/bold] {agg['total_duration_seconds']:.1f}s "
        f"(avg {agg['avg_duration_seconds']:.1f}s)\n"
        f"[bold]Tokens:[/bold] {agg['total_tokens']:,} "
        f"[dim](~{agg['total_estimated_tokens']:,} est.)[/dim] | "
        f"[bold]Avg/run:[/bold] {avg_tok} | "
        f"[bold]Telemetry:[/bold] {agg['telemetry_runs']}/{agg['total_runs']} runs | "
        f"[bold]Cost:[/bold] ${agg['total_cost_usd']:.4f}"
    )

    stage_table = Table(title="Stats by Stage")
    stage_table.add_column("Stage", style="cyan", no_wrap=True)
    stage_table.add_column("Runs", justify="right")
    stage_table.add_column("Passed", justify="right")
    stage_table.add_column("Avg Dur", justify="right")
    stage_table.add_column("Avg Attempts", justify="right")
    stage_table.add_column("Tokens", justify="right", style="magenta")
    stage_table.add_column("Avg Tok", justify="right", style="dim")
    stage_table.add_column("Cost", justify="right", style="green")
    for sb in agg["by_stage"]:
        stage_table.add_row(
            sb["stage"],
            str(sb["runs"]),
            str(sb["succeeded"]),
            f"{sb['avg_duration_seconds']:.1f}s",
            f"{sb['avg_attempts']:.2f}",
            _tok_cell(sb["total_tokens"], sb["total_estimated_tokens"]),
            _tok_cell(sb["avg_tokens"], sb["avg_estimated_tokens"]),
            f"${sb['total_cost_usd']:.4f}",
        )
    console.print(stage_table)

    if agg["skills"]:
        skills_table = Table(title="Skill Usage")
        skills_table.add_column("Skill", style="cyan", no_wrap=True)
        skills_table.add_column("Used / Offered", justify="right")
        skills_table.add_column("Rate", justify="right", style="green")
        for row in agg["skills"]:
            skills_table.add_row(
                row["skill"],
                f"{row['used_runs']} / {row['offered_runs']}",
                f"{round(row['usage_rate'] * 100)}%",
            )
        console.print(skills_table)

    if agg["slowest_runs"]:
        runs_table = Table(title=f"Top {len(agg['slowest_runs'])} Slowest Runs")
        runs_table.add_column("Run ID", style="dim")
        runs_table.add_column("Stage", style="cyan", no_wrap=True)
        runs_table.add_column("Model")
        runs_table.add_column("Dur", justify="right", style="yellow")
        runs_table.add_column("Tokens", justify="right", style="magenta")
        runs_table.add_column("Cost", justify="right", style="green")
        runs_table.add_column("Result", no_wrap=True)
        for r in agg["slowest_runs"]:
            runs_table.add_row(
                r["run_id"],
                r["stage"],
                r["model"],
                f"{r['duration_seconds']:.1f}s",
                _tok_cell(r["tokens"], r["estimated_tokens"]),
                f"${r['cost_usd']:.4f}",
                _result_icon(r["succeeded"]),
            )
        console.print(runs_table)

    if agg["top_token_runs"]:
        tok_table = Table(title=f"Top {len(agg['top_token_runs'])} Highest-Token Runs")
        tok_table.add_column("Run ID", style="dim")
        tok_table.add_column("Stage", style="cyan", no_wrap=True)
        tok_table.add_column("Model")
        tok_table.add_column("Tokens", justify="right", style="magenta")
        tok_table.add_column("~Est. Tok", justify="right", style="dim")
        tok_table.add_column("Cost", justify="right", style="green")
        tok_table.add_column("Result", no_wrap=True)
        for r in agg["top_token_runs"]:
            tok_table.add_row(
                r["run_id"],
                r["stage"],
                r["model"],
                f"{r['tokens']:,}" if r["tokens"] > 0 else "-",
                f"~{r['estimated_tokens']:,}",
                f"${r['cost_usd']:.4f}",
                _result_icon(r["succeeded"]),
            )
        console.print(tok_table)

    if agg["slowest_calls"]:
        calls_table = Table(title=f"Top {len(agg['slowest_calls'])} Slowest Tool Calls")
        calls_table.add_column("Run ID", style="dim")
        calls_table.add_column("Attempt", style="dim")
        calls_table.add_column("Kind", style="cyan", no_wrap=True)
        calls_table.add_column("Dur", justify="right", style="yellow")
        calls_table.add_column("Title")
        for c in agg["slowest_calls"]:
            calls_table.add_row(
                c["run_id"],
                c["attempt"],
                c["kind"],
                f"{c['duration_seconds']:.3f}s",
                c["title"],
            )
        console.print(calls_table)
    elif agg["largest_calls"]:
        big_table = Table(title=f"Top {len(agg['largest_calls'])} Largest Tool Outputs")
        big_table.add_column("Run ID", style="dim")
        big_table.add_column("Attempt", style="dim")
        big_table.add_column("Kind", style="cyan", no_wrap=True)
        big_table.add_column("Chars", justify="right", style="magenta")
        big_table.add_column("~Est. Tok", justify="right", style="dim")
        big_table.add_column("Title")
        for c in agg["largest_calls"]:
            big_table.add_row(
                c["run_id"],
                c["attempt"],
                c["kind"],
                f"{c['output_chars']:,}",
                f"~{c['output_chars'] // 4:,}",
                c["title"],
            )
        console.print(big_table)


@app.command("audit")
def audit_command(
    agent: Annotated[
        str | None,
        typer.Option(
            "--agent",
            "-a",
            help="ACP agent alias to audit (overrides [agent].name from config).",
        ),
    ] = None,
    agent_cmd: Annotated[
        str | None,
        typer.Option(
            "--agent-cmd",
            help="Explicit command string to spawn the ACP agent (e.g. 'copilot --acp --sandbox').",
        ),
    ] = None,
    stage: Annotated[
        str | None,
        typer.Option(
            "--stage",
            "-s",
            help="Audit a specific stage from .factory/config.toml (and scope --check-pre / --live to it).",
        ),
    ] = None,
    workspace: Annotated[
        Path,
        typer.Option(
            "--workspace",
            "-w",
            help="Workspace directory to inspect and run probes in.",
        ),
    ] = Path("."),
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to .factory/config.toml (auto-discovered in workspace if omitted).",
        ),
    ] = None,
    factory: Annotated[
        str | None,
        typer.Option(
            "--factory",
            help=(
                "Named factory manifest to audit (mutually exclusive with --config; "
                "falls back to FACTORY_NAME)."
            ),
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Named config profile to overlay onto the base config before auditing.",
        ),
    ] = None,
    check_pre: Annotated[
        bool,
        typer.Option(
            "--check-pre",
            help="Execute configured [stages.*].pre commands inside build_workspace_env (0 tokens).",
        ),
    ] = False,
    check_shell: Annotated[
        bool,
        typer.Option(
            "--check-shell",
            help="Execute standalone deterministic shell [checks.*] (e.g. lint/test, skipping $FACTORY_RESPONSE_FILE validators) inside build_workspace_env (0 tokens).",
        ),
    ] = False,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Run opt-in single-turn live probes (Phases 2-3 guardrails & read-only matrix).",
        ),
    ] = False,
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            min=1,
            help="Per-step timeout in seconds.",
        ),
    ] = 60,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit machine-readable JSON audit report to stdout.",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Stream raw ACP JSON-RPC frames to the terminal.",
        ),
    ] = False,
    sandbox_backend: _SandboxBackendOption = None,
    sandbox_image: _SandboxImageOption = None,
    sandbox_ro_paths: _SandboxRoOption = None,
    sandbox_rw_paths: _SandboxRwOption = None,
) -> None:
    """Audit ACP agent capabilities, config/stage wiring, env isolation, and guardrails."""
    try:
        stdout_guard = (
            contextlib.redirect_stdout(sys.stderr)
            if as_json
            else contextlib.nullcontext()
        )
        with stdout_guard:
            report = asyncio.run(
                run_audit(
                    workspace=workspace,
                    config_path=config,
                    factory=factory,
                    profile=profile,
                    agent_override=agent,
                    agent_cmd_override=agent_cmd,
                    target_stage=stage,
                    check_pre=check_pre,
                    check_shell=check_shell,
                    live=live,
                    timeout=timeout,
                    verbose=verbose,
                    sandbox_backend=sandbox_backend,
                    sandbox_image=sandbox_image,
                    sandbox_ro_paths=sandbox_ro_paths,
                    sandbox_rw_paths=sandbox_rw_paths,
                )
            )
    except Exception as exc:
        console.print(f"[bold red]Audit error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2))
    else:
        render_audit_report(report, out=console)

    if report.has_failures:
        raise typer.Exit(code=1)


@app.command("schema")
def schema_cmd(
    target: Annotated[
        SchemaTarget,
        typer.Option(
            "--target",
            help="Schema target: 'config' for FactoryConfig or 'profile' for ProfileConfig.",
        ),
    ] = "config",
    fmt: Annotated[
        SchemaFormat,
        typer.Option(
            "--format",
            help="Output format: 'yaml' (default) or 'json'.",
        ),
    ] = "yaml",
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write the schema to this file instead of stdout (creates parent directories).",
        ),
    ] = None,
) -> None:
    """Export the configuration or profile JSON Schema (YAML or JSON)."""
    rendered = render_schema(target, fmt)
    if output is None:
        _echo_raw_text(rendered)
        return
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        typer.echo(f"Schema Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def main() -> None:
    """Entrypoint for the `acp-factory` CLI."""
    app()


if __name__ == "__main__":
    main()
