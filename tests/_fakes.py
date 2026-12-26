"""Shared fakes for the ACP process-spawn and session lifecycle test seams.

``FakeACPSpawner`` implements the ``ProcessSpawner`` protocol and creates
deterministic ``FakeACPAgent`` instances: the first spawned agent owns
``prime-session`` and every subsequent agent owns ``branch-session-<index>``.
The pair records prompts, spawn specs, ``create_agent`` kwargs, and lifecycle
events so branch-orchestration tests can share one copy of the ACP contract.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from acp_factory.acp.spawn import (
    ForkUnsupportedError,
    SpawnHandshake,
    SpawnSpec,
)
from acp_factory.config import AgentConfig

Responder = Callable[[str], tuple[str, dict[str, Any]]]

_DEFAULT_RESPONSE: tuple[str, dict[str, Any]] = ("done", {"total_tokens": 1})


class FakeACPAgent:
    """Minimal ACP agent fake with deterministic prompt and lifecycle recording."""

    def __init__(
        self,
        *,
        session_id: str,
        recorder: Any,
        responder: Responder | None,
        events: list[str],
        fail_prompt: bool = False,
    ) -> None:
        self.session_id = session_id
        self.fork_from: str | None = None
        self.prompts: list[str] = []
        self._recorder = recorder
        self._responder = responder
        self._events = events
        self._fail_prompt = fail_prompt

    async def start(self, *, fork_from: str | None = None, **_kwargs: object) -> None:
        self.fork_from = fork_from
        self._events.append(f"start:{self.session_id}")

    async def send_prompt(self, prompt: str, *, resources: object = None) -> str:
        _ = resources
        if self._fail_prompt:
            raise RuntimeError(f"agent {self.session_id} failed")
        self.prompts.append(prompt)
        text, usage = (
            self._responder(prompt)
            if self._responder is not None
            else _DEFAULT_RESPONSE
        )
        self._recorder.add_message(text)
        self._recorder.usage = usage
        return "end_turn"

    async def close_session(self) -> None:
        self._events.append(f"close:{self.session_id}")

    async def delete_session(self, session_id: str | None = None) -> bool:
        target = session_id if session_id is not None else self.session_id
        self._events.append(f"delete:{target}")
        return True

    async def stop(self) -> None:
        self._events.append(f"stop:{self.session_id}")


class FakeACPSpawner:
    """Fake process spawner creating deterministic agents for prime + branches."""

    def __init__(
        self,
        responder: Responder | None = None,
        *,
        unsupported_fork: bool = False,
        fail_prime: bool = False,
        fail_branch: bool = False,
    ) -> None:
        self._responder = responder
        self.unsupported_fork = unsupported_fork
        self.fail_prime = fail_prime
        self.fail_branch = fail_branch
        self.agents: list[FakeACPAgent] = []
        self.specs: list[SpawnSpec] = []
        self.create_agent_kwargs: list[dict[str, Any]] = []
        self.events: list[str] = []

    def resolve_command(self, agent_cfg: AgentConfig) -> list[str]:
        return (
            list(agent_cfg.command)
            if agent_cfg.command
            else ["fake-agent", agent_cfg.name]
        )

    def create_agent(self, **kwargs: Any) -> Any:
        self.create_agent_kwargs.append(kwargs)
        index = len(self.agents) + 1
        session_id = "prime-session" if index == 1 else f"branch-session-{index}"
        agent = FakeACPAgent(
            session_id=session_id,
            recorder=kwargs["transcript_recorder"],
            responder=self._responder,
            events=self.events,
            fail_prompt=self.fail_prime if index == 1 else self.fail_branch,
        )
        self.agents.append(agent)
        return agent

    def build_env(self, spec: SpawnSpec) -> dict[str, str]:
        _ = spec
        return {}

    async def start(self, agent: Any, spec: SpawnSpec) -> SpawnHandshake:
        self.specs.append(spec)
        if spec.fork_from is not None and self.unsupported_fork:
            raise ForkUnsupportedError(
                f"Agent '{agent}' does not support session/fork "
                f"(fork_from={spec.fork_from!r})."
            )
        await agent.start(fork_from=spec.fork_from)
        return SpawnHandshake()
