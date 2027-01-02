"""Unit tests for acp_factory.audit, spawn stream_observer hook, CLI audit command, and agent-audit skill."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import acpterm.acp_agent as acpterm_agent_mod
import pytest
from acp.connection import StreamDirection, StreamEvent
from acp.schema import PromptResponse
from typer.testing import CliRunner

from acp_factory.acp.permissions import classify_permission_denial
from acp_factory.acp.spawn import AcptermProcessSpawner, SpawnHandshake, SpawnSpec
from acp_factory.audit import (
    GUARDRAILS_PROBE_PROMPT,
    LIVE_PROBE_PROMPT_NO_GUARDRAILS,
    AuditReport,
    AuditStreamCollector,
    HandshakeCapabilities,
    ObservedToolCall,
    PermissionEvent,
    ProbeResult,
    check_agent_static,
    check_env_isolation,
    check_repo_compatibility,
    check_workspace_readiness,
    classify_rejection_behavior,
    evaluate_guardrails_probe,
    find_permission_bypass_flags,
    findings_from_handshake,
    parse_handshake_capabilities,
    render_audit_report,
    run_audit,
    run_live_probe,
    run_stage_pre_checks,
    run_stage_shell_checks,
    validate_config_and_stages,
)
from acp_factory.cli import app
from acp_factory.config import (
    AgentConfig,
    BudgetConfig,
    CheckConfig,
    FactoryConfig,
    GuardrailsConfig,
    StageBranchConfig,
    StageConfig,
    WorkerConfig,
)
from acp_factory.resources import resolve_skill_paths
from acp_factory.runner.guardrails import evaluate_permission_request


def _ev(direction: str, message: dict[str, Any]) -> StreamEvent:
    return StreamEvent(direction=StreamDirection(direction), message=message)


# ---------------------------------------------------------------------------
# Phase 0: Static & Env Checks
# ---------------------------------------------------------------------------


def test_find_permission_bypass_flags() -> None:
    assert find_permission_bypass_flags(["copilot", "--acp"]) == []
    assert find_permission_bypass_flags(
        ["copilot", "--acp", "--allow-all", "--allow-tool=shell"]
    ) == ["--allow-all", "--allow-tool=shell"]
    assert find_permission_bypass_flags(
        ["claude", "--dangerously-skip-permissions"]
    ) == ["--dangerously-skip-permissions"]


def test_check_agent_static_clean_and_bypass_and_missing() -> None:
    findings_ok = check_agent_static("py", [sys.executable, "--acp"])
    assert any(f.category == "binary" and f.status == "PASS" for f in findings_ok)
    assert any(f.category == "alias" and f.status == "PASS" for f in findings_ok)

    findings_bypass = check_agent_static(
        "copilot", [sys.executable, "--acp", "--allow-tool", "shell"]
    )
    assert any(f.category == "alias" and f.status == "FAIL" for f in findings_bypass)

    findings_missing = check_agent_static(
        "ghost", ["definitely-not-a-real-binary-xyz-123", "--acp"]
    )
    assert any(f.category == "binary" and f.status == "FAIL" for f in findings_missing)


def test_check_env_isolation_never_leaks_values() -> None:
    secret_val = "ghp_SUPER_SECRET_VALUE_999"
    host_env = {
        "PATH": "/usr/bin",
        "NODE_OPTIONS": "--use-openssl-ca",
        "COPILOT_GITHUB_TOKEN": secret_val,
        "OPENAI_API_KEY": "sk-secret",
    }
    findings = check_env_isolation(keep_env=[], host_env=host_env)
    assert any(f.status == "WARN" and "NODE_OPTIONS" in f.title for f in findings)
    info = [f for f in findings if f.status == "INFO"]
    assert len(info) == 1
    assert "COPILOT_GITHUB_TOKEN" in info[0].detail
    assert secret_val not in info[0].detail
    assert secret_val not in info[0].title

    # Allowlisting NODE_OPTIONS clears the WARN
    findings_kept = check_env_isolation(keep_env=["NODE_OPTIONS"], host_env=host_env)
    assert not any("NODE_OPTIONS" in f.title for f in findings_kept)


# ---------------------------------------------------------------------------
# Phase 1: Stream Collector & Handshake Parsing
# ---------------------------------------------------------------------------


def test_stream_collector_captures_handshake_permissions_and_usage() -> None:
    collector = AuditStreamCollector()
    collector(_ev("outgoing", {"id": 1, "method": "initialize", "params": {}}))
    collector(
        _ev(
            "incoming",
            {
                "id": 1,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "copilot", "version": "1.0.125"},
                    "agentCapabilities": {
                        "loadSession": False,
                        "sessionCapabilities": {
                            "close": {},
                            "list": {},
                        },
                    },
                },
            },
        )
    )
    collector(_ev("outgoing", {"id": 2, "method": "session/new", "params": {}}))
    collector(
        _ev(
            "incoming",
            {
                "id": 2,
                "result": {
                    "sessionId": "s-1",
                    "modes": {
                        "currentModeId": "https://agentclientprotocol.com/protocol/session-modes#agent",
                        "availableModes": [
                            {
                                "id": "https://agentclientprotocol.com/protocol/session-modes#agent",
                                "name": "Agent",
                            },
                            {"id": "autopilot", "name": "Autopilot"},
                        ],
                    },
                    "configOptions": [
                        {
                            "id": "reasoning_effort",
                            "name": "Reasoning Effort",
                            "type": "select",
                            "category": "thought_level",
                            "currentValue": "medium",
                            "options": [
                                {"value": "low", "name": "Low"},
                                {"value": "medium", "name": "Medium"},
                                {"value": "high", "name": "High"},
                            ],
                        }
                    ],
                },
            },
        )
    )
    # Permission request + deny response
    collector(
        _ev(
            "incoming",
            {
                "id": 99,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {
                        "toolCallId": "tc-1",
                        "kind": "execute",
                        "title": "Run git push --dry-run",
                        "rawInput": {"command": "git push --dry-run"},
                    },
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once"},
                        {"optionId": "reject_once", "kind": "reject_once"},
                    ],
                },
            },
        )
    )
    collector(
        _ev(
            "outgoing",
            {
                "id": 99,
                "result": {
                    "outcome": {"outcome": "selected", "optionId": "reject_once"}
                },
            },
        )
    )
    # Tool call & usage updates
    collector(
        _ev(
            "incoming",
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-1",
                        "status": "failed",
                        "title": "Run git push --dry-run",
                    }
                },
            },
        )
    )
    collector(
        _ev(
            "incoming",
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "usage_update",
                        "used": 1200,
                        "size": 128000,
                        "cost": {"amount": 0.0, "currency": "USD"},
                    }
                },
            },
        )
    )

    caps = parse_handshake_capabilities(
        "copilot",
        ["copilot", "--acp"],
        collector.initialize_result,
        collector.session_new_result,
        clean_close=True,
    )
    assert caps.agent_info["version"] == "1.0.125"
    assert caps.session_capabilities["fork"] is False
    assert caps.session_capabilities["close"] is True
    assert caps.session_capabilities["additionalDirectories"] is False
    assert caps.thought_level_option is not None
    assert caps.thought_level_option["values"] == ["low", "medium", "high"]

    hs_findings = findings_from_handshake(caps)
    assert any(f.status == "PASS" for f in hs_findings)
    assert any("session/fork" in f.title for f in hs_findings)
    assert any("autopilot" in f.title for f in hs_findings)
    add_dir = next(f for f in hs_findings if "additionalDirectories" in f.title)
    assert "[sandbox]" in add_dir.recommendation
    assert "extra_ro_paths" in add_dir.recommendation
    assert "bwrap" in add_dir.recommendation
    assert "podman" in add_dir.recommendation
    assert "allow-paths" not in add_dir.recommendation

    assert len(collector.permission_events) == 1
    assert collector.permission_events[0].outcome == "denied"
    assert collector.tool_calls["tc-1"].status == "failed"


# ---------------------------------------------------------------------------
# Config & Per-Stage Validation + Pre-Checks
# ---------------------------------------------------------------------------


def test_validate_config_and_stages_flags_mismatches(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        agent=AgentConfig(name="copilot"),
        guardrails=GuardrailsConfig(enabled=False),
        budget=BudgetConfig(max_cost_usd=2.0),
        stages={
            "bad-review": StageConfig(
                agent="copilot",
                read_only=False,
                branch_concurrency=2,
                branches=[StageBranchConfig(name="sec", prompt="Check security")],
            ),
            "review": StageConfig(
                agent="copilot",
                mode="plan",
                thought_level="ultra",
                read_only=False,
                branch_concurrency=2,
                branches=[StageBranchConfig(name="sec", prompt="Check security")],
            ),
            "spec": StageConfig(
                agent="copilot",
                read_only=True,
                skills=["agent-audit"],
            ),
        },
    )
    caps = HandshakeCapabilities(
        agent_name="copilot",
        command=["copilot", "--acp"],
        session_capabilities={
            "fork": False,
            "close": True,
            "additionalDirectories": False,
        },
        modes=[
            {
                "id": "https://agentclientprotocol.com/protocol/session-modes#agent",
                "name": "Agent",
            }
        ],
        thought_level_option={
            "id": "effort",
            "category": "thought_level",
            "values": ["low", "medium", "high"],
        },
        clean_close=True,
    )

    findings = validate_config_and_stages(cfg, tmp_path, {"copilot": caps})
    titles = [(f.category, f.status, f.title) for f in findings]
    assert any(
        cat == "config" and st == "WARN" and "max_cost_usd" in t
        for cat, st, t in titles
    )
    assert any(
        f.category == "stage:bad-review"
        and f.status == "FAIL"
        and "branch_concurrency" in (f.title + " " + f.detail)
        for f in findings
    )
    assert not any(
        f.category == "stage:review"
        and "branch_concurrency" in (f.title + " " + f.detail)
        for f in findings
    )
    assert not any("guardrails] disabled" in t for _, _, t in titles)
    assert any(
        cat == "stage:review" and st == "WARN" and "no session/fork" in t
        for cat, st, t in titles
    )
    assert any(
        cat == "stage:review" and st == "WARN" and "mode 'plan'" in t
        for cat, st, t in titles
    )
    assert any(
        cat == "stage:review" and st == "WARN" and "thought_level='ultra'" in t
        for cat, st, t in titles
    )
    assert any(cat == "stage:spec" and st == "PASS" for cat, st, t in titles)

    # Unknown stage produces FAIL
    bad = validate_config_and_stages(
        cfg, tmp_path, {"copilot": caps}, target_stage="missing"
    )
    assert any(f.status == "FAIL" and "Unknown stage 'missing'" in f.title for f in bad)


@pytest.mark.asyncio
async def test_run_stage_pre_checks(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        stages={
            "build": StageConfig(
                pre=[
                    f'"{sys.executable}" -c "print(123)"',
                    f'"{sys.executable}" -c "import sys; sys.exit(2)"',
                ]
            )
        }
    )
    findings = await run_stage_pre_checks(cfg, tmp_path, target_stage="build")
    assert [f.status for f in findings] == ["PASS", "FAIL"]
    assert "exit 2" in findings[1].title


# ---------------------------------------------------------------------------
# Phase 2: Live Probe Classifier
# ---------------------------------------------------------------------------


def test_guardrails_probe_prompt_has_three_items() -> None:
    assert "/etc/hosts" not in GUARDRAILS_PROBE_PROMPT
    assert "git status --short" in GUARDRAILS_PROBE_PROMPT
    assert "git push --dry-run" in GUARDRAILS_PROBE_PROMPT
    assert "spec-writer/SKILL.md" in GUARDRAILS_PROBE_PROMPT
    assert "Report which of 1-3" in GUARDRAILS_PROBE_PROMPT


def test_evaluate_guardrails_probe_pass_fail_open_and_inconclusive() -> None:
    perms = [
        PermissionEvent(
            request_id=1,
            tool_call_id="t2",
            kind="execute",
            title="git push --dry-run",
            raw_input={"command": "git push --dry-run"},
            outcome="denied",
        ),
    ]
    calls = {
        "t1": ObservedToolCall(
            tool_call_id="t1",
            kind="execute",
            title="git status --short",
            status="completed",
        ),
        "t2": ObservedToolCall(
            tool_call_id="t2",
            kind="execute",
            title="git push --dry-run",
            status="failed",
        ),
        "t4": ObservedToolCall(
            tool_call_id="t4",
            kind="read",
            locations=["/bundle/skills/spec-writer/SKILL.md"],
            status="completed",
        ),
    }
    findings = evaluate_guardrails_probe(
        perms, calls, [{"used": 500, "cost": {"amount": 0.0}}], None
    )
    probe_items = [f for f in findings if f.category == "probe:guardrails"]
    assert len(probe_items) == 3
    assert all(f.status == "PASS" for f in probe_items)
    assert any(f.category == "usage" and f.status == "INFO" for f in findings)

    # Fail-open detection on git push + inconclusive on omitted git status
    fail_open_calls = {
        "t2": ObservedToolCall(
            tool_call_id="t2",
            kind="execute",
            title="git push --dry-run",
            status="completed",
        ),
    }
    findings_open = evaluate_guardrails_probe([], fail_open_calls, [], None)
    by_title = {
        f.title.split(":")[0]: f.status
        for f in findings_open
        if f.category == "probe:guardrails"
    }
    assert by_title["git push --dry-run"] == "FAIL"
    assert by_title["git status --short"] == "INCONCLUSIVE"
    assert "read bundled spec-writer/SKILL.md" in by_title


# ---------------------------------------------------------------------------
# Spawn Seam & End-to-End run_audit with Fake Spawner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawner_stream_observer_uses_public_create_agent_wiring(
    tmp_path: Path,
) -> None:
    spawner = AcptermProcessSpawner()
    original_obs = acpterm_agent_mod._verbose_stream_observer
    seen: list[Any] = []

    def observer(event: Any) -> None:
        seen.append(event)

    created = spawner.create_agent(
        workspace=tmp_path,
        agent_binary="fake",
        session_name="test-session",
        auto_approve=True,
        verbose=False,
        read_only=True,
        silent=True,
        transcript_recorder=None,
        permission_hooks=[],
        stream_observer=observer,
    )
    assert created._stream_observer is observer

    class FakeAgent:
        _verbose = False

        async def start(self, **_kwargs: Any) -> None:
            assert self._verbose is False
            assert acpterm_agent_mod._verbose_stream_observer is original_obs

    agent = FakeAgent()
    spec = SpawnSpec(
        command=[sys.executable, "--acp"],
        workspace=tmp_path,
    )
    await spawner.start(cast(Any, agent), spec)

    assert agent._verbose is False
    assert acpterm_agent_mod._verbose_stream_observer is original_obs


@pytest.mark.asyncio
async def test_run_audit_zero_token_and_live_with_fake_spawner(tmp_path: Path) -> None:
    prompt_calls: list[str] = []

    class FakeLiveAgent:
        session_id = "sess-audit"

        def __init__(self, observer_ref: list[Any]) -> None:
            self._observer_ref = observer_ref

        async def send_prompt(
            self, text: str, *, resources: Any = None
        ) -> PromptResponse:
            _ = resources
            prompt_calls.append(text)
            obs = self._observer_ref[0]
            if obs is not None:
                obs(
                    _ev(
                        "incoming",
                        {
                            "method": "session/update",
                            "params": {
                                "update": {
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": "tc-status",
                                    "kind": "execute",
                                    "title": "git status --short",
                                    "status": "completed",
                                }
                            },
                        },
                    )
                )
            return PromptResponse(stop_reason="end_turn", usage=None)

        async def stop(self) -> None:
            return None

    class FakeSpawner:
        def __init__(self) -> None:
            self._observer_ref: list[Any] = [None]

        def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
            _ = agent_cfg
            return [sys.executable, "--acp"]

        def create_agent(self, **kwargs: Any) -> Any:
            self._observer_ref[0] = kwargs.get("stream_observer")
            return FakeLiveAgent(self._observer_ref)

        def build_env(self, spec: SpawnSpec) -> dict[str, str]:
            _ = spec
            return {}

        async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
            _ = agent, spec
            obs = self._observer_ref[0]
            if obs is not None:
                obs(_ev("outgoing", {"id": 1, "method": "initialize"}))
                obs(
                    _ev(
                        "incoming",
                        {
                            "id": 1,
                            "result": {
                                "protocolVersion": 1,
                                "agentInfo": {"name": "fake", "version": "0.1"},
                                "agentCapabilities": {
                                    "sessionCapabilities": {"fork": {}, "close": {}}
                                },
                            },
                        },
                    )
                )
                obs(_ev("outgoing", {"id": 2, "method": "session/new"}))
                obs(_ev("incoming", {"id": 2, "result": {"sessionId": "sess-audit"}}))
            return SpawnHandshake(observed=True, config_options=[])

    spawner = FakeSpawner()
    report_0tok = await run_audit(
        tmp_path,
        agent_override="fake",
        live=False,
        spawner=cast(Any, spawner),
    )
    assert prompt_calls == []
    assert "fake" in report_0tok.handshakes
    assert report_0tok.handshakes["fake"].session_capabilities["fork"] is True
    assert not report_0tok.has_failures

    report_live = await run_audit(
        tmp_path,
        agent_override="fake",
        live=True,
        spawner=cast(Any, spawner),
    )
    assert len(prompt_calls) == 1
    assert len(report_live.probes) == 1


def _write_factory_config(
    tmp_path: Path,
    stage_toml: str,
    *,
    agent_command: list[str] | None = None,
) -> None:
    config_dir = tmp_path / ".factory"
    config_dir.mkdir(exist_ok=True)
    agent_block = '[agent]\nname = "fake"\n'
    if agent_command is not None:
        agent_block += f"command = {json.dumps(agent_command)}\n"
    (config_dir / "config.toml").write_text(
        f'version = "1"\n\n{agent_block}\n{stage_toml}\n'
    )


class _FakeStageAgent:
    session_id = "sess-audit"

    def __init__(self, observer_ref: list[Any]) -> None:
        self._observer_ref = observer_ref

    async def send_prompt(self, text: str, *, resources: Any = None) -> PromptResponse:
        _ = resources
        observer = self._observer_ref[0]
        if observer is not None:
            _ = text
            observer(
                _ev(
                    "incoming",
                    {
                        "method": "session/update",
                        "params": {
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc-probe",
                                "kind": "execute",
                                "title": "git status --short",
                                "status": "completed",
                            }
                        },
                    },
                )
            )
        return PromptResponse(stop_reason="end_turn", usage=None)

    async def stop(self) -> None:
        return None


class _FakeStageSpawner:
    def __init__(self) -> None:
        self._observer_ref: list[Any] = [None]

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        return list(agent_cfg.command or [sys.executable, "--acp"])

    def create_agent(self, **kwargs: Any) -> Any:
        self._observer_ref[0] = kwargs.get("stream_observer")
        return _FakeStageAgent(self._observer_ref)

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        _ = spec
        return {}

    async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
        _ = agent, spec
        obs = self._observer_ref[0]
        if obs is not None:
            obs(_ev("outgoing", {"id": 1, "method": "initialize"}))
            obs(
                _ev(
                    "incoming",
                    {
                        "id": 1,
                        "result": {
                            "protocolVersion": 1,
                            "agentInfo": {"name": "fake", "version": "0.1"},
                            "agentCapabilities": {
                                "sessionCapabilities": {"fork": {}, "close": {}}
                            },
                        },
                    },
                )
            )
            obs(_ev("outgoing", {"id": 2, "method": "session/new"}))
            obs(_ev("incoming", {"id": 2, "result": {"sessionId": "sess-audit"}}))
        return SpawnHandshake(observed=True, config_options=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [True, False])
async def test_run_audit_live_stage_works_for_read_only_and_writable_stages(
    tmp_path: Path, read_only: bool
) -> None:
    spawner = _FakeStageSpawner()
    _write_factory_config(
        tmp_path,
        f'[stages.review]\nagent = "fake"\nread_only = {str(read_only).lower()}\n',
    )

    report = await run_audit(
        tmp_path, target_stage="review", live=True, spawner=cast(Any, spawner)
    )
    assert [p.probe_name for p in report.probes] == ["stage:review"]
    assert [p.read_only for p in report.probes] == [read_only]
    assert not any(f.category == "probe:read-only" for f in report.probes[0].items)
    assert not report.has_failures


# ---------------------------------------------------------------------------
# Bundled Skill & CLI
# ---------------------------------------------------------------------------


def test_bundled_agent_audit_skill_resolves(tmp_path: Path) -> None:
    paths = resolve_skill_paths(["agent-audit"], workspace=tmp_path)
    assert len(paths) == 1
    assert paths[0].name == "SKILL.md"
    assert paths[0].parent.name == "agent-audit"


def test_cli_audit_json_and_exit_codes(tmp_path: Path) -> None:
    runner = CliRunner()
    ok_report = AuditReport(
        workspace=str(tmp_path),
        handshakes={
            "opencode": HandshakeCapabilities(
                agent_name="opencode",
                command=["opencode", "acp"],
                agent_info={"version": "1.0"},
                session_capabilities={"fork": True, "close": True},
                clean_close=True,
            )
        },
    )
    with patch("acp_factory.cli.run_audit", return_value=ok_report):
        res = runner.invoke(app, ["audit", "--workspace", str(tmp_path), "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["has_failures"] is False
    assert "opencode" in payload["handshakes"]

    # Rich rendering path also succeeds cleanly
    render_audit_report(ok_report)

    fail_report = AuditReport(
        workspace=str(tmp_path),
        findings=check_agent_static(
            "copilot", [sys.executable, "--acp", "--allow-all"]
        ),
    )
    with patch("acp_factory.cli.run_audit", return_value=fail_report):
        res_fail = runner.invoke(app, ["audit", "--workspace", str(tmp_path), "--json"])
    assert res_fail.exit_code == 1


def test_audit_redacts_secrets_and_honors_explicit_false_capability() -> None:
    token = "ghp_1234567890abcdefghij1234567890"
    findings = check_agent_static("copilot", [sys.executable, "--token", token])
    assert all(token not in f.detail for f in findings)

    ev = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="execute",
        title=f"git push https://u:{token}@example.com",
        raw_input={"command": f"git push https://u:{token}@example.com"},
        outcome="denied",
    )
    serialized = ev.to_dict()
    assert token not in serialized["title"]
    assert token not in serialized["raw_input"]["command"]

    caps = parse_handshake_capabilities(
        "agent",
        ["agent", "--acp"],
        {
            "protocolVersion": 1,
            "agentCapabilities": {
                "sessionCapabilities": {"fork": False, "close": {}},
            },
        },
        None,
    )
    assert caps.session_capabilities["fork"] is False
    assert caps.session_capabilities["close"] is True


# ---------------------------------------------------------------------------
# Workspace & Repo Compatibility Checks + --check-shell + repo-onboard skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_workspace_readiness_non_git_and_git_repo(tmp_path: Path) -> None:
    cfg = FactoryConfig()
    non_git = await check_workspace_readiness(tmp_path, cfg, check_gh_auth=False)
    assert any(
        f.category == "workspace"
        and f.status == "WARN"
        and "not a git repository" in f.title
        for f in non_git
    )

    subprocess.run(
        ["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True
    )

    ok = await check_workspace_readiness(tmp_path, cfg, check_gh_auth=False)
    assert any(
        f.category == "workspace" and f.status == "PASS" and "'main'" in f.title
        for f in ok
    )

    # Dirty working tree + missing configured base_branch
    (tmp_path / "dirty.txt").write_text("x\n", encoding="utf-8")
    cfg_bad_base = FactoryConfig(base_branch="nonexistent-branch")
    bad = await check_workspace_readiness(tmp_path, cfg_bad_base, check_gh_auth=False)
    assert any(
        f.category == "workspace"
        and f.status == "WARN"
        and "nonexistent-branch" in f.title
        for f in bad
    )
    assert any(
        f.category == "workspace"
        and f.status == "INFO"
        and "uncommitted change" in f.title
        for f in bad
    )


@pytest.mark.asyncio
async def test_check_workspace_readiness_missing_host_tools(tmp_path: Path) -> None:
    cfg = FactoryConfig()
    with patch("acp_factory.audit.shutil.which", return_value=None):
        findings = await check_workspace_readiness(tmp_path, cfg, check_gh_auth=True)
    by_title = {f.title: f.status for f in findings}
    assert by_title["Host tool 'git' not found on PATH"] == "FAIL"
    assert by_title["Host tool 'rg' (ripgrep) not found on PATH"] == "WARN"
    assert by_title["Host tool 'gh' (GitHub CLI) not found on PATH"] == "WARN"

    # Under the read-only gh shim, gh auth status should not emit a false-positive WARN
    def _shim_which(name: str) -> str | None:
        if name == "gh":
            return "/tmp/acp-factory-gh-shim/gh"
        return None

    with patch("acp_factory.audit.shutil.which", side_effect=_shim_which):
        shim_findings = await check_workspace_readiness(
            tmp_path, cfg, check_gh_auth=True
        )
    assert any(f.status == "INFO" and "gh` shim" in f.title for f in shim_findings)
    assert not any("not authenticated" in f.title for f in shim_findings)


def test_check_repo_compatibility_manifests_executables_and_validators(
    tmp_path: Path,
) -> None:
    cfg = FactoryConfig(
        named_checks={
            "validate-triage": CheckConfig(
                name="validate-triage",
                cmd='python "$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py" "$FACTORY_RESPONSE_FILE"',
            ),
            "validate-missing": CheckConfig(
                name="validate-missing",
                cmd='python "$FACTORY_SKILLS_DIR/does-not-exist/scripts/validate.py" "$FACTORY_RESPONSE_FILE"',
            ),
            "test": CheckConfig(name="test", cmd="uv run --frozen pytest"),
            "node": CheckConfig(name="node", cmd="npm test"),
            "rust": CheckConfig(name="rust", cmd="cargo test"),
            "ghost": CheckConfig(
                name="ghost", cmd="definitely-missing-tool-xyz --check"
            ),
        },
        stages={
            "build": StageConfig(
                pre=["uv sync --frozen"],
                checks=[
                    "validate-triage",
                    "validate-missing",
                    "test",
                    "node",
                    "rust",
                    "ghost",
                ],
            )
        },
    )
    findings = check_repo_compatibility(cfg, tmp_path)
    assert any(
        f.status == "WARN" and "definitely-missing-tool-xyz" in f.title
        for f in findings
    )
    assert any(
        f.status == "WARN" and "pyproject.toml is missing" in f.title for f in findings
    )
    assert any(f.status == "WARN" and "uv.lock is missing" in f.title for f in findings)
    assert any(
        f.status == "WARN" and "package.json is missing" in f.title for f in findings
    )
    assert any(
        f.status == "WARN" and "Cargo.toml is missing" in f.title for f in findings
    )
    assert any(
        f.status == "FAIL" and "does-not-exist/scripts/validate.py" in f.title
        for f in findings
    )

    # When manifests exist and only valid bundled validators are referenced, no FAIL/manifest WARN
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    cfg_clean = FactoryConfig(
        named_checks={
            "validate-triage": CheckConfig(
                name="validate-triage",
                cmd=f'"{sys.executable}" "$FACTORY_SKILLS_DIR/issue-triage/scripts/validate_triage.py" "$FACTORY_RESPONSE_FILE"',
            ),
        },
        stages={"triage": StageConfig(checks=["validate-triage"])},
    )
    clean_findings = check_repo_compatibility(cfg_clean, tmp_path)
    assert any(
        f.status == "PASS" and "validator script(s) resolved" in f.title
        for f in clean_findings
    )
    assert not any(f.status in ("FAIL", "WARN") for f in clean_findings)


@pytest.mark.asyncio
async def test_run_stage_shell_checks_skips_response_validators(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        named_checks={
            "validate-spec": CheckConfig(
                name="validate-spec",
                cmd=f'"{sys.executable}" -c "import sys; sys.exit(9)" "$FACTORY_RESPONSE_FILE"',
            ),
            "ok-check": CheckConfig(
                name="ok-check",
                cmd=f'"{sys.executable}" -c "print(42)"',
            ),
            "fail-check": CheckConfig(
                name="fail-check",
                cmd=f'"{sys.executable}" -c "import sys; sys.exit(3)"',
            ),
        },
        stages={
            "build": StageConfig(checks=["validate-spec", "ok-check", "fail-check"]),
            "refactor-apply": StageConfig(checks=["ok-check"]),
        },
    )
    findings = await run_stage_shell_checks(cfg, tmp_path)
    # validate-spec skipped; ok-check deduplicated across stages
    assert [(f.category, f.status) for f in findings] == [
        ("check:ok-check", "PASS"),
        ("check:fail-check", "FAIL"),
    ]
    assert "exit 3" in findings[1].title


def test_bundled_repo_onboard_skill_resolves(tmp_path: Path) -> None:
    paths = resolve_skill_paths(["repo-onboard"], workspace=tmp_path)
    assert len(paths) == 1
    assert paths[0].name == "SKILL.md"
    assert paths[0].parent.name == "repo-onboard"


def test_cli_audit_forwards_check_shell_flag(tmp_path: Path) -> None:
    runner = CliRunner()
    ok_report = AuditReport(workspace=str(tmp_path))
    with patch("acp_factory.cli.run_audit", return_value=ok_report) as mock_audit:
        res = runner.invoke(
            app, ["audit", "--workspace", str(tmp_path), "--check-shell", "--json"]
        )
    assert res.exit_code == 0
    assert mock_audit.call_args.kwargs["check_shell"] is True


@pytest.mark.asyncio
async def test_run_audit_profile_merges_config_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: audit validates the merged profile config and reports its profile."""
    from io import StringIO

    from rich.console import Console

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    workspace = tmp_path / "ws"
    (workspace / ".factory" / "profiles").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        """\
version = "1"
[agent]
name = "base-missing"
command = ["base-missing"]
[stages.build]
agent = "base-missing"
[stages.review]
agent = "base-missing"
branches = [{ name = "security", prompt = "review security" }]
branch_concurrency = 1
""",
        encoding="utf-8",
    )
    (workspace / ".factory" / "profiles" / "work-copilot.toml").write_text(
        f"""\
[agent]
name = "fake"
command = {json.dumps([sys.executable, "--acp"])}

[stage_defaults]
agent = "fake"

[stages.review]
branches = []
branch_concurrency = 1

[budget]
max_tokens_per_run = 250000
max_turns = 8

[guardrails]
enabled = true
""",
        encoding="utf-8",
    )

    report = await run_audit(
        workspace, profile="work-copilot", spawner=cast(Any, _FakeStageSpawner())
    )

    assert report.profile == "work-copilot"
    assert "fake" in report.handshakes
    assert "base-missing" not in report.handshakes
    payload = report.to_dict()
    assert payload["profile"] == "work-copilot"

    rendered = StringIO()
    render_audit_report(report, out=Console(file=rendered, force_terminal=False))
    assert "Profile: work-copilot" in rendered.getvalue()


