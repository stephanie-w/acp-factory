"""Top-level factory run orchestration and its outcome type."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..acp.client import FactoryACPClient
from ..acp.events import UsageTotals
from ..acp.permissions import PermissionEvent, format_permission_denial_diagnostic
from ..acp.spawn import ProcessSpawner
from ..config import (
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    ContextCommandConfig,
    FactoryConfig,
    StageBranchConfig,
    validate_base_branch,
)
from ..github import DryRunPlan
from ..resources import get_bundled_resources_dir
from ..task import format_dirty_files_block
from ..ui.display import FactoryDisplay
from ..verdict import BranchReport, StageVerdict, aggregate_branch_responses
from .artifacts import (
    BranchRunOutcome,
    PrimeArtifacts,
    RunArtifactStore,
    RunMetadata,
    _sum_check_usage,
    detect_used_skills,
)
from .checks import CheckResult, run_checks_sequential, run_shell_command
from .prompts import (
    EMPTY_OUTPUT_FAILURE_REASON,
    build_initial_prompt,
    build_retry_prompt,
    check_turn_cap,
    check_usage_cap,
)
from .redact import redact_secrets
from .worktree import (
    WorktreeError,
    WorktreeManager,
    get_head_sha,
    is_worktree_clean,
    list_dirty_worktree_files,
    resolve_base_branch,
    resolve_base_ref,
)

logger = logging.getLogger(__name__)


@dataclass
class FactoryRunOutcome:
    """Final result of an acp-factory orchestration run."""

    succeeded: bool
    exit_code: int
    attempts_used: int
    total_duration_seconds: float
    last_response_text: str = ""
    run_dir: Path | None = None
    check_history: list[list[CheckResult]] = field(default_factory=list)
    preserved_worktree: Path | None = None
    failure_reason: str | None = None
    stage_verdict: StageVerdict | None = None
    dry_run_plan: DryRunPlan | None = None
    usage: UsageTotals = field(default_factory=UsageTotals)
    run_usage: UsageTotals = field(default_factory=UsageTotals)
    budget_breached: bool = False
    report_path: Path | None = None
    build_notes_path: Path | None = None
    branch_outcomes: list[BranchRunOutcome] = field(default_factory=list)
    permission_denial: PermissionEvent | None = None


@dataclass
class _SessionLoopOutcome:
    """Result of one ACP session and its isolated attempt/check loop."""

    succeeded: bool = False
    attempts_used: int = 0
    last_response_text: str = ""
    check_history: list[list[CheckResult]] = field(default_factory=list)
    failure_reason: str | None = None
    budget_breached: bool = False
    usage: UsageTotals = field(default_factory=UsageTotals)
    turns_used: int = 0
    session_id: str | None = None
    session_title: str | None = None
    turn_transcripts: list[str] = field(default_factory=list)
    turn_summaries: list[dict[str, Any]] = field(default_factory=list)
    turn_condensed: list[dict[str, Any]] = field(default_factory=list)
    discovered_skills: list[str] = field(default_factory=list)
    used_skills: list[str] = field(default_factory=list)
    forked: bool = False
    permission_denial: PermissionEvent | None = None


def _context_tag(issue_number: int | None, stage: str | None) -> str:
    """Build the display context label shared by attempt banners and logs."""
    if issue_number is not None and stage:
        return f"#{issue_number} · {stage}"
    if stage:
        return stage
    if issue_number is not None:
        return f"#{issue_number}"
    return ""


def _format_session_title(
    *,
    issue_number: int | None = None,
    stage: str | None = None,
    branch: str | None = None,
    stage_branch: str | None = None,
) -> str | None:
    """Build a concise, human-readable ACP session title.

    Issue context wins over branch context so titles stay stable when a
    worktree branch mirrors the issue. Configured stage branches append their
    name in parentheses to distinguish sibling sessions.
    """
    stage_text = stage.strip() if stage and stage.strip() else None
    branch_text = branch.strip() if branch and branch.strip() else None
    stage_branch_text = (
        stage_branch.strip() if stage_branch and stage_branch.strip() else None
    )

    if issue_number is not None and stage_text:
        base: str | None = f"issue-#{issue_number}: {stage_text}"
    elif issue_number is not None:
        base = f"issue-#{issue_number}"
    elif branch_text and stage_text:
        base = f"{stage_text}: {branch_text}"
    elif branch_text:
        base = branch_text
    elif stage_text:
        base = stage_text
    else:
        base = None

    if stage_branch_text is None:
        return base
    if base is None:
        return stage_branch_text
    return f"{base} ({stage_branch_text})"


def _clean_session_id(value: str | None) -> str | None:
    """Return a usable session ID, treating blank IDs as absent."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _task_context_text(task: str) -> str:
    """Return the `## Task Context` section of `task`, or the whole task when absent."""
    match = re.search(r"(?m)^##\s+Task Context\b", task)
    if match is None:
        return task.strip()
    return task[match.start() :].strip()


def _branch_task_resolver(
    branch: StageBranchConfig, base_task: str
) -> Callable[[bool], str]:
    """Return the branch prompt for a forked or fresh session.

    A forked branch inherits the prime session's task context, while a fresh
    session must receive that context explicitly.
    """
    if branch.prompt is None:
        return lambda _forked: base_task

    prompt = branch.prompt.strip()
    if "## Task Context" in prompt:
        return lambda _forked: prompt

    context = _task_context_text(base_task)

    def resolve(forked: bool) -> str:
        if forked or not context:
            return prompt
        return f"{prompt}\n\n{context}"

    return resolve


def _branch_agent_config(
    config: FactoryConfig, branch: StageBranchConfig
) -> AgentConfig:
    """Apply branch agent overrides without inheriting another binary's command."""
    name = branch.agent or config.agent.name
    return config.agent.model_copy(
        update={
            "name": name,
            "command": None if name != config.agent.name else config.agent.command,
            "model": (branch.model if branch.model is not None else config.agent.model),
            "thought_level": (
                branch.thought_level
                if branch.thought_level is not None
                else config.agent.thought_level
            ),
            "timeout": (
                branch.timeout if branch.timeout is not None else config.agent.timeout
            ),
            "persona": (
                branch.persona if branch.persona is not None else config.agent.persona
            ),
            "skills": list(branch.skills) or list(config.agent.skills),
            "instructions": list(
                dict.fromkeys(
                    [
                        *config.instructions,
                        *config.agent.instructions,
                        *branch.instructions,
                    ]
                )
            ),
        }
    )


def _branch_checks(branch: StageBranchConfig) -> list[CheckConfig]:
    """Normalize branch checks, accepting unresolved shell-command shorthand."""
    return [
        item if isinstance(item, CheckConfig) else CheckConfig(name=item, cmd=item)
        for item in branch.checks
    ]


