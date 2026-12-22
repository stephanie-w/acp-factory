"""Sequential shell and review check runner with fail-fast logic and output truncation."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from ..acp.events import UsageTotals
from ..env import build_workspace_env
from .redact import redact_secrets

if TYPE_CHECKING:
    from ..acp.client import FactoryACPClient
    from ..config import CheckConfig


class StructuredCheckVerdict(BaseModel):
    """Pydantic schema for structured JSON review check outputs."""

    status: Literal["pass", "retry", "stop"]
    feedback: str = ""


@dataclass
class CheckResult:
    """Outcome of a single validation check."""

    name: str
    check_type: Literal["cmd", "prompt"]
    command_or_prompt: str
    passed: bool
    exit_code: int
    raw_output: str
    truncated_output: str
    duration_seconds: float
    status: Literal["pass", "retry", "stop"] = "pass"
    spill_path: Path | None = None
    transcript_markdown: str | None = None
    turn_summary: dict[str, Any] | None = None
    turn_condensed: dict[str, Any] | None = None
    usage: UsageTotals | None = None
    discovered_skills: list[str] = field(default_factory=list)
    used_skills: list[str] = field(default_factory=list)


DEFAULT_MAX_OUTPUT_LINES = 150
DEFAULT_MAX_OUTPUT_CHARS = 12000

_SPILL_NOTICE_TEMPLATE = (
    "\n\nFull output saved to {path} — use rg/read to inspect omitted lines"
)


def _write_spill_file(full_text: str, spill_dir: Path) -> Path:
    """Write untruncated output to a private per-check spill file.

    Files are created with mode ``0o600`` so output that may contain host
    credentials is not readable by other local users.
    """
    spill_dir.mkdir(parents=True, exist_ok=True)
    spill_path = spill_dir / f"check-output-{uuid.uuid4().hex}.log"
    fd = os.open(spill_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(full_text)
    return spill_path


def _truncate_and_spill(
    text: str,
    *,
    max_lines: int,
    max_chars: int,
    spill_dir: Path | None,
) -> tuple[str, Path | None]:
    """Truncate output and optionally spill the full text to disk.

    Returns the truncated text and the spill file path (if one was written).
    """
    lines = text.splitlines()
    result = text
    truncated = False
    if len(lines) > max_lines:
        head_count = min(15, max(5, max_lines // 10))
        tail_count = max(1, max_lines - head_count)
        omitted = len(lines) - (head_count + tail_count)
        if omitted > 0:
            head = "\n".join(lines[:head_count])
            tail = "\n".join(lines[-tail_count:])
            result = (
                f"{head}\n\n"
                f"... [truncated {omitted} lines of output; showing last {tail_count} lines] ...\n\n"
                f"{tail}"
            )
            truncated = True

    if max_chars > 0 and len(result) > max_chars:
        head_chars = max(1, int(max_chars * 0.6))
        tail_chars = max(1, max_chars - head_chars)
        omitted_chars = len(result) - head_chars - tail_chars
        if omitted_chars > 0:
            result = (
                f"{result[:head_chars]}\n\n"
                f"... [truncated {omitted_chars} characters of output] ...\n\n"
                f"{result[-tail_chars:]}"
            )
            truncated = True

    spill_path: Path | None = None
    if truncated and spill_dir is not None:
        spill_path = _write_spill_file(text, spill_dir)
        result = f"{result}{_SPILL_NOTICE_TEMPLATE.format(path=spill_path)}"
    return result, spill_path


def truncate_check_output(
    text: str,
    max_lines: int = DEFAULT_MAX_OUTPUT_LINES,
    max_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    spill_dir: Path | None = None,
) -> str:
    """Truncate check output by both line count and character ceiling.

    Preserves the first few lines (command header/summary) and the last `max_lines`
    lines where stack traces and assertion failures typically appear, then applies
    a 60/40 character ceiling (`max_chars`) so ultra-wide single-line dumps cannot
    overflow the agent's context window. When output is truncated and `spill_dir`
    is provided, the full text is written there and the returned notice points at
    the file so agents can inspect omitted regions without re-running the check.
    """
    result, _ = _truncate_and_spill(
        text,
        max_lines=max_lines,
        max_chars=max_chars,
        spill_dir=spill_dir,
    )
    return result


async def run_shell_command(
    cmd: str,
    cwd: Path,
    *,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    strip_env: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_env: list[str] | set[str] | tuple[str, ...] | None = None,
) -> tuple[int, str, float]:
    """Execute a shell command in its own process group with clean termination on timeout/cancel."""
    start = time.monotonic()
    env = build_workspace_env(
        cwd, extra_env=extra_env, strip_env=strip_env, keep_env=keep_env
    )

    proc = await asyncio.create_subprocess_shell(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )

    try:
        stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        duration = max(0.0, time.monotonic() - start)
        output = stdout_bytes.decode("utf-8", errors="replace")
        return proc.returncode or 0, output, duration
    except TimeoutError:
        _terminate_process_group(proc)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        duration = max(0.0, time.monotonic() - start)
        return 124, f"Command timed out after {timeout} seconds: {cmd}", duration
    except asyncio.CancelledError:
        _terminate_process_group(proc)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        raise


def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the process group created by start_new_session=True."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        proc.kill()


_VERDICT_PASS_RE = re.compile(r"\bVERDICT\s*:\s*PASS\b", re.IGNORECASE)
_VERDICT_FAIL_RE = re.compile(r"\bVERDICT\s*:\s*(?:FAIL|RETRY)\b", re.IGNORECASE)
_VERDICT_STOP_RE = re.compile(r"\bVERDICT\s*:\s*STOP\b", re.IGNORECASE)
_JSON_BLOCK_RE = re.compile(
    r"\{[^{}]*\"status\"\s*:\s*\"(?:pass|retry|stop)\"[^{}]*\}", re.DOTALL
)


def parse_review_verdict_status(
    response_text: str,
) -> tuple[Literal["pass", "retry", "stop"], str]:
    """Parse structured JSON or VERDICT line from a review check response."""
    json_match = _JSON_BLOCK_RE.search(response_text)
    if json_match:
        with contextlib.suppress(Exception):
            parsed = StructuredCheckVerdict.model_validate_json(json_match.group(0))
            return parsed.status, (parsed.feedback or response_text)

    if _VERDICT_STOP_RE.search(response_text):
        return "stop", response_text
    if _VERDICT_FAIL_RE.search(response_text):
        return "retry", response_text
    if _VERDICT_PASS_RE.search(response_text):
        return "pass", response_text

    non_empty = [line.strip() for line in response_text.splitlines() if line.strip()]
    if non_empty:
        last_line = non_empty[-1].upper()
        if "STOP" in last_line:
            return "stop", response_text
        if "FAIL" in last_line and "PASS" not in last_line:
            return "retry", response_text
        if "PASS" in last_line and "FAIL" not in last_line:
            return "pass", response_text
    return "retry", response_text


def parse_review_verdict(response_text: str) -> bool:
    """Parse whether an agent review response indicates PASS or FAIL."""
    status, _ = parse_review_verdict_status(response_text)
    return status == "pass"


_SKILLS_DIR_REF_RE = re.compile(r"\$\{?FACTORY_SKILLS_DIR\}?/([^\s\"']+)")


def resolve_skills_dir_for_command(
    cmd: str,
    *,
    resources_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
    config_dir: Path | None = None,
) -> Path | None:
    """Resolve the highest-precedence skills root satisfying ``$FACTORY_SKILLS_DIR/<rel>`` refs.

    Searches layered resource directories (from ``resource_dirs`` / ``resources_dir``
    down to the bundled package resources) so additive skill overlays do not break
    bundled validator checks while overlays that override a specific script still win.
    """
    from ..resources import resolve_resource_dirs

    refs = _SKILLS_DIR_REF_RE.findall(cmd)
    if not refs:
        return None
    effective_dirs = resolve_resource_dirs(
        resources_dir=resources_dir,
        resource_dirs=resource_dirs,
        config_dir=config_dir,
        include_bundled=True,
    )
    candidate_roots: list[Path] = []
    for res_dir in effective_dirs:
        skills_sub = res_dir / "skills"
        root = skills_sub if skills_sub.is_dir() else res_dir
        resolved = root.resolve()
        if resolved not in candidate_roots:
            candidate_roots.append(resolved)

    for root in candidate_roots:
        if all((root / rel).is_file() for rel in refs):
            return root
    first_rel = refs[0]
    for root in candidate_roots:
        if (root / first_rel).is_file():
            return root
    return None


async def run_single_check(
    check: CheckConfig,
    cwd: Path,
    *,
    acp_client: FactoryACPClient | None = None,
    config_dir: Path | None = None,
    resources_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
    discover_apm_resources: bool = True,
    max_output_lines: int = DEFAULT_MAX_OUTPUT_LINES,
    spill_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
    strip_env: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_env: list[str] | set[str] | tuple[str, ...] | None = None,
) -> CheckResult:
    """Execute a single check (either deterministic shell command or agent review prompt)."""
    if check.cmd is not None:
        cmd_env = extra_env
        resolved_cmd_skills_dir = resolve_skills_dir_for_command(
            check.cmd,
            resources_dir=resources_dir,
            resource_dirs=resource_dirs,
            config_dir=config_dir,
        )
        if resolved_cmd_skills_dir is not None:
            cmd_env = {
                **(extra_env or {}),
                "FACTORY_SKILLS_DIR": str(resolved_cmd_skills_dir),
            }
        rc, output, duration = await run_shell_command(
            check.cmd,
            cwd,
            timeout=check.timeout,
            extra_env=cmd_env,
            strip_env=strip_env,
            keep_env=keep_env,
        )
        passed = rc == 0
        chk_status: Literal["pass", "retry", "stop"] = "pass" if rc == 0 else "retry"
        truncated_output, spill_path = _truncate_and_spill(
            output,
            max_lines=max_output_lines,
            max_chars=DEFAULT_MAX_OUTPUT_CHARS,
            spill_dir=spill_dir,
        )
        return CheckResult(
            name=check.name,
            check_type="cmd",
            command_or_prompt=check.cmd,
            passed=passed,
            exit_code=rc,
            raw_output=output,
            truncated_output=truncated_output,
            duration_seconds=duration,
            status=chk_status,
            spill_path=spill_path,
        )

    if check.prompt is not None:
        from ..acp.client import (
            FactoryACPClient as _FactoryACPClient,
        )
        from ..config import AgentConfig, resolve_runs_dir
        from ..resources import resolve_resource_dirs

        start = time.monotonic()
        effective_res_dirs = resolve_resource_dirs(
            resources_dir=resources_dir,
            resource_dirs=resource_dirs,
            config_dir=config_dir,
        )
        effective_discover = (
            check.discover_apm_resources
            if check.discover_apm_resources is not None
            else discover_apm_resources
        )

        if acp_client is None and not check.agent:
            raise RuntimeError(
                f"Cannot execute review prompt check '{check.name}' without an active FactoryACPClient."
            )
        # Review checks always run in a dedicated read-only session: acpterm only
        # reads the read-only flag while the process starts, so toggling a live
        # shared session cannot enforce it.
        base_agent_name = check.agent or (
            acp_client.agent_config.name if acp_client else "opencode"
        )
        review_agent_cfg = AgentConfig(
            name=base_agent_name,
            model=check.model
            or (acp_client.agent_config.model if acp_client else None),
            thought_level=check.thought_level
            or (acp_client.agent_config.thought_level if acp_client else None),
            persona=check.persona,
            skills=list(check.skills),
            instructions=list(check.instructions),
            discover_apm_resources=effective_discover,
            read_only=check.read_only,
            timeout=check.timeout,
        )
        # Persona/instructions/skills are injected by _FactoryACPClient on first turn.
        base_branch_env = ""
        base_ref_env = ""
        if extra_env:
            base_branch_env = extra_env.get("FACTORY_BASE_BRANCH", "").strip()
            base_ref_env = extra_env.get("FACTORY_BASE_REF", "").strip()
        base_context = ""
        if base_ref_env:
            if base_branch_env:
                base_context += f"**Base Branch:** `{base_branch_env}`\n"
            base_context += (
                f"**Base Ref:** `{base_ref_env}` "
                f"(compare using `git diff {base_ref_env}...HEAD`)\n"
            )
        dedicated_instruction = (
            "## Verification Review Check\n"
            f"**Check Name:** {check.name}\n"
            f"{base_context}\n"
            "Evaluate the current workspace implementation against the following criteria. "
            "Do NOT modify any files during this review check.\n\n"
            f"**Criteria:**\n{check.prompt}\n\n"
            "Provide a concise explanation of your findings, and conclude your response "
            "with an explicit final line:\n"
            "`VERDICT: PASS` if all criteria are satisfied, or `VERDICT: FAIL` if any criteria are not met."
        )
        async with contextlib.AsyncExitStack() as reviewer_stack:
            try:
                reviewer_client = await reviewer_stack.enter_async_context(
                    _FactoryACPClient(
                        workspace=cwd,
                        agent_config=review_agent_cfg,
                        config_dir=config_dir,
                        resource_dirs=effective_res_dirs,
                        discover_apm_resources=effective_discover,
                        read_only=check.read_only,
                        silent=acp_client.silent if acp_client else False,
                        suppress_reads=(
                            getattr(acp_client, "suppress_reads", False)
                            if acp_client is not None
                            else False
                        ),
                        deny_runs=True,
                        runs_dir=(
                            acp_client.runs_dir
                            if acp_client is not None
                            and acp_client.runs_dir is not None
                            else resolve_runs_dir(cwd)
                        ),
                        extra_env=extra_env,
                        strip_env=strip_env,
                        keep_env=keep_env,
                    )
                )
            except (ValueError, RuntimeError) as exc:
                detail = redact_secrets(str(exc))
                return CheckResult(
                    name=check.name,
                    check_type="prompt",
                    command_or_prompt=check.prompt,
                    exit_code=2,
                    raw_output=detail,
                    truncated_output=detail,
                    duration_seconds=max(0.0, time.monotonic() - start),
                    status="stop",
                    passed=False,
                )
            turn_res = await reviewer_client.send_prompt(
                dedicated_instruction,
                timeout=check.timeout,
            )
            discovered_paths = list(
                getattr(reviewer_client, "discovered_skill_paths", ())
            )
            explicit_paths = list(getattr(reviewer_client, "explicit_skill_paths", ()))

        duration = max(0.0, time.monotonic() - start)
        turn_summary = turn_res.summary.to_dict()
        turn_condensed = turn_res.summary.to_condensed_dict()
        usage = UsageTotals(
            tokens=turn_res.summary.tokens,
            cost_usd=turn_res.summary.cost_usd,
            turns=1,
        )
        discovered_skills: list[str] = sorted(
            {path.parent.name for path in discovered_paths if path.parent.name}
        )
        # Lazy import avoids a cycle: artifacts imports CheckResult from this module.
        from .artifacts import detect_used_skills

        used_skills = detect_used_skills(
            [*explicit_paths, *discovered_paths],
            [turn_summary],
            workspace=cwd,
        )
        response_text = turn_res.summary.response_text
        rev_status, feedback_text = parse_review_verdict_status(response_text)
        passed = rev_status == "pass"
        truncated_output, spill_path = _truncate_and_spill(
            feedback_text,
            max_lines=max_output_lines,
            max_chars=DEFAULT_MAX_OUTPUT_CHARS,
            spill_dir=spill_dir,
        )
        return CheckResult(
            name=check.name,
            check_type="prompt",
            command_or_prompt=check.prompt,
            exit_code=0 if passed else (1 if rev_status == "retry" else 2),
            raw_output=response_text,
            truncated_output=truncated_output,
            duration_seconds=duration,
            status=rev_status,
            passed=passed,
            spill_path=spill_path,
            transcript_markdown=turn_res.summary.transcript_markdown,
            turn_summary=turn_summary,
            turn_condensed=turn_condensed,
            usage=usage,
            discovered_skills=discovered_skills,
            used_skills=used_skills,
        )

    raise ValueError(f"Invalid check configuration for '{check.name}'")


_UNSAFE_RESPONSE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _isolated_response_file(
    response_file: Path, snapshot: bytes, index: int, check_name: str
) -> Path:
    """Write a per-check copy of the response file so checks cannot mutate shared state."""
    slug = (
        _UNSAFE_RESPONSE_FILENAME_RE.sub("-", check_name.strip()).strip("-") or "check"
    )
    suffix = response_file.suffix or ".md"
    isolated = response_file.with_name(f"check-{index}-{slug}{suffix}")
    isolated.write_bytes(snapshot)
    return isolated


def _restore_response_file(response_file: Path | None, snapshot: bytes | None) -> None:
    """Best-effort restore of the original bytes if a check mutated the shared path."""
    if response_file is None or snapshot is None:
        return
    with contextlib.suppress(OSError):
        if not response_file.is_file() or response_file.read_bytes() != snapshot:
            response_file.write_bytes(snapshot)


async def run_checks_sequential(
    checks: list[CheckConfig],
    cwd: Path,
    *,
    acp_client: FactoryACPClient | None = None,
    config_dir: Path | None = None,
    resources_dir: Path | None = None,
    resource_dirs: list[Path] | None = None,
    discover_apm_resources: bool = True,
    max_output_lines: int = DEFAULT_MAX_OUTPUT_LINES,
    spill_dir: Path | None = None,
    on_check_complete: Callable[[CheckResult], None] | None = None,
    extra_env: dict[str, str] | None = None,
    strip_env: list[str] | set[str] | tuple[str, ...] | None = None,
    keep_env: list[str] | set[str] | tuple[str, ...] | None = None,
) -> tuple[bool, list[CheckResult]]:
    """Run all configured checks in sequence, stopping immediately at the first failure (fail-fast)."""
    response_file: Path | None = None
    response_snapshot: bytes | None = None
    if extra_env:
        raw_response_path = extra_env.get("FACTORY_RESPONSE_FILE")
        if raw_response_path:
            candidate = Path(raw_response_path)
            if not candidate.is_absolute():
                candidate = cwd / candidate
            if candidate.is_file():
                response_file = candidate
                response_snapshot = candidate.read_bytes()

    results: list[CheckResult] = []
    for index, check in enumerate(checks, start=1):
        check_env = extra_env
        isolated_file: Path | None = None
        try:
            if response_file is not None and response_snapshot is not None:
                isolated_file = _isolated_response_file(
                    response_file, response_snapshot, index, check.name
                )
                check_env = {
                    **(extra_env or {}),
                    "FACTORY_RESPONSE_FILE": str(isolated_file),
                }
            result = await run_single_check(
                check,
                cwd,
                acp_client=acp_client,
                config_dir=config_dir,
                resources_dir=resources_dir,
                resource_dirs=resource_dirs,
                discover_apm_resources=discover_apm_resources,
                max_output_lines=max_output_lines,
                spill_dir=spill_dir,
                extra_env=check_env,
                strip_env=strip_env,
                keep_env=keep_env,
            )
        finally:
            if isolated_file is not None:
                with contextlib.suppress(OSError):
                    isolated_file.unlink()
            _restore_response_file(response_file, response_snapshot)
        results.append(result)
        if on_check_complete is not None:
            on_check_complete(result)
        if not result.passed:
            return False, results
    return True, results