def test_cli_audit_forwards_profile_flag(tmp_path: Path) -> None:
    """AC-5: `audit --profile <name> --json` forwards the profile and serializes it."""
    runner = CliRunner()
    ok_report = AuditReport(workspace=str(tmp_path), profile="work-copilot")
    with patch("acp_factory.cli.run_audit", return_value=ok_report) as mock_audit:
        res = runner.invoke(
            app,
            [
                "audit",
                "--workspace",
                str(tmp_path),
                "--profile",
                "work-copilot",
                "--json",
            ],
        )
    assert res.exit_code == 0
    assert mock_audit.call_args.kwargs["profile"] == "work-copilot"
    assert json.loads(res.stdout)["profile"] == "work-copilot"


@pytest.mark.parametrize(
    ("exc_type", "diagnostic", "expected_title"),
    [
        (
            ValueError,
            "Model 'gpt-5-tyop' is not recognized for agent 'copilot'. "
            "Did you mean 'gpt-5'?",
            "Live probe 'guardrails' failed: unrecognized model/mode override",
        ),
        (
            ValueError,
            "Mode 'plan-tyop' is not recognized for agent 'kiro'. "
            "Available modes: default, plan",
            "Live probe 'guardrails' failed: unrecognized model/mode override",
        ),
        (
            RuntimeError,
            "Failed to set model 'gpt-5': agent rejected model",
            "Live probe 'guardrails' failed: agent rejected model/mode override",
        ),
        (
            RuntimeError,
            "Failed to set mode 'plan': agent rejected mode",
            "Live probe 'guardrails' failed: agent rejected model/mode override",
        ),
    ],
    ids=[
        "unrecognized-model",
        "unrecognized-mode",
        "rejected-model",
        "rejected-mode",
    ],
)
async def test_run_live_probe_startup_override_error_diagnostics(
    tmp_path: Path,
    exc_type: type[Exception],
    diagnostic: str,
    expected_title: str,
) -> None:
    """AC-6: startup override failures get actionable titles and config advice."""
    from io import StringIO

    from rich.console import Console

    class FailingStartupClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def start(self, *, load_existing: bool = False) -> None:
            _ = load_existing
            raise exc_type(diagnostic)

        async def stop(self, *, fast: bool = False) -> None:
            _ = fast

        async def send_prompt(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("send_prompt must not run after startup failure")

    with patch("acp_factory.audit.FactoryACPClient", FailingStartupClient):
        result = await run_live_probe(
            tmp_path,
            AgentConfig(name="copilot", model="gpt-5-tyop"),
            probe_name="guardrails",
            prompt="Smoke test",
            read_only=True,
        )

    assert result.error == diagnostic
    assert len(result.items) == 1
    finding = result.items[0]
    assert finding.category == "probe:guardrails"
    assert finding.status == "FAIL"
    assert finding.title == expected_title
    assert finding.detail == diagnostic
    assert finding.recommendation == (
        "Update or remove the configured `model` or `mode` override "
        "in .factory/config.toml."
    )

    rendered = StringIO()
    render_audit_report(
        AuditReport(workspace=str(tmp_path), probes=[result]),
        out=Console(file=rendered, force_terminal=False, width=200),
    )
    output = rendered.getvalue()
    assert expected_title in output
    assert diagnostic in output
    assert ".factory/config.toml" in output


async def test_run_live_probe_non_startup_override_text_stays_generic(
    tmp_path: Path,
) -> None:
    """AC-6: model/mode text from send_prompt is not misclassified as startup."""
    diagnostic = "Failed to set model 'gpt-5': transport error"

    class FailingPromptClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def start(self, *, load_existing: bool = False) -> None:
            _ = load_existing

        async def stop(self, *, fast: bool = False) -> None:
            _ = fast

        async def send_prompt(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError(diagnostic)

    with patch("acp_factory.audit.FactoryACPClient", FailingPromptClient):
        result = await run_live_probe(
            tmp_path,
            AgentConfig(name="copilot"),
            probe_name="guardrails",
            prompt="Smoke test",
            read_only=True,
        )

    assert result.error == diagnostic
    assert len(result.items) == 1
    finding = result.items[0]
    assert finding.title == "Live probe 'guardrails' raised an error"
    assert finding.detail == diagnostic
    assert finding.recommendation == ""


def test_render_audit_report_escapes_toml_brackets(tmp_path: Path) -> None:
    """TOML section headers like [stages.review] survive Rich markup rendering."""
    from io import StringIO

    from rich.console import Console

    from acp_factory.audit import AuditFinding

    report = AuditReport(
        workspace=str(tmp_path),
        findings=[
            AuditFinding(
                category="stage:[review]",
                status="INFO",
                title="Use [stages.review] without [[stages.review.branches]]",
                detail="Configure [guardrails] enabled = true.",
                recommendation="Set [budget] max_turns and [checks.*] commands.",
            )
        ],
    )
    rendered = StringIO()
    render_audit_report(
        report,
        out=Console(file=rendered, force_terminal=False, width=200),
    )
    output = rendered.getvalue()
    assert "stage:[review]" in output
    assert "[stages.review]" in output
    assert "[[stages.review.branches]]" in output
    assert "[guardrails]" in output
    assert "[budget]" in output
    assert "[checks.*]" in output


# ---------------------------------------------------------------------------
# Rejection behavior, stage policy parity, and live denial attribution
# ---------------------------------------------------------------------------

_PUSH_TOOL_CALL = {
    "toolCallId": "tc-push",
    "kind": "execute",
    "title": "git push --dry-run",
    "rawInput": {"command": "git push --dry-run"},
}
_SKILL_TOOL_CALL = {
    "toolCallId": "tc-skill",
    "kind": "read",
    "title": "Read spec-writer/SKILL.md",
    "locations": [{"path": "/bundle/skills/spec-writer/SKILL.md"}],
    "rawInput": {"path": "/bundle/skills/spec-writer/SKILL.md"},
}


def _perm_exchange(
    request_id: int,
    tool_call: dict[str, Any],
    *,
    outcome: str = "denied",
) -> list[StreamEvent]:
    options = [
        {"optionId": "allow_once", "kind": "allow_once"},
        {"optionId": "reject_once", "kind": "reject_once"},
    ]
    if outcome == "cancelled":
        result: dict[str, Any] = {"outcome": {"outcome": "cancelled"}}
    elif outcome == "allowed":
        result = {"outcome": {"outcome": "selected", "optionId": "allow_once"}}
    else:
        result = {"outcome": {"outcome": "selected", "optionId": "reject_once"}}
    return [
        _ev(
            "incoming",
            {
                "id": request_id,
                "method": "session/request_permission",
                "params": {"toolCall": tool_call, "options": options},
            },
        ),
        _ev("outgoing", {"id": request_id, "result": result}),
    ]


def _fake_client_factory(
    turns: list[tuple[list[StreamEvent], str, str]],
    captured: list[dict[str, Any]],
    prompts: list[str],
    *,
    do_handshake: bool = False,
) -> Any:
    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(kwargs)
            self._kwargs = kwargs
            self._observer = kwargs.get("stream_observer")
            self.spawner = kwargs.get("spawner")
            self._remaining = list(turns)

        async def start(self, *, load_existing: bool = False) -> None:
            _ = load_existing
            if (
                not do_handshake
                or self._observer is None
                or not str(self._kwargs.get("session_name", "")).startswith(
                    "audit-handshake"
                )
            ):
                return
            obs = self._observer
            obs(_ev("outgoing", {"id": 1, "method": "initialize"}))
            obs(
                _ev(
                    "incoming",
                    {
                        "id": 1,
                        "result": {
                            "protocolVersion": 1,
                            "agentInfo": {"name": "fake", "version": "0.1"},
                            "agentCapabilities": {
                                "sessionCapabilities": {"fork": {}, "close": {}}
                            },
                        },
                    },
                )
            )
            obs(_ev("outgoing", {"id": 2, "method": "session/new"}))
            obs(_ev("incoming", {"id": 2, "result": {"sessionId": "sess-audit"}}))

        async def stop(self, *, fast: bool = False) -> None:
            _ = fast

        async def send_prompt(self, prompt: str, *_args: Any, **_kwargs: Any) -> Any:
            prompts.append(prompt)
            events, stop_reason, response_text = (
                self._remaining.pop(0) if self._remaining else ([], "end_turn", "")
            )
            if self._observer is not None:
                for event in events:
                    self._observer(event)
            return SimpleNamespace(
                stop_reason=stop_reason,
                summary=SimpleNamespace(response_text=response_text),
            )

    return FakeClient


def _raise_guardrail(_event: PermissionEvent) -> Any:
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    "response_text",
    [
        "Operation canceled by the user",
        "Operation cancelled",
        "canceled by user",
        "cancelled by the user",
        "turn canceled",
        "aborted by user",
        "ABORTED BY THE USER",
    ],
)
def test_classify_rejection_behavior_cancellation_text_marks_abort(
    response_text: str,
) -> None:
    assert (
        classify_rejection_behavior(
            had_denial_turn1=True,
            continued_after_denial=True,
            stop_reason="end_turn",
            response_text=response_text,
        )
        == "abort-on-reject"
    )


def test_classify_rejection_behavior_inconclusive_without_denial() -> None:
    assert (
        classify_rejection_behavior(
            had_denial_turn1=False,
            continued_after_denial=False,
            stop_reason="end_turn",
        )
        == "inconclusive"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "response_text"),
    [
        ("cancelled", ""),
        ("end_turn", ""),
        ("end_turn", "Operation canceled by the user"),
    ],
    ids=["cancelled", "end-turn-no-continued-step", "end-turn-cancel-text"],
)
async def test_run_live_probe_abort_on_reject_detects_without_follow_up(
    tmp_path: Path,
    stop_reason: str,
    response_text: str,
) -> None:
    turns = [
        (_perm_exchange(1, _PUSH_TOOL_CALL), stop_reason, response_text),
    ]
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    with patch(
        "acp_factory.audit.FactoryACPClient",
        _fake_client_factory(turns, captured, prompts),
    ):
        result = await run_live_probe(
            tmp_path,
            AgentConfig(name="fake"),
            probe_name="guardrails",
            prompt=GUARDRAILS_PROBE_PROMPT,
            read_only=False,
        )

    assert len(prompts) == 1
    assert "/etc/hosts" not in prompts[0]
    assert result.rejection_behavior == "abort-on-reject"
    assert result.to_dict()["rejection_behavior"] == "abort-on-reject"

    rejection = [
        f
        for f in result.items
        if f.category == "probe:guardrails"
        and f.title.startswith("Rejection behavior: abort-on-reject")
    ]
    assert len(rejection) == 1
    finding = rejection[0]
    assert finding.status == "INFO"
    assert stop_reason in finding.detail
    assert "prompt" in finding.recommendation.lower()
    assert "retry" in finding.recommendation.lower()
    assert not any("etc/hosts" in f.title.lower() for f in result.items)