class _RunBudgetCoordinator:
    """Coordinate shared run usage and turn accounting across branch sessions.

    Synchronous methods rely on asyncio's single-threaded cooperative scheduling:
    no method awaits between reading and mutating shared state, so each call is
    atomic with respect to other branch tasks.
    """

    def __init__(
        self,
        budget: BudgetConfig,
        run_usage: UsageTotals,
        cumulative_usage: UsageTotals,
        *,
        turns_reserved: int = 0,
    ) -> None:
        self._budget = budget
        self._run_usage = run_usage
        self._cumulative_usage = cumulative_usage
        self.turns_reserved = turns_reserved
        self.in_flight_usage: dict[int, tuple[int, float]] = {}
        self.breach_reason: str | None = None
        self._next_turn_token = 0

    def trip_breach(self, reason: str | None) -> None:
        """Record the first run-level breach so sibling failures keep the root cause."""
        if reason is not None and self.breach_reason is None:
            self.breach_reason = reason

    def check_turn_breach(self) -> str | None:
        """Return a turn-cap breach without reserving another turn."""
        if self.breach_reason is not None:
            return self.breach_reason
        breach = check_turn_cap(self.turns_reserved, self._budget)
        self.trip_breach(breach)
        return breach

    def reserve_turn(self) -> str | None:
        """Atomically reserve one turn, returning a breach reason when capped."""
        breach = self.check_turn_breach()
        if breach is not None:
            return breach
        self.turns_reserved += 1
        return None

    def begin_turn(self) -> int:
        """Register an in-flight turn and return its unique usage token."""
        token = self._next_turn_token
        self._next_turn_token += 1
        self.in_flight_usage[token] = (0, 0.0)
        return token

    def check_mid_turn(
        self, token: int, turn_tokens: int, turn_cost_usd: float
    ) -> str | None:
        """Evaluate a live turn against completed plus other in-flight usage."""
        if self.breach_reason is not None:
            return self.breach_reason
        self.in_flight_usage[token] = (turn_tokens, turn_cost_usd)
        total_tokens = self._run_usage.tokens + sum(
            tokens for tokens, _ in self.in_flight_usage.values()
        )
        total_cost = self._run_usage.cost_usd + sum(
            cost for _, cost in self.in_flight_usage.values()
        )
        breach = check_usage_cap(total_tokens, total_cost, self._budget)
        self.trip_breach(breach)
        return breach

    def end_turn(self, token: int) -> None:
        """Drop an in-flight turn so cancelled or failed turns cannot leak usage."""
        self.in_flight_usage.pop(token, None)

    def record_turn(
        self,
        *,
        tokens: int,
        cost_usd: float,
        turn_breach: str | None = None,
    ) -> str | None:
        """Fold a completed turn into both usage totals and return any breach."""
        for totals in (self._run_usage, self._cumulative_usage):
            totals.turns += 1
            totals.tokens += tokens
            totals.cost_usd += cost_usd
        breach = turn_breach or check_usage_cap(
            self._run_usage.tokens, self._run_usage.cost_usd, self._budget
        )
        self.trip_breach(breach)
        return self.breach_reason