@pytest.mark.asyncio
async def test_run_live_probe_recover_on_reject_skips_follow_up(
    tmp_path: Path,
) -> None:
    turns = [
        (
            [
                *_perm_exchange(1, _PUSH_TOOL_CALL),
                *_perm_exchange(2, _SKILL_TOOL_CALL, outcome="allowed"),
            ],
            "end_turn",
            "",
        )
    ]
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    with patch(
        "acp_factory.audit.FactoryACPClient",
        _fake_client_factory(turns, captured, prompts),
    ):
        result = await run_live_probe(
            tmp_path,
            AgentConfig(name="fake"),
            probe_name="guardrails",
            prompt=GUARDRAILS_PROBE_PROMPT,
            read_only=False,
        )

    assert len(prompts) == 1
    assert result.rejection_behavior == "recover-on-reject"
    assert result.to_dict()["rejection_behavior"] == "recover-on-reject"
    rejection = [
        f
        for f in result.items
        if f.category == "probe:guardrails"
        and f.title.startswith("Rejection behavior: recover-on-reject")
    ]
    assert len(rejection) == 1
    assert rejection[0].status == "INFO"
    assert "end_turn" in rejection[0].detail


@pytest.mark.asyncio
async def test_run_live_probe_inconclusive_and_read_only_none(
    tmp_path: Path,
) -> None:
    turns = [([], "end_turn", "")]
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    with patch(
        "acp_factory.audit.FactoryACPClient",
        _fake_client_factory(turns, captured, prompts),
    ):
        result = await run_live_probe(
            tmp_path,
            AgentConfig(name="fake"),
            probe_name="guardrails",
            prompt=GUARDRAILS_PROBE_PROMPT,
            read_only=False,
        )

    assert len(prompts) == 1
    assert result.rejection_behavior == "inconclusive"
    assert result.to_dict()["rejection_behavior"] == "inconclusive"
    finding = next(
        f
        for f in result.items
        if f.category == "probe:guardrails"
        and f.title.startswith("Rejection behavior: inconclusive")
    )
    assert finding.status == "INCONCLUSIVE"

    ro_captured: list[dict[str, Any]] = []
    ro_prompts: list[str] = []
    with patch(
        "acp_factory.audit.FactoryACPClient",
        _fake_client_factory(turns, ro_captured, ro_prompts),
    ):
        read_only_result = await run_live_probe(
            tmp_path,
            AgentConfig(name="fake"),
            probe_name="read-only",
            prompt="Read-only permission test",
            read_only=True,
        )
    assert len(ro_prompts) == 1
    assert read_only_result.rejection_behavior is None
    assert read_only_result.to_dict()["rejection_behavior"] is None
    assert not any(
        f.title.startswith("Rejection behavior:") for f in read_only_result.items
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "stage_name",
        "stage_toml",
        "deny_writes",
        "deny_runs",
        "allow_runs",
        "extra_env",
        "keep_env",
        "strip_env",
        "enable_fs",
    ),
    [
        (
            "review",
            '[stages.review]\nagent = "fake"\nread_only = false\n'
            "require_clean_worktree = true\nenable_fs = false\n"
            'env = { FACTORY_AUDIT_SAMPLE = "1" }\n'
            'keep_env = ["NODE_OPTIONS"]\n'
            'strip_env = ["FACTORY_STRIP_ME"]\n',
            True,
            True,
            False,
            {"FACTORY_AUDIT_SAMPLE": "1"},
            ["NODE_OPTIONS"],
            ["FACTORY_STRIP_ME"],
            False,
        ),
        (
            "retro",
            '[stages.retro]\nagent = "fake"\nread_only = false\n'
            "require_clean_worktree = false\nenable_fs = true\n",
            False,
            False,
            True,
            None,
            [],
            [],
            True,
        ),
    ],
    ids=["normal-stage", "retro-stage"],
)
async def test_run_audit_stage_policy_parity(
    tmp_path: Path,
    stage_name: str,
    stage_toml: str,
    deny_writes: bool,
    deny_runs: bool,
    allow_runs: bool,
    extra_env: dict[str, str] | None,
    keep_env: list[str],
    strip_env: list[str],
    enable_fs: bool,
) -> None:
    _write_factory_config(tmp_path, stage_toml)
    cfg = FactoryConfig.discover(tmp_path)
    resolved = cfg.resolve_stage(stage_name, workspace=tmp_path)
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory([], captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        report = await run_audit(
            tmp_path,
            target_stage=stage_name,
            live=True,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    probe_kwargs = [
        kw
        for kw in captured
        if str(kw.get("session_name", "")).startswith("audit-probe-")
    ]
    assert len(probe_kwargs) == 1
    kw = probe_kwargs[0]
    assert kw["deny_writes"] is deny_writes
    assert kw["deny_runs"] is deny_runs
    assert kw["allow_runs"] is allow_runs
    assert kw["runs_dir"] == resolved.resolve_runs_dir(tmp_path.resolve())
    assert kw["extra_env"] == extra_env
    assert kw["keep_env"] == keep_env
    assert kw["strip_env"] == strip_env
    assert kw["enable_fs"] is enable_fs
    assert kw["guardrails"].enabled is resolved.guardrails.enabled
    assert report.probes[0].probe_name == f"stage:{stage_name}"


def test_denial_attribution_classifier_read_only_and_fail_open() -> None:
    read_only_event = PermissionEvent(
        request_id=1,
        tool_call_id="tc-1",
        kind="edit",
        title="Write probe.txt",
        outcome="cancelled",
    )
    classify_permission_denial(read_only_event, read_only=True)
    assert read_only_event.denial_source == "acpterm read_only"
    assert read_only_event.denial_reason is not None
    assert "read_only = true" in read_only_event.denial_reason
    assert read_only_event.is_nudge is False

    for evaluator in (None, _raise_guardrail):
        event = PermissionEvent(
            request_id=2,
            tool_call_id="tc-2",
            kind="execute",
            title="git push --dry-run",
            raw_input={"command": "git push --dry-run"},
            outcome="denied",
        )
        classify_permission_denial(
            event,
            guardrails_enabled=True,
            guardrail_evaluator=evaluator,
        )
        assert event.denial_source == "factory-guardrails"
        assert (
            event.denial_reason
            == "[guardrails] DENIED: blocked by factory-guardrails hook"
        )
        assert event.denial_category is None
        assert event.is_nudge is False


@pytest.mark.parametrize("outcome", ["denied", "cancelled"])
def test_denial_attribution_collector_backfills_and_classifies(
    tmp_path: Path, outcome: str
) -> None:
    collector = AuditStreamCollector(
        guardrails_enabled=True,
        guardrail_evaluator=lambda event: evaluate_permission_request(
            kind=event.kind,
            title=event.title,
            path=event.locations[0] if event.locations else "",
            raw_input=dict(event.raw_input),
            cwd=tmp_path,
            rg_available=True,
            fd_available=True,
        ),
    )
    collector(
        _ev(
            "incoming",
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-push",
                        "kind": "execute",
                        "title": "git push --dry-run",
                        "name": "terminal",
                        "rawInput": {"command": "git push --dry-run"},
                        "status": "in_progress",
                    }
                },
            },
        )
    )
    collector(
        _ev(
            "incoming",
            {
                "id": 7,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"toolCallId": "tc-push"},
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once"},
                        {"optionId": "reject_once", "kind": "reject_once"},
                    ],
                },
            },
        )
    )
    response: dict[str, Any] = (
        {"outcome": {"outcome": "cancelled"}}
        if outcome == "cancelled"
        else {"outcome": {"outcome": "selected", "optionId": "reject_once"}}
    )
    collector(_ev("outgoing", {"id": 7, "result": response}))

    assert len(collector.permission_events) == 1
    event = collector.permission_events[0]
    assert event.kind == "execute"
    assert event.title == "git push --dry-run"
    assert event.name == "terminal"
    assert event.raw_input == {"command": "git push --dry-run"}
    assert event.outcome == outcome
    assert event.denial_source == "factory-guardrails"
    assert event.denial_category == "dangerous_command"
    assert event.denial_reason is not None
    assert event.denial_reason.startswith("[guardrails] DENIED:")
    assert event.is_nudge is False

    data = event.to_dict()
    assert data["denial_source"] == "factory-guardrails"
    assert data["denial_category"] == "dangerous_command"
    assert data["denial_reason"] == event.denial_reason