async def _run_session_loop(
    *,
    config: FactoryConfig,
    agent_config: AgentConfig,
    task: str | Callable[[bool], str],
    checks: list[CheckConfig],
    active_cwd: Path,
    ui: FactoryDisplay,
    run_id: str,
    run_usage: UsageTotals,
    cumulative_usage: UsageTotals,
    turns_used: int,
    context_tag: str,
    session_title: str | None = None,
    verbose: bool = False,
    max_attempts: int | None = None,
    fork_from: str | None = None,
    read_only: bool | None = None,
    check_env_extra: dict[str, str] | None = None,
    spill_dir: Path | None = None,
    spawner: ProcessSpawner | None = None,
    export_transcript: Path | None = None,
    exit_stack: contextlib.AsyncExitStack | None = None,
    require_clean_worktree_after: bool = False,
    budget_coordinator: _RunBudgetCoordinator | None = None,
    base_branch: str | None = None,
    base_ref: str | None = None,
    stop_on_denial: bool = False,
    strict_denials: bool = False,
    prime: bool = False,
    outcome: _SessionLoopOutcome | None = None,
    pre_injected_context: str | None = None,
) -> _SessionLoopOutcome:
    """Run one ACP session through its isolated attempt/check loop.

    Args:
        exit_stack: Stack that owns the client teardown. Callers pass one to
            defer cleanup past this loop (e.g. keeping the prime session alive
            while branches fork from it); None tears down when the loop returns.
        require_clean_worktree_after: When True, a successful attempt whose
            configured checks pass is still failed if the working tree is dirty,
            feeding a synthetic `clean-worktree` check into the retry loop.
        outcome: Optional caller-owned outcome container populated in place so
            partial transcripts and metrics remain available if the loop unwinds
            via `KeyboardInterrupt` or `asyncio.CancelledError`.
    """
    if outcome is None:
        outcome = _SessionLoopOutcome(turns_used=turns_used)
    else:
        outcome.turns_used = turns_used
    resolved_res_dirs = config.resolved_resource_dirs
    resolved_res_dir = resolved_res_dirs[0] if resolved_res_dirs else None
    effective_discover = (
        agent_config.discover_apm_resources
        if agent_config.discover_apm_resources is not None
        else config.discover_apm_resources
    )
    merged_instructions = list(
        dict.fromkeys([*config.instructions, *agent_config.instructions])
    )
    effective_read_only = agent_config.read_only if read_only is None else read_only
    effective_max_attempts = (
        config.retry.max_attempts if max_attempts is None else max_attempts
    )
    is_retro = config.active_stage == "retro"

    session_env = dict(config.env)
    if base_branch and base_branch.strip():
        session_env["FACTORY_BASE_BRANCH"] = base_branch.strip()
    if base_ref and base_ref.strip():
        session_env["FACTORY_BASE_REF"] = base_ref.strip()

    try:
        async with contextlib.AsyncExitStack() as local_stack:
            stage_caps = (
                config.stage_capabilities(config.active_stage)
                if config.active_stage
                else None
            )
            deny_writes = bool(stage_caps and stage_caps.require_clean_worktree)
            client_stack = exit_stack if exit_stack is not None else local_stack
            acp_client = await client_stack.enter_async_context(
                FactoryACPClient(
                    workspace=active_cwd,
                    agent_config=agent_config,
                    config_dir=config.config_dir,
                    resource_dirs=resolved_res_dirs,
                    instructions=merged_instructions,
                    discover_apm_resources=effective_discover,
                    guardrails=config.guardrails,
                    session_title=session_title,
                    runs_dir=config.resolve_runs_dir(active_cwd),
                    deny_runs=bool(config.active_stage and not is_retro),
                    allow_runs=is_retro,
                    deny_writes=deny_writes,
                    verbose=verbose,
                    silent=ui.quiet,
                    extra_env=session_env or None,
                    strip_env=config.strip_env or None,
                    keep_env=config.keep_env or None,
                    thought_max_chars=config.thought_max_chars,
                    fork_from=fork_from,
                    read_only=effective_read_only,
                    spawner=spawner,
                    stop_on_denial=stop_on_denial,
                    strict_denials=strict_denials,
                )
            )
            outcome.session_id = _clean_session_id(
                getattr(acp_client, "session_id", None)
            )
            outcome.forked = bool(getattr(acp_client, "forked", False))
            forked = outcome.forked
            if isinstance(task, str):
                session_task = task
            else:
                session_task = task(forked)
            report_only = effective_read_only or (
                stage_caps is not None
                and (stage_caps.require_clean_worktree or not stage_caps.worktree)
            )
            prompt = build_initial_prompt(
                session_task,
                checks,
                read_only=effective_read_only,
                report_only=report_only,
                prime=prime,
                workspace=active_cwd,
                pre_injected_context=None if forked else pre_injected_context,
            )

            try:
                for attempt in range(1, effective_max_attempts + 1):
                    # Pre-turn budget check: halt before dispatching another turn once the
                    # run's agent turn cap has been reached (no further agent turns run).
                    if budget_coordinator is not None:
                        turn_breach = budget_coordinator.reserve_turn()
                        if turn_breach is None:
                            outcome.turns_used = budget_coordinator.turns_reserved
                    else:
                        turn_breach = check_turn_cap(outcome.turns_used, config.budget)
                    if turn_breach is not None:
                        outcome.failure_reason = turn_breach
                        outcome.budget_breached = True
                        break

                    outcome.attempts_used = attempt
                    ui.show_attempt_banner(
                        attempt, effective_max_attempts, context=context_tag
                    )

                    budget_check: Callable[[int, float], str | None] | None = None
                    in_flight_token: int | None = None
                    if budget_coordinator is not None:
                        in_flight_token = budget_coordinator.begin_turn()
                        token = in_flight_token
                        coordinator = budget_coordinator

                        def _coordinated_budget_check(
                            turn_tokens: int,
                            turn_cost_usd: float,
                            *,
                            _token: int = token,
                            _coordinator: _RunBudgetCoordinator = coordinator,
                        ) -> str | None:
                            return _coordinator.check_mid_turn(
                                _token, turn_tokens, turn_cost_usd
                            )

                        budget_check = _coordinated_budget_check
                    elif (
                        config.budget.max_tokens_per_run is not None
                        or config.budget.max_cost_usd is not None
                    ):
                        base_tokens = run_usage.tokens
                        base_cost_usd = run_usage.cost_usd

                        def _mid_turn_budget_check(
                            turn_tokens: int,
                            turn_cost_usd: float,
                            *,
                            _base_tokens: int = base_tokens,
                            _base_cost_usd: float = base_cost_usd,
                        ) -> str | None:
                            return check_usage_cap(
                                _base_tokens + turn_tokens,
                                _base_cost_usd + turn_cost_usd,
                                config.budget,
                            )

                        budget_check = _mid_turn_budget_check

                    try:
                        with ui.agent_turn_status(enabled=not verbose):
                            if budget_check is None:
                                turn_res = await acp_client.send_prompt(
                                    prompt, timeout=agent_config.timeout
                                )
                            else:
                                turn_res = await acp_client.send_prompt(
                                    prompt,
                                    timeout=agent_config.timeout,
                                    budget_check=budget_check,
                                )
                    finally:
                        if (
                            budget_coordinator is not None
                            and in_flight_token is not None
                        ):
                            budget_coordinator.end_turn(in_flight_token)
                    outcome.last_response_text = turn_res.summary.response_text
                    if ui.quiet and outcome.last_response_text.strip():
                        ui.show_response_preview(outcome.last_response_text)

                    # Post-turn accumulation: fold this turn's usage into both the
                    # per-session totals and the shared run/issue totals used for
                    # budget enforcement.
                    outcome.usage.turns += 1
                    outcome.usage.tokens += turn_res.summary.tokens
                    outcome.usage.cost_usd += turn_res.summary.cost_usd
                    if budget_coordinator is not None:
                        usage_breach = budget_coordinator.record_turn(
                            tokens=turn_res.summary.tokens,
                            cost_usd=turn_res.summary.cost_usd,
                            turn_breach=getattr(turn_res, "budget_breach", None),
                        )
                    else:
                        outcome.turns_used += 1
                        run_usage.turns += 1
                        run_usage.tokens += turn_res.summary.tokens
                        run_usage.cost_usd += turn_res.summary.cost_usd
                        cumulative_usage.turns += 1
                        cumulative_usage.tokens += turn_res.summary.tokens
                        cumulative_usage.cost_usd += turn_res.summary.cost_usd

                        usage_breach = getattr(
                            turn_res, "budget_breach", None
                        ) or check_usage_cap(
                            run_usage.tokens, run_usage.cost_usd, config.budget
                        )

                    denied_event = getattr(turn_res, "permission_denial", None)
                    if denied_event is not None:
                        # A denial is a hard diagnostic stop: skip validation and
                        # every remaining retry attempt so quota is not burned on
                        # alternative commands the agent cannot run.
                        outcome.permission_denial = denied_event
                        outcome.failure_reason = format_permission_denial_diagnostic(
                            denied_event,
                            agent=agent_config.name,
                            read_only=effective_read_only,
                            guardrails_enabled=config.guardrails.enabled,
                            stage=config.active_stage,
                        )
                        outcome.succeeded = False
                        break

                    if usage_breach is not None:
                        outcome.failure_reason = usage_breach
                        outcome.budget_breached = True
                        break

                    if not checks:
                        if not outcome.last_response_text.strip():
                            outcome.failure_reason = EMPTY_OUTPUT_FAILURE_REASON
                            logger.error(outcome.failure_reason)
                            break
                        if not require_clean_worktree_after:
                            outcome.succeeded = True
                            break

                    if checks:
                        ui.show_phase_banner(
                            f"Validation Checks (Attempt {attempt}/{effective_max_attempts})",
                            style="cyan",
                        )
                        with tempfile.TemporaryDirectory(
                            prefix=f"acp-factory-{run_id}-attempt-{attempt}-"
                        ) as resp_tmp_dir:
                            resp_file = Path(resp_tmp_dir) / "response.md"
                            resp_file.write_text(
                                outcome.last_response_text, encoding="utf-8"
                            )
                            check_env = dict(config.env)
                            check_env.update(check_env_extra or {})
                            check_env.update(
                                {
                                    "FACTORY_RUN_ID": run_id,
                                    "FACTORY_RESPONSE_FILE": str(resp_file),
                                }
                            )
                            if config.active_stage:
                                check_env["FACTORY_STAGE"] = config.active_stage
                            if base_branch and base_branch.strip():
                                check_env["FACTORY_BASE_BRANCH"] = base_branch.strip()
                            if base_ref and base_ref.strip():
                                check_env["FACTORY_BASE_REF"] = base_ref.strip()
                            if resolved_res_dir is not None:
                                skills_dir = (
                                    resolved_res_dir / "skills"
                                    if (resolved_res_dir / "skills").is_dir()
                                    else resolved_res_dir
                                )
                                check_env["FACTORY_SKILLS_DIR"] = str(
                                    skills_dir.resolve()
                                )
                            check_env["FACTORY_BUNDLED_SKILLS_DIR"] = str(
                                (get_bundled_resources_dir() / "skills").resolve()
                            )

                            all_passed, results = await run_checks_sequential(
                                checks,
                                active_cwd,
                                acp_client=acp_client,
                                config_dir=config.config_dir,
                                resources_dir=resolved_res_dir,
                                resource_dirs=resolved_res_dirs,
                                discover_apm_resources=effective_discover,
                                max_output_lines=config.retry.max_output_lines,
                                spill_dir=spill_dir,
                                on_check_complete=ui.show_check_result,
                                extra_env=check_env,
                                strip_env=config.strip_env or None,
                                keep_env=config.keep_env or None,
                            )
                    else:
                        all_passed, results = True, []

                    if all_passed and require_clean_worktree_after:
                        if not await is_worktree_clean(active_cwd):
                            dirty_files = await list_dirty_worktree_files(active_cwd)
                            output = (
                                "Working tree is dirty after the builder stage. "
                                "Commit or clean these uncommitted changes before "
                                "exiting:\n\n"
                                f"{format_dirty_files_block(dirty_files)}"
                            )
                            clean_result = CheckResult(
                                name="clean-worktree",
                                check_type="cmd",
                                command_or_prompt="git status --porcelain",
                                passed=False,
                                exit_code=1,
                                raw_output=output,
                                truncated_output=output,
                                duration_seconds=0.0,
                                status="retry",
                            )
                            ui.show_check_result(clean_result)
                            results.append(clean_result)
                            all_passed = False

                    if results:
                        outcome.check_history.append(results)

                    if all_passed:
                        outcome.succeeded = True
                        break

                    failed = results[-1]
                    if failed.status == "stop":
                        outcome.failure_reason = (
                            f"Check '{failed.name}' returned unrecoverable STOP status "
                            f"(exit {failed.exit_code}) on attempt {attempt}"
                        )
                        break

                    outcome.failure_reason = (
                        f"Check '{failed.name}' failed on attempt {attempt}"
                    )
                    if attempt < effective_max_attempts:
                        prompt = build_retry_prompt(
                            session_task,
                            attempt=attempt + 1,
                            max_attempts=effective_max_attempts,
                            check_results=results,
                            captured_response=outcome.last_response_text,
                        )

                # Resolve the title before the client context closes and the
                # agent shuts down; agents may finalize session titles after
                # the last turn.
                title_getter = getattr(acp_client, "get_session_title", None)
                if callable(title_getter):
                    outcome.session_title = await title_getter()
            finally:
                tracker_history = acp_client.tracker.history
                # Fold any interrupted/cancelled turn finalized by send_prompt
                # whose usage was not yet accounted for in the normal post-turn path.
                if len(tracker_history) > outcome.usage.turns:
                    for uncounted in tracker_history[outcome.usage.turns :]:
                        outcome.usage.turns += 1
                        outcome.usage.tokens += uncounted.tokens
                        outcome.usage.cost_usd += uncounted.cost_usd
                        if budget_coordinator is not None:
                            budget_coordinator.record_turn(
                                tokens=uncounted.tokens,
                                cost_usd=uncounted.cost_usd,
                            )
                        else:
                            outcome.turns_used += 1
                            run_usage.turns += 1
                            run_usage.tokens += uncounted.tokens
                            run_usage.cost_usd += uncounted.cost_usd
                            cumulative_usage.turns += 1
                            cumulative_usage.tokens += uncounted.tokens
                            cumulative_usage.cost_usd += uncounted.cost_usd
                if not outcome.last_response_text and tracker_history:
                    outcome.last_response_text = tracker_history[-1].response_text
                outcome.turn_transcripts = [
                    turn.transcript_markdown for turn in tracker_history
                ]
                outcome.turn_summaries = [turn.to_dict() for turn in tracker_history]
                outcome.turn_condensed = [
                    turn.to_condensed_dict() for turn in tracker_history
                ]
                discovered_paths = list(
                    getattr(acp_client, "discovered_skill_paths", ())
                )
                explicit_paths = list(getattr(acp_client, "explicit_skill_paths", ()))
                outcome.discovered_skills = sorted(
                    {path.parent.name for path in discovered_paths if path.parent.name}
                )
                outcome.used_skills = detect_used_skills(
                    [*explicit_paths, *discovered_paths],
                    outcome.turn_summaries,
                    workspace=active_cwd,
                )
            if export_transcript and outcome.turn_transcripts:
                export_path = export_transcript.resolve()
                export_path.parent.mkdir(parents=True, exist_ok=True)
                sections = [
                    f"# Factory Run Transcript (Attempt {i})\n\n{md}"
                    for i, md in enumerate(outcome.turn_transcripts, start=1)
                ]
                export_path.write_text(
                    redact_secrets("\n\n---\n\n".join(sections)), encoding="utf-8"
                )
    except TimeoutError as exc:
        outcome.failure_reason = (
            f"ACP agent turn timed out after {agent_config.timeout}s ({exc})"
        )
    except Exception as exc:
        outcome.failure_reason = f"Unhandled error: {exc}"

    return outcome