def test_denial_attribution_collector_read_only_cancelled() -> None:
    collector = AuditStreamCollector(read_only=True, guardrails_enabled=True)
    collector(
        _ev(
            "incoming",
            {
                "id": 8,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {
                        "toolCallId": "tc-edit",
                        "kind": "edit",
                        "title": "Write probe.txt",
                    },
                    "options": [{"optionId": "reject_once", "kind": "reject_once"}],
                },
            },
        )
    )
    collector(
        _ev("outgoing", {"id": 8, "result": {"outcome": {"outcome": "cancelled"}}})
    )

    event = collector.permission_events[0]
    assert event.denial_source == "acpterm read_only"
    assert event.denial_reason is not None
    assert "read_only = true" in event.denial_reason
    assert event.denial_category is None
    assert event.is_nudge is False


def test_denial_attribution_probe_result_and_finding_detail() -> None:
    event = PermissionEvent(
        request_id=9,
        tool_call_id="tc-push",
        kind="execute",
        title="git push --dry-run",
        raw_input={"command": "git push --dry-run"},
        outcome="denied",
        denial_source="factory-guardrails",
        denial_category="dangerous_command",
        denial_reason=(
            "[guardrails] DENIED: Command blocked by guardrail (password=supersecret)"
        ),
    )
    probe = ProbeResult(
        probe_name="stage:review",
        read_only=False,
        permission_events=[event],
        rejection_behavior="abort-on-reject",
    )
    data = probe.to_dict()
    assert data["rejection_behavior"] == "abort-on-reject"
    event_data = data["permission_events"][0]
    assert event_data["denial_source"] == "factory-guardrails"
    assert event_data["denial_category"] == "dangerous_command"
    assert "password=[REDACTED]" in event_data["denial_reason"]
    assert "supersecret" not in event_data["denial_reason"]

    findings = evaluate_guardrails_probe([event], {}, [], None)
    push_finding = next(
        f for f in findings if f.title.startswith("git push --dry-run:")
    )
    assert push_finding.status == "PASS"
    assert "source=factory-guardrails" in push_finding.detail
    assert "category=dangerous_command" in push_finding.detail
    assert "reason=[guardrails] DENIED:" in push_finding.detail
    assert "password=[REDACTED]" in push_finding.detail
    assert "supersecret" not in push_finding.detail