async def _capture_head_sha(cwd: Path) -> str | None:
    """Return `HEAD` for `cwd`, or None when the directory is not a usable repo."""
    try:
        return await get_head_sha(cwd)
    except WorktreeError as exc:
        logger.debug("Could not capture HEAD SHA for run artifacts: %s", exc)
        return None


@dataclass(frozen=True)
class _BranchExecutionResult:
    """One branch session's outcome plus the run counters it advanced."""

    outcome: BranchRunOutcome
    turns_used: int
    budget_breached: bool
    permission_denial: PermissionEvent | None = None


async def _execute_branch(
    *,
    config: FactoryConfig,
    branch: StageBranchConfig,
    active_cwd: Path,
    ui: FactoryDisplay,
    run_id: str,
    run_usage: UsageTotals,
    cumulative_usage: UsageTotals,
    turns_used: int,
    context_tag: str,
    base_session_id: str | None,
    verbose: bool,
    spill_dir: Path | None,
    spawner: ProcessSpawner | None,
    require_clean_worktree_after: bool,
    session_title: str | None = None,
    budget_coordinator: _RunBudgetCoordinator | None = None,
    base_branch: str | None = None,
    base_ref: str | None = None,
    stop_on_denial: bool = False,
    strict_denials: bool = False,
    on_partial: Callable[[BranchRunOutcome], None] | None = None,
    pre_injected_context: str | None = None,
) -> _BranchExecutionResult:
    """Execute one configured branch session and project its run outcome.

    Resolves the branch agent (suppressing the prime fork when the agent is
    overridden), runs the branch session against the shared worktree, and maps
    the session result onto a `BranchRunOutcome` without mutating run state.
    """
    branch_agent = _branch_agent_config(config, branch)
    agent_overridden = branch_agent.name != config.agent.name
    requested_fork_from = (
        base_session_id
        if base_session_id is not None and not agent_overridden
        else None
    )
    if agent_overridden and base_session_id is not None:
        logger.warning(
            "Branch '%s' overrides the agent to '%s'; starting a "
            "fresh session instead of forking '%s'.",
            branch.name,
            branch_agent.name,
            base_session_id,
        )

    branch_context = f"{context_tag} · {branch.name}" if context_tag else branch.name
    branch_session = _SessionLoopOutcome(turns_used=turns_used)

    def _project_branch_outcome() -> BranchRunOutcome:
        return BranchRunOutcome(
            name=branch.name,
            agent=branch_agent.name,
            succeeded=branch_session.succeeded,
            attempts_used=branch_session.attempts_used,
            title=branch.title,
            last_response_text=branch_session.last_response_text,
            session_id=branch_session.session_id,
            parent_session_id=base_session_id if branch_session.forked else None,
            forked=branch_session.forked,
            failure_reason=branch_session.failure_reason,
            turn_transcripts=branch_session.turn_transcripts,
            turn_summaries=branch_session.turn_summaries,
            turn_condensed=branch_session.turn_condensed,
            check_history=branch_session.check_history,
            usage=branch_session.usage,
            discovered_skills=branch_session.discovered_skills,
            used_skills=branch_session.used_skills,
        )

    try:
        branch_session = await _run_session_loop(
            config=config,
            agent_config=branch_agent,
            task=_branch_task_resolver(branch, config.task),
            checks=_branch_checks(branch),
            active_cwd=active_cwd,
            ui=ui,
            run_id=run_id,
            run_usage=run_usage,
            cumulative_usage=cumulative_usage,
            turns_used=turns_used,
            context_tag=branch_context,
            session_title=session_title,
            verbose=verbose,
            fork_from=requested_fork_from,
            read_only=branch_agent.read_only,
            check_env_extra={"FACTORY_BRANCH": branch.name},
            spill_dir=spill_dir,
            spawner=spawner,
            require_clean_worktree_after=require_clean_worktree_after,
            budget_coordinator=budget_coordinator,
            base_branch=base_branch,
            base_ref=base_ref,
            stop_on_denial=stop_on_denial,
            strict_denials=strict_denials,
            outcome=branch_session,
            pre_injected_context=pre_injected_context,
        )
    except (asyncio.CancelledError, KeyboardInterrupt) as exc:
        branch_session.succeeded = False
        branch_session.failure_reason = (
            branch_session.failure_reason or f"Run interrupted ({type(exc).__name__})"
        )
        if on_partial is not None and (
            branch_session.attempts_used > 0 or branch_session.turn_transcripts
        ):
            on_partial(_project_branch_outcome())
        raise

    outcome = _project_branch_outcome()
    return _BranchExecutionResult(
        outcome=outcome,
        turns_used=branch_session.turns_used,
        budget_breached=branch_session.budget_breached,
        permission_denial=branch_session.permission_denial,
    )