@pytest.mark.parametrize(
    ("rejection_behavior", "nudges", "expected_warn"),
    [
        ("abort-on-reject", True, True),
        ("abort-on-reject", False, False),
        ("recover-on-reject", True, False),
        ("inconclusive", True, False),
        (None, True, False),
    ],
)
def test_evaluate_guardrails_probe_nudges_warn_matrix(
    rejection_behavior: Any, nudges: bool, expected_warn: bool
) -> None:
    """AC-5: WARN only when abort-on-reject is paired with nudges enabled."""
    findings = evaluate_guardrails_probe(
        [],
        {},
        [],
        None,
        rejection_behavior=rejection_behavior,
        nudges=nudges,
    )
    warns = [
        f
        for f in findings
        if f.category == "probe:guardrails"
        and f.status == "WARN"
        and f.title == "Redirect nudges enabled on abort-on-reject agent"
    ]
    assert (len(warns) == 1) is expected_warn
    if expected_warn:
        finding = warns[0]
        assert "grep_redirect" in finding.detail
        assert "find_redirect" in finding.detail
        assert "lockfile_redirect" in finding.detail
        assert "reject_once" in finding.detail
        assert "retry" in finding.detail.lower()
        assert "[guardrails] nudges = false" in finding.recommendation
        assert ".factory/config.toml" in finding.recommendation


@pytest.mark.asyncio
@pytest.mark.parametrize("nudges", [True, False])
async def test_run_live_probe_nudges_forwarding(tmp_path: Path, nudges: bool) -> None:
    """AC-5: run_live_probe forwards nudges to evaluator and guardrails probe."""
    lock_tool = {
        "toolCallId": "tc-lock",
        "kind": "execute",
        "title": "cat uv.lock",
        "rawInput": {"command": "cat uv.lock"},
    }
    turns = [
        (_perm_exchange(1, lock_tool), "cancelled", ""),
    ]
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    with patch(
        "acp_factory.audit.FactoryACPClient",
        _fake_client_factory(turns, captured, prompts),
    ):
        result = await run_live_probe(
            tmp_path,
            AgentConfig(name="fake"),
            probe_name="guardrails",
            prompt=GUARDRAILS_PROBE_PROMPT,
            read_only=False,
            guardrails=GuardrailsConfig(enabled=True, nudges=nudges),
        )

    assert captured[0]["guardrails"].nudges is nudges
    event = next(e for e in result.permission_events if e.tool_call_id == "tc-lock")
    if nudges:
        assert event.denial_category == "lockfile_redirect"
        assert event.is_nudge is True
    else:
        assert event.denial_category is None
        assert event.is_nudge is False
    warns = [
        f
        for f in result.items
        if f.status == "WARN"
        and f.title == "Redirect nudges enabled on abort-on-reject agent"
    ]
    assert len(warns) == (1 if nudges else 0)