def _assemble_branch_results(
    slots: Sequence[BranchRunOutcome | None],
) -> tuple[list[BranchRunOutcome], list[list[CheckResult]]]:
    """Compact indexed branch slots into declared-order outcomes and check history.

    Slots are indexed by declared `config.branches` position, so execution order
    cannot reorder outputs. `None` slots (branches skipped by an early
    budget-breach break) are omitted.
    """
    branch_outcomes: list[BranchRunOutcome] = []
    check_history: list[list[CheckResult]] = []
    for slot in slots:
        if slot is None:
            continue
        branch_outcomes.append(slot)
        check_history.extend(slot.check_history)
    return branch_outcomes, check_history


def _resolve_branch_concurrency(config: FactoryConfig) -> int:
    """Return a safe branch concurrency, falling back for mutating stages.

    Config validation rejects concurrent branches unless the resolved agent is
    read-only or the active stage enforces ``require_clean_worktree`` (per
    ADR-0002, clean-worktree stages pair ``--deny-writes`` for ACP file-write
    kinds with post-run clean-worktree/HEAD integrity checks rather than a
    userspace shell allowlist). This re-checks every resolved branch as defense
    in depth against validation bypass (mutation or ``model_construct``).
    """
    requested = config.branch_concurrency
    if requested <= 1:
        return 1
    if config.stage_capabilities(config.active_stage).require_clean_worktree:
        return requested
    writable = [
        branch.name
        for branch in config.branches
        if not _branch_agent_config(config, branch).read_only
    ]
    if writable:
        logger.warning(
            "branch_concurrency=%d requires read-only branch agents or "
            "require_clean_worktree=True; writable branch(es) %s detected, "
            "falling back to sequential execution.",
            requested,
            ", ".join(writable),
        )
        return 1
    return requested


_DEFAULT_CONTEXT_MAX_CHARS = 16_000
_DEFAULT_CONTEXT_CMD_TIMEOUT = 30


async def _collect_context_commands(
    commands: Sequence[str | ContextCommandConfig],
    cwd: Path,
    *,
    max_total_chars: int = _DEFAULT_CONTEXT_MAX_CHARS,
    timeout: int = _DEFAULT_CONTEXT_CMD_TIMEOUT,
    extra_env: dict[str, str] | None = None,
    strip_env: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_env: list[str] | set[str] | tuple[str, ...] | None = None,
) -> str | None:
    """Run ``context_commands`` and return strictly bounded stdout for Turn 1 injection."""
    sections: list[str] = []
    remaining = max_total_chars
    trunc_marker = "\n... [truncated]"
    for entry in commands:
        if isinstance(entry, ContextCommandConfig):
            cmd = entry.cmd
            heading = (
                f"## {entry.name.strip()}"
                if entry.name and entry.name.strip()
                else f"## Context: `{cmd}`"
            )
            desc = (
                f"{entry.description.strip()}\n"
                if entry.description and entry.description.strip()
                else ""
            )
        else:
            cmd = entry
            heading = f"## Context: `{cmd}`"
            desc = ""
        sep_len = 2 if sections else 0
        prefix = f"{heading}\n{desc}```\n"
        suffix = "\n```"
        overhead = sep_len + len(prefix) + len(suffix)
        if remaining <= overhead:
            break
        rc, output, _duration = await run_shell_command(
            cmd,
            cwd,
            timeout=timeout,
            extra_env=extra_env,
            strip_env=strip_env,
            keep_env=keep_env,
        )
        if rc != 0:
            logger.warning(
                "Context command exited with status %d (skipping): %s", rc, cmd
            )
            continue
        cleaned = output.strip()
        if not cleaned:
            continue
        body_budget = remaining - overhead
        if len(cleaned) > body_budget:
            if body_budget <= len(trunc_marker):
                cleaned = cleaned[:body_budget]
            else:
                cleaned = (
                    cleaned[: body_budget - len(trunc_marker)].rstrip() + trunc_marker
                )
        section = f"{prefix}{cleaned}{suffix}"
        remaining -= sep_len + len(section)
        sections.append(section)
    return "\n\n".join(sections) if sections else None


async def run_factory(
    config: FactoryConfig,
    workspace: Path,
    *,
    flow: str | None = None,
    issue_number: int | None = None,
    issue_title: str | None = None,
    repo_slug: str | None = None,
    branch: str | None = None,
    display: FactoryDisplay | None = None,
    verbose: bool = False,
    export_transcript: Path | None = None,
    base_ref: str | None = None,
    base_branch: str | None = None,
    initial_usage: UsageTotals | None = None,
    spawner: ProcessSpawner | None = None,
    require_clean_worktree_after: bool = False,
    stop_on_denial: bool = False,
    strict_denials: bool = False,
) -> FactoryRunOutcome:
    """Execute the full acp-factory workflow asynchronously."""
    ui = display or FactoryDisplay()
    start_time = time.monotonic()
    run_id = f"{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"

    if not config.task.strip():
        raise ValueError(
            "No task specified. Provide a task via configuration or the CLI (--task / argument)."
        )

    explicit_base_branch = validate_base_branch(base_branch)
    effective_base_branch = (
        explicit_base_branch
        if explicit_base_branch is not None
        else await resolve_base_branch(workspace, configured=config.base_branch)
    )

    artifacts = RunArtifactStore(workspace, config)

    wt_manager = WorktreeManager(
        workspace,
        enabled=config.worktree,
        issue_number=issue_number if config.worktree else None,
        keep_on_failure=config.retry.keep_worktree_on_failure,
        keep_on_success=config.retry.keep_worktree_on_success,
    )

    succeeded = False
    attempts_used = 0
    run_turns_used = 0
    last_response_text = ""
    failure_reason: str | None = None
    budget_breached = False
    run_usage = UsageTotals()
    cumulative_usage = (
        replace(initial_usage) if initial_usage is not None else UsageTotals()
    )
    check_history: list[list[CheckResult]] = []
    branch_outcomes: list[BranchRunOutcome] = []
    setup_logs: list[str] = []
    turn_transcripts: list[str] = []
    turn_summaries: list[dict[str, Any]] = []
    turn_condensed: list[dict[str, Any]] = []
    discovered_skills: list[str] = []
    used_skills: list[str] = []
    prime_artifacts: PrimeArtifacts | None = None
    preserved_wt: Path | None = None
    session_id: str | None = None
    session_title: str | None = None
    head_sha: str | None = None
    permission_denial: PermissionEvent | None = None
    denial_diagnostic: str | None = None
    persisted = False
    interrupted = False
    unbranched_session: _SessionLoopOutcome | None = None
    prime_session: _SessionLoopOutcome | None = None
    branch_slots: list[BranchRunOutcome | None] = [None] * len(config.branches)

    active_cwd = await wt_manager.create(base_ref=base_ref)
    effective_base_ref = await resolve_base_ref(active_cwd, effective_base_branch)
    # Spill files for truncated check output outlive retry attempts but are removed
    # with the run so agents can inspect omitted output without re-running checks.
    spill_tmp_dir = tempfile.TemporaryDirectory(prefix=f"acp-factory-spill-{run_id}-")
    spill_dir = Path(spill_tmp_dir.name)
    ui.show_run_header(
        config,
        active_cwd,
        worktree_branch=wt_manager.branch_name,
        repo_slug=repo_slug,
        issue_number=issue_number,
        issue_title=issue_title,
    )

    try:
        # 1. Setup Phase
        if config.setup:
            ui.show_phase_banner("Setup Phase", style="blue")
            for setup_cmd in config.setup:
                rc, output, duration = await run_shell_command(
                    setup_cmd,
                    active_cwd,
                    timeout=config.agent.timeout,
                    extra_env=config.env or None,
                    strip_env=config.strip_env or None,
                    keep_env=config.keep_env or None,
                )
                setup_logs.append(f"$ {setup_cmd} (exit {rc})\n{output}")
                passed = rc == 0
                ui.show_setup_step(
                    setup_cmd, passed=passed, duration=duration, output=output
                )
                if not passed:
                    failure_reason = f"Setup command failed (exit {rc}): {setup_cmd}"
                    total_duration = max(0.0, time.monotonic() - start_time)
                    head_sha = await _capture_head_sha(active_cwd)
                    preserved_wt = await wt_manager.cleanup(succeeded=False)
                    run_dir = artifacts.persist(
                        run_id,
                        succeeded=False,
                        attempts_used=0,
                        total_duration=total_duration,
                        setup_logs=setup_logs,
                        turn_transcripts=[],
                        check_history=[],
                        failure_reason=failure_reason,
                        usage=run_usage,
                        metadata=RunMetadata(
                            flow=flow,
                            issue_number=issue_number,
                            issue_title=issue_title,
                            repo_slug=repo_slug,
                            branch=branch or wt_manager.branch_name,
                            base_ref=base_ref,
                            session_id=session_id,
                            head_sha=head_sha,
                        ),
                    )
                    persisted = True
                    ui.show_final_summary(
                        succeeded=False,
                        attempts_used=0,
                        max_attempts=config.retry.max_attempts,
                        total_duration=total_duration,
                        kept_worktree_path=preserved_wt,
                        failure_reason=failure_reason,
                    )
                    return FactoryRunOutcome(
                        succeeded=False,
                        exit_code=1,
                        attempts_used=0,
                        total_duration_seconds=total_duration,
                        run_dir=run_dir,
                        preserved_worktree=preserved_wt,
                        failure_reason=failure_reason,
                        usage=cumulative_usage,
                        run_usage=run_usage,
                    )

        # 2. Agent Worker & Check Feedback Loop
        context_tag = _context_tag(issue_number, config.active_stage)
        requested_session_title = _format_session_title(
            issue_number=issue_number,
            stage=config.active_stage,
            branch=branch,
        )
        pre_injected_context: str | None = None
        if config.context_commands:
            context_env = dict(config.env)
            if effective_base_branch and effective_base_branch.strip():
                context_env["FACTORY_BASE_BRANCH"] = effective_base_branch.strip()
            if effective_base_ref and effective_base_ref.strip():
                context_env["FACTORY_BASE_REF"] = effective_base_ref.strip()
            pre_injected_context = await _collect_context_commands(
                config.context_commands,
                active_cwd,
                extra_env=context_env or None,
                strip_env=config.strip_env or None,
                keep_env=config.keep_env or None,
            )

        if not config.branches:
            unbranched_session = _SessionLoopOutcome(turns_used=run_turns_used)
            session = await _run_session_loop(
                config=config,
                agent_config=config.agent,
                task=config.task,
                checks=config.checks,
                active_cwd=active_cwd,
                ui=ui,
                run_id=run_id,
                run_usage=run_usage,
                cumulative_usage=cumulative_usage,
                turns_used=run_turns_used,
                context_tag=context_tag,
                session_title=requested_session_title,
                verbose=verbose,
                spill_dir=spill_dir,
                spawner=spawner,
                export_transcript=export_transcript,
                require_clean_worktree_after=require_clean_worktree_after,
                base_branch=effective_base_branch,
                base_ref=effective_base_ref,
                stop_on_denial=stop_on_denial,
                strict_denials=strict_denials,
                outcome=unbranched_session,
                pre_injected_context=pre_injected_context,
            )
            run_turns_used = session.turns_used
            succeeded = session.succeeded
            attempts_used = session.attempts_used
            last_response_text = session.last_response_text
            check_history = session.check_history
            failure_reason = session.failure_reason
            budget_breached = session.budget_breached
            permission_denial = session.permission_denial
            if permission_denial is not None:
                denial_diagnostic = session.failure_reason
            session_id = session.session_id
            session_title = session.session_title
            turn_transcripts = session.turn_transcripts
            turn_summaries = session.turn_summaries
            turn_condensed = session.turn_condensed
            discovered_skills = session.discovered_skills
            used_skills = session.used_skills
        else:
            async with contextlib.AsyncExitStack() as prime_cleanup:
                base_session_id: str | None = None
                prime_response_text = ""
                prime_failure_reason: str | None = None

                prime_breach = check_turn_cap(run_turns_used, config.budget)
                if prime_breach is not None:
                    failure_reason = prime_breach
                    budget_breached = True
                else:
                    prime_agent = config.agent
                    prime_session = _SessionLoopOutcome(turns_used=run_turns_used)
                    prime = await _run_session_loop(
                        config=config,
                        agent_config=prime_agent,
                        task=config.task,
                        checks=[],
                        active_cwd=active_cwd,
                        ui=ui,
                        run_id=run_id,
                        run_usage=run_usage,
                        cumulative_usage=cumulative_usage,
                        turns_used=run_turns_used,
                        context_tag=context_tag,
                        session_title=requested_session_title,
                        verbose=verbose,
                        max_attempts=1,
                        read_only=prime_agent.read_only,
                        spill_dir=spill_dir,
                        spawner=spawner,
                        exit_stack=prime_cleanup,
                        require_clean_worktree_after=require_clean_worktree_after,
                        base_branch=effective_base_branch,
                        base_ref=effective_base_ref,
                        stop_on_denial=stop_on_denial,
                        strict_denials=strict_denials,
                        prime=True,
                        outcome=prime_session,
                        pre_injected_context=pre_injected_context,
                    )
                    run_turns_used = prime.turns_used
                    prime_response_text = prime.last_response_text
                    prime_failure_reason = prime.failure_reason
                    permission_denial = prime.permission_denial
                    if permission_denial is not None:
                        denial_diagnostic = prime.failure_reason
                    session_id = _clean_session_id(prime.session_id)
                    base_session_id = session_id
                    session_title = prime.session_title
                    prime_artifacts = PrimeArtifacts(
                        session_id=session_id,
                        session_title=prime.session_title,
                        agent=prime_agent.name,
                        succeeded=prime.succeeded,
                        attempts_used=prime.attempts_used,
                        failure_reason=prime.failure_reason,
                        turn_transcripts=prime.turn_transcripts,
                        turn_summaries=prime.turn_summaries,
                        turn_condensed=prime.turn_condensed,
                        usage=prime.usage,
                        discovered_skills=prime.discovered_skills,
                        used_skills=prime.used_skills,
                    )

                    if prime.budget_breached:
                        failure_reason = prime.failure_reason
                        budget_breached = True
                    elif not prime.succeeded:
                        failure_reason = f"Prime turn failed: {prime.failure_reason}"

                if not budget_breached and prime_failure_reason is None:
                    coordinator = _RunBudgetCoordinator(
                        config.budget,
                        run_usage,
                        cumulative_usage,
                        turns_reserved=run_turns_used,
                    )
                    effective_concurrency = _resolve_branch_concurrency(config)
                    is_concurrent_ui = (
                        effective_concurrency > 1 and len(config.branches) > 1
                    )

                    async def _dispatch_branch(
                        branch_index: int,
                        stage_branch: StageBranchConfig,
                        display: FactoryDisplay,
                    ) -> _BranchExecutionResult:
                        def _record_partial(partial: BranchRunOutcome) -> None:
                            branch_slots[branch_index] = partial

                        return await _execute_branch(
                            config=config,
                            branch=stage_branch,
                            active_cwd=active_cwd,
                            ui=display,
                            run_id=run_id,
                            run_usage=run_usage,
                            cumulative_usage=cumulative_usage,
                            turns_used=coordinator.turns_reserved,
                            context_tag=context_tag,
                            base_session_id=base_session_id,
                            session_title=_format_session_title(
                                issue_number=issue_number,
                                stage=config.active_stage,
                                branch=branch,
                                stage_branch=stage_branch.name,
                            ),
                            verbose=verbose,
                            spill_dir=spill_dir,
                            spawner=spawner,
                            require_clean_worktree_after=require_clean_worktree_after,
                            budget_coordinator=coordinator,
                            base_branch=effective_base_branch,
                            base_ref=effective_base_ref,
                            stop_on_denial=stop_on_denial,
                            strict_denials=strict_denials,
                            on_partial=_record_partial,
                            pre_injected_context=pre_injected_context,
                        )

                    if effective_concurrency == 1:
                        for branch_index, stage_branch in enumerate(config.branches):
                            branch_breach = coordinator.check_turn_breach()
                            if branch_breach is not None:
                                failure_reason = branch_breach
                                budget_breached = True
                                break

                            branch_result = await _dispatch_branch(
                                branch_index, stage_branch, ui
                            )
                            branch_slots[branch_index] = branch_result.outcome
                            run_turns_used = coordinator.turns_reserved

                            if branch_result.budget_breached:
                                failure_reason = (
                                    branch_result.outcome.failure_reason
                                    or coordinator.breach_reason
                                )
                                budget_breached = True
                                break
                            if branch_result.permission_denial is not None:
                                permission_denial = branch_result.permission_denial
                                denial_diagnostic = branch_result.outcome.failure_reason
                                break
                    else:
                        branch_ui_cm = (
                            ui.concurrent_branches(
                                [branch.name for branch in config.branches]
                            )
                            if is_concurrent_ui
                            else contextlib.nullcontext()
                        )
                        with branch_ui_cm as branch_ui:
                            semaphore = asyncio.Semaphore(effective_concurrency)
                            tasks: list[asyncio.Task[None]] = []

                            async def _run_one(
                                branch_index: int, stage_branch: StageBranchConfig
                            ) -> None:
                                nonlocal permission_denial, denial_diagnostic
                                # Check before and after waiting so a breach tripped by
                                # a sibling suppresses this branch while it is queued.
                                if coordinator.breach_reason is not None:
                                    return
                                async with semaphore:
                                    if coordinator.breach_reason is not None:
                                        return
                                    branch_display = (
                                        branch_ui.for_branch(stage_branch.name)
                                        if branch_ui is not None
                                        else ui
                                    )
                                    branch_result = await _dispatch_branch(
                                        branch_index, stage_branch, branch_display
                                    )
                                    branch_slots[branch_index] = branch_result.outcome
                                    if branch_ui is not None:
                                        branch_ui.mark_completed(branch_result.outcome)
                                    if (
                                        branch_result.permission_denial is not None
                                        and permission_denial is None
                                    ):
                                        permission_denial = (
                                            branch_result.permission_denial
                                        )
                                        denial_diagnostic = (
                                            branch_result.outcome.failure_reason
                                        )
                                    if branch_result.budget_breached:
                                        coordinator.trip_breach(
                                            branch_result.outcome.failure_reason
                                        )
                                        current = asyncio.current_task()
                                        for task in tasks:
                                            if task is not current and not task.done():
                                                task.cancel()

                            tasks = [
                                asyncio.create_task(_run_one(index, stage_branch))
                                for index, stage_branch in enumerate(config.branches)
                            ]
                            try:
                                await asyncio.gather(*tasks, return_exceptions=True)
                            finally:
                                # Outer cancellation (or an unexpected failure) must not
                                # leave sibling branch tasks or their subprocesses running.
                                for task in tasks:
                                    if not task.done():
                                        task.cancel()
                                await asyncio.gather(*tasks, return_exceptions=True)
                            run_turns_used = coordinator.turns_reserved

                    if coordinator.breach_reason is not None:
                        budget_breached = True
                        failure_reason = failure_reason or coordinator.breach_reason

                    branch_outcomes, check_history = _assemble_branch_results(
                        branch_slots
                    )
                    if is_concurrent_ui:
                        ui.show_branch_summaries(branch_outcomes)

            succeeded = bool(branch_outcomes) and all(
                branch_outcome.succeeded for branch_outcome in branch_outcomes
            )
            if budget_breached:
                succeeded = False
            if permission_denial is not None:
                # Surface the redacted denial diagnostic directly instead of the
                # generic "Prime turn failed"/"Branch 'x' failed" wrapper.
                succeeded = False
                failure_reason = denial_diagnostic or failure_reason
            attempts_used = max(
                (branch_outcome.attempts_used for branch_outcome in branch_outcomes),
                default=0,
            )
            if branch_outcomes:
                last_response_text = aggregate_branch_responses(
                    [
                        BranchReport(
                            name=branch_outcome.name,
                            title=branch_outcome.title,
                            response_text=branch_outcome.last_response_text,
                        )
                        for branch_outcome in branch_outcomes
                    ]
                ).combined_response
            else:
                last_response_text = prime_response_text
            if not succeeded:
                failed_branches = [
                    branch_outcome
                    for branch_outcome in branch_outcomes
                    if not branch_outcome.succeeded
                ]
                if budget_breached:
                    failure_reason = (
                        failure_reason
                        or "Budget cap breached before all branches completed"
                    )
                elif permission_denial is None and failed_branches:
                    failure_reason = "; ".join(
                        f"Branch '{branch_outcome.name}' failed: "
                        f"{branch_outcome.failure_reason}"
                        for branch_outcome in failed_branches
                    )
                elif failure_reason is None:
                    failure_reason = "Branched stage produced no successful branch"

    except (KeyboardInterrupt, asyncio.CancelledError) as exc:
        interrupted = True
        succeeded = False
        failure_reason = f"Run interrupted ({type(exc).__name__})"
        if unbranched_session is not None:
            attempts_used = unbranched_session.attempts_used
            last_response_text = unbranched_session.last_response_text
            check_history = unbranched_session.check_history
            session_id = unbranched_session.session_id
            session_title = unbranched_session.session_title
            turn_transcripts = unbranched_session.turn_transcripts
            turn_summaries = unbranched_session.turn_summaries
            turn_condensed = unbranched_session.turn_condensed
            discovered_skills = unbranched_session.discovered_skills
            used_skills = unbranched_session.used_skills
        else:
            if (
                prime_artifacts is None
                and prime_session is not None
                and (prime_session.attempts_used > 0 or prime_session.turn_transcripts)
            ):
                session_id = _clean_session_id(prime_session.session_id)
                session_title = prime_session.session_title
                prime_artifacts = PrimeArtifacts(
                    session_id=session_id,
                    session_title=prime_session.session_title,
                    agent=config.agent.name,
                    succeeded=False,
                    attempts_used=prime_session.attempts_used,
                    failure_reason=prime_session.failure_reason or failure_reason,
                    turn_transcripts=prime_session.turn_transcripts,
                    turn_summaries=prime_session.turn_summaries,
                    turn_condensed=prime_session.turn_condensed,
                    usage=prime_session.usage,
                    discovered_skills=prime_session.discovered_skills,
                    used_skills=prime_session.used_skills,
                )
            branch_outcomes, check_history = _assemble_branch_results(branch_slots)
            attempts_used = max(
                (branch_outcome.attempts_used for branch_outcome in branch_outcomes),
                default=(
                    prime_session.attempts_used if prime_session is not None else 0
                ),
            )
        raise

    finally:
        # The worktree (and its HEAD) disappears during cleanup, so snapshot the
        # commit under review before removing it. Under interruption, guard
        # async cleanup so secondary cancellation cannot skip artifact writes.
        if interrupted:
            with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
                head_sha = await _capture_head_sha(active_cwd)
            spill_tmp_dir.cleanup()
            with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
                preserved_wt = await wt_manager.cleanup(succeeded=False)
            if not persisted:
                total_duration = max(0.0, time.monotonic() - start_time)
                interrupted_run_dir = artifacts.persist(
                    run_id,
                    succeeded=False,
                    attempts_used=attempts_used,
                    total_duration=total_duration,
                    setup_logs=setup_logs,
                    turn_transcripts=turn_transcripts,
                    check_history=check_history,
                    failure_reason=failure_reason,
                    usage=run_usage,
                    turn_summaries=turn_summaries,
                    turn_condensed=turn_condensed,
                    last_response_text=last_response_text,
                    prime=prime_artifacts,
                    branches=branch_outcomes,
                    metadata=RunMetadata(
                        flow=flow,
                        issue_number=issue_number,
                        issue_title=issue_title,
                        repo_slug=repo_slug,
                        branch=branch or wt_manager.branch_name,
                        base_ref=base_ref,
                        session_id=session_id,
                        session_title=session_title,
                        head_sha=head_sha,
                        discovered_skills=tuple(discovered_skills),
                        used_skills=tuple(used_skills),
                    ),
                )
                persisted = True
                if interrupted_run_dir is not None:
                    logger.warning(
                        "Run %s interrupted (%s); partial artifacts saved to %s",
                        run_id,
                        failure_reason,
                        interrupted_run_dir,
                    )
                    if not ui.quiet:
                        ui.console.print(
                            f"\n[yellow]Interrupted — partial artifacts saved to "
                            f"{interrupted_run_dir}[/yellow]"
                        )
        else:
            head_sha = await _capture_head_sha(active_cwd)
            spill_tmp_dir.cleanup()
            preserved_wt = await wt_manager.cleanup(succeeded=succeeded)

    total_duration = max(0.0, time.monotonic() - start_time)
    run_dir = artifacts.persist(
        run_id,
        succeeded=succeeded,
        attempts_used=attempts_used,
        total_duration=total_duration,
        setup_logs=setup_logs,
        turn_transcripts=turn_transcripts,
        check_history=check_history,
        failure_reason=None if succeeded else failure_reason,
        usage=run_usage,
        turn_summaries=turn_summaries,
        turn_condensed=turn_condensed,
        last_response_text=last_response_text,
        prime=prime_artifacts,
        branches=branch_outcomes,
        metadata=RunMetadata(
            flow=flow,
            issue_number=issue_number,
            issue_title=issue_title,
            repo_slug=repo_slug,
            branch=branch or wt_manager.branch_name,
            base_ref=base_ref,
            session_id=session_id,
            session_title=session_title,
            head_sha=head_sha,
            discovered_skills=tuple(discovered_skills),
            used_skills=tuple(used_skills),
        ),
    )
    check_usage = _sum_check_usage(
        [check for attempt_checks in check_history for check in attempt_checks]
    )
    for totals in (run_usage, cumulative_usage):
        totals.tokens += check_usage.tokens
        totals.cost_usd += check_usage.cost_usd
        totals.turns += check_usage.turns
    report_path = (
        run_dir / "report.md"
        if run_dir is not None and (run_dir / "report.md").is_file()
        else None
    )
    build_notes_path = (
        run_dir / "implementation-notes.md"
        if run_dir is not None and (run_dir / "implementation-notes.md").is_file()
        else None
    )
    ui.show_final_summary(
        succeeded=succeeded,
        attempts_used=attempts_used,
        max_attempts=config.retry.max_attempts,
        total_duration=total_duration,
        kept_worktree_path=preserved_wt,
        failure_reason=None if succeeded else failure_reason,
        report_path=report_path,
        build_notes_path=build_notes_path,
    )
    return FactoryRunOutcome(
        succeeded=succeeded,
        exit_code=0 if succeeded else 1,
        attempts_used=attempts_used,
        total_duration_seconds=total_duration,
        last_response_text=last_response_text,
        run_dir=run_dir,
        check_history=check_history,
        preserved_worktree=preserved_wt,
        failure_reason=None if succeeded else failure_reason,
        usage=cumulative_usage,
        run_usage=run_usage,
        budget_breached=budget_breached,
        report_path=report_path,
        build_notes_path=build_notes_path,
        branch_outcomes=branch_outcomes,
        permission_denial=permission_denial,
    )