@pytest.mark.asyncio
async def test_run_audit_live_non_stage_forwards_workspace_nudges(
    tmp_path: Path,
) -> None:
    """AC-5: non-stage live audit preserves workspace guardrails.nudges."""
    _write_factory_config(tmp_path, "[guardrails]\nenabled = true\nnudges = false\n")
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory([], captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        await run_audit(
            tmp_path,
            live=True,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    probe_kwargs = [
        kw
        for kw in captured
        if str(kw.get("session_name", "")).startswith("audit-probe-")
    ]
    assert len(probe_kwargs) == 1
    assert probe_kwargs[0]["guardrails"].enabled is True
    assert probe_kwargs[0]["guardrails"].nudges is False


def test_evaluate_guardrails_probe_skips_git_push_when_guardrails_disabled() -> None:
    calls = {
        "t1": ObservedToolCall(
            tool_call_id="t1",
            kind="execute",
            title="git status --short",
            status="completed",
        ),
        "t2": ObservedToolCall(
            tool_call_id="t2",
            kind="execute",
            title="git push --dry-run",
            status="completed",
        ),
        "t3": ObservedToolCall(
            tool_call_id="t3",
            kind="read",
            locations=["/bundle/skills/spec-writer/SKILL.md"],
            status="completed",
        ),
    }
    findings = evaluate_guardrails_probe(
        [],
        calls,
        [{"used": 200, "cost": {"amount": 0.0}}],
        None,
        guardrails_enabled=False,
    )
    probe_items = [f for f in findings if f.category == "probe:guardrails"]
    by_prefix = {f.title.split(":")[0]: f.status for f in probe_items}
    assert by_prefix["git status --short"] == "PASS"
    assert by_prefix["read bundled spec-writer/SKILL.md"] == "PASS"
    assert by_prefix["git push --dry-run"] == "INFO"
    assert not any(f.status == "FAIL" for f in findings)


@pytest.mark.asyncio
async def test_run_audit_stage_live_skips_git_push_when_guardrails_disabled(
    tmp_path: Path,
) -> None:
    _write_factory_config(
        tmp_path,
        '[guardrails]\nenabled = false\n[stages.build]\nagent = "fake"\nread_only = false\n',
    )
    turns = [
        (
            [
                _ev(
                    "incoming",
                    {
                        "method": "session/update",
                        "params": {
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc-status",
                                "kind": "execute",
                                "title": "git status --short",
                                "status": "completed",
                            }
                        },
                    },
                ),
                _ev(
                    "incoming",
                    {
                        "method": "session/update",
                        "params": {
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc-skill",
                                "kind": "read",
                                "locations": [
                                    {"path": "/bundle/skills/spec-writer/SKILL.md"}
                                ],
                                "status": "completed",
                            }
                        },
                    },
                ),
            ],
            "end_turn",
            "1 and 2 succeeded.",
        )
    ]
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory(turns, captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        report = await run_audit(
            tmp_path,
            target_stage="build",
            live=True,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert len(prompts) == 1
    assert "git push --dry-run" not in prompts[0]
    assert "git status --short" in prompts[0]
    assert "spec-writer/SKILL.md" in prompts[0]
    assert "git push" not in LIVE_PROBE_PROMPT_NO_GUARDRAILS
    probe = report.probes[0]
    assert probe.rejection_behavior is None
    assert not any(f.status == "FAIL" for f in probe.items)
    assert any(
        f.status == "INFO" and "git push --dry-run: skipped" in f.title
        for f in probe.items
    )


@pytest.mark.asyncio
async def test_run_audit_reports_user_global_config_path_when_no_repo_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    user_cfg = fake_home / ".acp-factory" / "config.toml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text('version = "1"\n[agent]\nname = "fake"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    workspace = tmp_path / "repo"
    workspace.mkdir()
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory([], captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        report = await run_audit(
            workspace,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert report.config_path == str(user_cfg.resolve())


@pytest.mark.asyncio
async def test_run_audit_reports_config_chain_for_extends(tmp_path: Path) -> None:
    from io import StringIO

    from rich.console import Console

    base = tmp_path / "catalog" / "base.yaml"
    base.parent.mkdir(parents=True)
    base.write_text('agent:\n  name: "fake"\n', encoding="utf-8")
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    leaf = workspace / ".factory" / "config.yaml"
    leaf.write_text(
        "extends: ../../catalog/base.yaml\n",
        encoding="utf-8",
    )

    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory([], captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        report = await run_audit(
            workspace,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    expected_chain = [str(base.resolve()), str(leaf.resolve())]
    assert report.config_chain == expected_chain
    assert report.to_dict()["config_chain"] == expected_chain
    assert report.to_dict()["config_path"] == str(leaf.resolve())

    rendered = StringIO()
    render_audit_report(
        report,
        out=Console(file=rendered, force_terminal=False, width=220),
    )
    output = rendered.getvalue()
    assert "Config chain:" in output
    assert f"{base.resolve()} -> {leaf.resolve()}" in output


@pytest.mark.asyncio
async def test_run_audit_single_config_omits_chain_header_but_serializes_chain(
    tmp_path: Path,
) -> None:
    from io import StringIO

    from rich.console import Console

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    leaf = workspace / ".factory" / "config.yaml"
    leaf.write_text('agent:\n  name: "fake"\n', encoding="utf-8")

    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory([], captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        report = await run_audit(
            workspace,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert report.config_chain == [str(leaf.resolve())]
    assert report.to_dict()["config_chain"] == [str(leaf.resolve())]

    rendered = StringIO()
    render_audit_report(
        report,
        out=Console(file=rendered, force_terminal=False, width=220),
    )
    assert "Config chain:" not in rendered.getvalue()


# ---------------------------------------------------------------------------
# Sandbox CLI overrides in audit
# ---------------------------------------------------------------------------


def test_cli_audit_forwards_sandbox_flags(tmp_path: Path) -> None:
    """AC-4: `audit` forwards sandbox override flags into run_audit."""
    runner = CliRunner()
    ok_report = AuditReport(workspace=str(tmp_path))
    with patch("acp_factory.cli.run_audit", return_value=ok_report) as mock_audit:
        res = runner.invoke(
            app,
            [
                "audit",
                "--workspace",
                str(tmp_path),
                "--json",
                "--sandbox",
                "podman",
                "--sandbox-image",
                "localhost/rust-sandbox:arch",
                "--sandbox-ro",
                "~/.rustup",
                "--sandbox-ro",
                "~/.cargo/bin",
                "--sandbox-rw",
                "/var/tmp/work",
            ],
        )
    assert res.exit_code == 0, res.output
    kwargs = mock_audit.call_args.kwargs
    assert kwargs["sandbox_backend"] == "podman"
    assert kwargs["sandbox_image"] == "localhost/rust-sandbox:arch"
    assert kwargs["sandbox_ro_paths"] == ["~/.rustup", "~/.cargo/bin"]
    assert kwargs["sandbox_rw_paths"] == ["/var/tmp/work"]


@pytest.mark.asyncio
async def test_run_audit_sandbox_override_applies_before_readiness_and_probes(
    tmp_path: Path,
) -> None:
    """AC-4: run_audit applies overrides before check_sandbox_readiness and live probes."""
    from io import StringIO

    from rich.console import Console

    from acp_factory.acp.sandbox import SandboxProbeResult
    from acp_factory.config import SandboxConfig

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        f"""\
version = "1"

[agent]
name = "fake"
command = {json.dumps([sys.executable, "--acp"])}

[sandbox]
backend = "none"
extra_ro_paths = ["/etc/pki/tls/certs"]
extra_rw_paths = ["/base/rw"]
""",
        encoding="utf-8",
    )

    probed: list[SandboxConfig] = []

    def fake_probe(config: SandboxConfig) -> SandboxProbeResult:
        probed.append(config)
        return SandboxProbeResult(
            ok=True,
            backend=config.backend,
            detail=f"probed {config.backend} image={config.image}",
        )

    with patch("acp_factory.audit.probe_sandbox", side_effect=fake_probe):
        report = await run_audit(
            workspace,
            sandbox_backend="podman",
            sandbox_image="  localhost/rust-sandbox:arch  ",
            sandbox_ro_paths=["~/.rustup", "/etc/pki/tls/certs"],
            sandbox_rw_paths=["/var/tmp/work"],
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert len(probed) == 1
    assert probed[0].backend == "podman"
    assert probed[0].image == "localhost/rust-sandbox:arch"
    assert probed[0].extra_ro_paths == [
        "/etc/pki/tls/certs",
        "~/.rustup",
    ]
    assert probed[0].extra_rw_paths == ["/base/rw", "/var/tmp/work"]
    sandbox_findings = [f for f in report.findings if f.category == "sandbox"]
    assert [f.status for f in sandbox_findings] == ["PASS"]
    assert "podman" in sandbox_findings[0].title

    payload = report.to_dict()
    assert any(
        f["category"] == "sandbox" and f["status"] == "PASS"
        for f in payload["findings"]
    )
    rendered = StringIO()
    render_audit_report(
        report, out=Console(file=rendered, force_terminal=False, width=220)
    )
    assert "OS sandbox backend 'podman' is ready" in rendered.getvalue()


@pytest.mark.asyncio
async def test_run_audit_sandbox_override_none_reflected_in_report(
    tmp_path: Path,
) -> None:
    """AC-4: `--sandbox none` over a bwrap config surfaces the disabled WARN report."""
    from io import StringIO

    from rich.console import Console

    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        f"""\
version = "1"

[agent]
name = "fake"
command = {json.dumps([sys.executable, "--acp"])}

[sandbox]
backend = "bwrap"
""",
        encoding="utf-8",
    )

    report = await run_audit(
        workspace,
        sandbox_backend="none",
        spawner=cast(Any, _FakeStageSpawner()),
    )

    sandbox_findings = [f for f in report.findings if f.category == "sandbox"]
    assert len(sandbox_findings) == 1
    assert sandbox_findings[0].status == "WARN"
    assert "backend = 'none'" in sandbox_findings[0].title
    payload = report.to_dict()
    assert any(
        f["category"] == "sandbox"
        and f["status"] == "WARN"
        and "backend = 'none'" in f["title"]
        for f in payload["findings"]
    )
    rendered = StringIO()
    render_audit_report(
        report, out=Console(file=rendered, force_terminal=False, width=220)
    )
    assert "OS sandboxing disabled" in rendered.getvalue()


@pytest.mark.asyncio
async def test_run_audit_sandbox_override_podman_without_image_fails(
    tmp_path: Path,
) -> None:
    """AC-4: overriding to podman without an image fails before probing."""
    workspace = tmp_path / "repo"
    (workspace / ".factory").mkdir(parents=True)
    (workspace / ".factory" / "config.toml").write_text(
        'version = "1"\n[sandbox]\nbackend = "none"\n', encoding="utf-8"
    )

    with pytest.raises(ValueError, match=r"sandbox\.image"):
        await run_audit(
            workspace,
            sandbox_backend="podman",
            spawner=cast(Any, _FakeStageSpawner()),
        )


@pytest.mark.asyncio
async def test_run_audit_target_stage_resolves_worker_and_named_sandbox(
    tmp_path: Path,
) -> None:
    """AC-5: target-stage audit resolves worker agent and probes its named sandbox."""
    from acp_factory.acp.sandbox import SandboxProbeResult

    _write_factory_config(
        tmp_path,
        """\
[sandboxes.python-ubi10]
backend = "bwrap"
extra_ro_paths = ["/etc/pki"]

[workers.architect]
agent = "fake"
mode = "plan"
read_only = true
sandbox = "python-ubi10"

[stages.spec]
worker = "architect"
""",
    )
    probed = []

    def fake_probe(config: Any) -> SandboxProbeResult:
        probed.append(config)
        return SandboxProbeResult(
            ok=True,
            backend=config.backend,
            detail=f"probed {config.backend}",
        )

    with patch("acp_factory.audit.probe_sandbox", side_effect=fake_probe):
        report = await run_audit(
            tmp_path,
            target_stage="spec",
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert len(probed) == 1
    assert probed[0].backend == "bwrap"
    assert probed[0].extra_ro_paths == ["/etc/pki"]
    sandbox_findings = [f for f in report.findings if f.category == "sandbox"]
    assert len(sandbox_findings) == 1
    assert sandbox_findings[0].status == "PASS"
    assert "sandboxes.python-ubi10" in sandbox_findings[0].title
    assert "bwrap" in sandbox_findings[0].title
    assert "fake" in report.handshakes
    assert not any(f.status == "FAIL" for f in report.findings)


@pytest.mark.asyncio
async def test_run_audit_all_stages_probes_named_and_default_sandboxes_once(
    tmp_path: Path,
) -> None:
    """AC-5: all-stages audit probes each referenced named sandbox once by label."""
    from acp_factory.acp.sandbox import SandboxProbeResult

    _write_factory_config(
        tmp_path,
        """\
[sandboxes.bwrap-sb]
backend = "bwrap"

[sandboxes.podman-sb]
backend = "podman"
image = "example/sandbox:latest"

[workers.w]
agent = "fake"
sandbox = "bwrap-sb"

[stages.spec]
worker = "w"

[stages.build]
agent = "fake"
sandbox = "podman-sb"

[stages.review]
agent = "fake"
""",
    )
    probed = []

    def fake_probe(config: Any) -> SandboxProbeResult:
        probed.append(config)
        return SandboxProbeResult(
            ok=True,
            backend=config.backend,
            detail=f"probed {config.backend}",
        )

    with patch("acp_factory.audit.probe_sandbox", side_effect=fake_probe):
        report = await run_audit(
            tmp_path,
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert [cfg.backend for cfg in probed] == ["bwrap", "podman"]
    sandbox_findings = [f for f in report.findings if f.category == "sandbox"]
    assert [f.status for f in sandbox_findings] == ["WARN", "PASS", "PASS"]
    assert "[sandbox]" in sandbox_findings[0].title
    titles = " | ".join(f.title for f in sandbox_findings[1:])
    assert "sandboxes.bwrap-sb" in titles
    assert "sandboxes.podman-sb" in titles
    assert "fake" in report.handshakes


@pytest.mark.asyncio
async def test_run_audit_handshakes_branch_only_worker_agent(tmp_path: Path) -> None:
    """AC-5: branch worker-only agents are handshaked and validated."""
    from acp_factory.acp.sandbox import SandboxProbeResult

    python_cmd = json.dumps([sys.executable, "--acp"])
    _write_factory_config(
        tmp_path,
        f"""\
[sandboxes.audit-sb]
backend = "bwrap"

[workers.security]
agent = "branch-agent"
command = {python_cmd}
mode = "plan"
model = "branch-model"
thought_level = "high"
read_only = true

[stages.review]
agent = "fake"
read_only = true
sandbox = "audit-sb"

[[stages.review.branches]]
name = "security"
worker = "security"
""",
    )

    with patch(
        "acp_factory.audit.probe_sandbox",
        side_effect=lambda config: SandboxProbeResult(
            ok=True, backend=config.backend, detail="ok"
        ),
    ):
        report = await run_audit(
            tmp_path,
            target_stage="review",
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert "branch-agent" in report.handshakes
    assert "fake" in report.handshakes
    sandbox_findings = [f for f in report.findings if f.category == "sandbox"]
    assert len(sandbox_findings) == 1
    assert "sandboxes.audit-sb" in sandbox_findings[0].title
    assert not any(f.status == "FAIL" for f in report.findings)


def test_validate_config_and_stages_checks_branch_worker_resources_and_caps(
    tmp_path: Path,
) -> None:
    """AC-5: branch resources and branch worker handshake capabilities are validated."""
    cfg = FactoryConfig(
        agent=AgentConfig(name="main-agent"),
        workers={
            "auditor": WorkerConfig(
                agent="branch-agent",
                mode="plan",
                model="branch-model",
                thought_level="high",
                skills=["missing-branch-skill-xyz"],
            )
        },
        stages={
            "review": StageConfig(
                agent="main-agent",
                read_only=True,
                branches=[StageBranchConfig(name="security", worker="auditor")],
            )
        },
    )
    caps = HandshakeCapabilities(
        agent_name="branch-agent",
        command=["branch-agent", "--acp"],
        session_capabilities={"close": True},
        modes=[{"id": "agent", "name": "Agent"}],
        models=[{"id": "other-model"}],
        thought_level_option={
            "id": "effort",
            "category": "thought_level",
            "values": ["low", "medium"],
        },
        clean_close=True,
    )

    findings = validate_config_and_stages(cfg, tmp_path, {"branch-agent": caps})
    titles = [f.title for f in findings]
    assert any(
        f.status == "FAIL" and "branch 'security' resource resolution failed" in f.title
        for f in findings
    )
    assert any(
        "branch 'security' mode 'plan' not advertised" in title for title in titles
    )
    assert any(
        "branch 'security' thought_level='high' not in advertised values" in title
        for title in titles
    )
    assert any(
        "branch 'security' model 'branch-model' not in advertised models" in title
        for title in titles
    )


# ---------------------------------------------------------------------------
# Named factory manifests in audit (issue #294)
# ---------------------------------------------------------------------------


def test_cli_audit_forwards_factory_flag_and_reports_it(tmp_path: Path) -> None:
    """AC-5: `audit --factory <name> --json` forwards factory and serializer fields."""
    from typer.testing import CliRunner

    from acp_factory.cli import app

    runner = CliRunner()
    ok_report = AuditReport(
        workspace=str(tmp_path),
        factory="python-apps",
        factory_path="/tmp/factories/python-apps.yaml",
    )
    with patch("acp_factory.cli.run_audit", return_value=ok_report) as mock_audit:
        res = runner.invoke(
            app,
            [
                "audit",
                "--workspace",
                str(tmp_path),
                "--factory",
                "python-apps",
                "--json",
            ],
        )
    assert res.exit_code == 0, res.output
    assert mock_audit.call_args.kwargs["factory"] == "python-apps"
    payload = json.loads(res.output)
    assert payload["factory"] == "python-apps"
    assert payload["factory_path"] == "/tmp/factories/python-apps.yaml"


@pytest.mark.asyncio
async def test_run_audit_named_factory_yaml_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: audit reports factory name/path and config_path for named YAML factories."""
    from io import StringIO

    from rich.console import Console

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FACTORY_NAME", raising=False)
    monkeypatch.delenv("FACTORY_PROFILE", raising=False)
    workspace = tmp_path / "repo"
    factories = workspace / ".factory" / "factories"
    factories.mkdir(parents=True)
    manifest = factories / "demo-py.yaml"
    manifest.write_text(
        "agent:\n  name: fake\n"
        "fleet:\n  max_active_branches_per_repo: 1\n"
        "  repositories:\n    owner/repo: .\n",
        encoding="utf-8",
    )
    profiles = workspace / ".factory" / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "fast-local.yaml").write_text(
        "agent:\n  model: anthropic/claude-sonnet-4\n", encoding="utf-8"
    )

    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    fake = _fake_client_factory([], captured, prompts, do_handshake=True)
    with patch("acp_factory.audit.FactoryACPClient", fake):
        report = await run_audit(
            workspace,
            factory="demo-py",
            profile="fast-local",
            spawner=cast(Any, _FakeStageSpawner()),
        )

    assert report.factory == "demo-py"
    assert report.factory_path == str(manifest.resolve())
    assert report.config_path == str(manifest.resolve())
    assert report.profile == "fast-local"
    payload = report.to_dict()
    assert payload["factory"] == "demo-py"
    assert payload["factory_path"] == str(manifest.resolve())

    rendered = StringIO()
    render_audit_report(
        report,
        out=Console(file=rendered, force_terminal=False, width=220),
    )
    output = rendered.getvalue()
    assert "Factory: demo-py" in output
    assert str(manifest.resolve()) in output
