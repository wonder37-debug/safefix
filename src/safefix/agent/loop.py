"""AgentLoop — explicit state machine for model calls, tool actions, and feedback.

State and stop decisions:
- explicit ``TaskState`` + resource budgets (LLM calls, steps, wall clock, tokens);
- cooperative cancellation via ``asyncio.Event``;
- progress-aware bounded retry: a successful patch resets the repeated-failure
  counter, and the default threshold is 3;
- native tool calls and fenced-action fallback share one dispatch path;
- every decision emits an event (audit trail).

All mechanisms are deterministic functions testable with a scripted mock LLM and
no network — the grading property of the original harness is preserved.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from safefix.agent.events import EventSink, NoopSink
from safefix.agent.protocol import parse_actions, strip_action_fences
from safefix.agent.state import Budgets, HaltReason, LoopResult, TaskState
from safefix.feedback.classifier import FeedbackClassifier
from safefix.llm.base import LLMProvider
from safefix.memory.store import MemoryStore
from safefix.models import (
    Action,
    ExecutionEvent,
    GuardrailVerdict,
    Message,
    SessionState,
    TokenUsage,
)
from safefix.runtime.executor import ExecutionBackend
from safefix.security.approval import ApprovalGateway, has_abort_intent
from safefix.security.policy import assess as default_policy
from safefix.tools.registry import ToolContext, ToolRegistry

PolicyFn = Callable[[Action, SessionState | None], GuardrailVerdict]

_FINISH_SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": "Declare that the repair is complete and ready for independent verification.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}


def _accepts_tools(complete_fn: Callable) -> bool:
    try:
        sig = inspect.signature(complete_fn)
    except (TypeError, ValueError):
        return False
    return "tools" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


@dataclass
class LoopDeps:
    llm: LLMProvider
    registry: ToolRegistry
    workspace: Path
    approval: ApprovalGateway
    feedback: FeedbackClassifier
    budgets: Budgets = field(default_factory=Budgets)
    system_prompt: str = "You are SafeFix, a safe coding agent. Complete the task using tools."
    policy: PolicyFn | None = None
    memory: MemoryStore | None = None
    sink: EventSink | None = None
    executor: ExecutionBackend | None = None
    cancel_event: asyncio.Event | None = None
    monotonic: Callable[[], float] = time.monotonic
    initial_context: str | None = None
    git_dir: Path | None = None
    native_tool_calling: bool = False


class AgentLoop:
    def __init__(self, deps: LoopDeps):
        self.deps = deps
        self.state = TaskState.RUNNING
        self.messages: list[Message] = [
            Message(role="system", content=deps.system_prompt),
            Message(role="user", content="complete the task using tools"),
        ]
        if deps.initial_context:
            self.messages[1].content += "\n\n" + deps.initial_context
        self._session = SessionState()
        self._sink = deps.sink or NoopSink()
        self._policy = deps.policy or default_policy
        self._iter = 0
        self._seq = 0

    def _emit(self, type_: str, payload: dict) -> None:
        self._seq += 1
        self._sink.emit(
            ExecutionEvent(seq=self._seq, type=type_, payload=payload, iter=self._iter, ts=time.time())
        )

    def _append_tool_result(self, native_calls: list, content: str, *, warn: str | None = None) -> None:
        if native_calls:
            first_tc = native_calls[0]
            tool_content = f"{warn}\n{content}" if warn else content
            self.messages.append(
                Message(
                    role="observation",
                    tool_call_id=first_tc.id,
                    name=first_tc.name,
                    content=tool_content,
                )
            )
            for ignored in native_calls[1:]:
                self.messages.append(
                    Message(
                        role="observation",
                        tool_call_id=ignored.id,
                        name=ignored.name,
                        content="Ignored: only the first tool call per turn is executed (仅执行首个 action)",
                    )
                )
        else:
            self.messages.append(Message(role="user", content=f"Observation: {content}"))

    def _halt(self, reason: HaltReason, result: LoopResult, **payload) -> LoopResult:
        self.state = TaskState.HALTED
        self._emit("halt", {"reason": reason.value, **payload})
        return result.model_copy(update={"halt_reason": reason})

    async def run(self) -> LoopResult:
        deps = self.deps
        start = deps.monotonic()

        if deps.memory is not None:
            mem = await deps.memory.system_prompt()
            if mem:
                self.messages[0].content += "\n\n" + mem

        usage = TokenUsage()
        llm_calls = 0
        steps = 0
        last_fail_key: str | None = None
        same_count = 0
        ctx = ToolContext(workspace=deps.workspace, executor=deps.executor, git_dir=deps.git_dir)

        def snapshot(reason: HaltReason) -> LoopResult:
            return LoopResult(
                halt_reason=reason,
                iterations=self._iter,
                llm_calls=llm_calls,
                steps=steps,
                usage=usage,
                duration_s=deps.monotonic() - start,
            )

        while True:
            if deps.cancel_event is not None and deps.cancel_event.is_set():
                return self._halt(HaltReason.CANCELLED, snapshot(HaltReason.CANCELLED))
            if self._iter >= deps.budgets.max_llm_calls:
                return self._halt(HaltReason.CAP, snapshot(HaltReason.CAP))
            if deps.monotonic() - start > deps.budgets.max_wall_seconds:
                return self._halt(
                    HaltReason.BUDGET_EXCEEDED, snapshot(HaltReason.BUDGET_EXCEEDED), budget="wall_seconds"
                )
            if deps.budgets.max_tokens and usage.total_tokens >= deps.budgets.max_tokens:
                return self._halt(
                    HaltReason.BUDGET_EXCEEDED, snapshot(HaltReason.BUDGET_EXCEEDED), budget="tokens"
                )

            self._iter += 1
            llm_calls += 1
            # remaining wall-clock budget bounds IN-FLIGHT calls
            remaining = deps.budgets.max_wall_seconds - (deps.monotonic() - start)
            tool_schemas = [*deps.registry.schemas(), _FINISH_SCHEMA]
            call = (
                deps.llm.complete(self.messages, tools=tool_schemas)
                if deps.native_tool_calling and _accepts_tools(deps.llm.complete)
                else deps.llm.complete(self.messages)
            )
            try:
                resp = await asyncio.wait_for(call, timeout=max(remaining, 0.001))
            except TimeoutError:
                return self._halt(
                    HaltReason.BUDGET_EXCEEDED, snapshot(HaltReason.BUDGET_EXCEEDED), budget="wall_seconds"
                )
            except Exception as e:
                return self._halt(
                    HaltReason.PROVIDER_ERROR,
                    snapshot(HaltReason.PROVIDER_ERROR),
                    error=f"provider_error: {e}",
                )
            # re-check the deadline BEFORE honoring the response (a late finish
            # must not be recorded as normal completion)
            if deps.monotonic() - start > deps.budgets.max_wall_seconds:
                return self._halt(
                    HaltReason.BUDGET_EXCEEDED, snapshot(HaltReason.BUDGET_EXCEEDED), budget="wall_seconds"
                )
            usage = TokenUsage(
                prompt_tokens=usage.prompt_tokens + resp.usage.prompt_tokens,
                completion_tokens=usage.completion_tokens + resp.usage.completion_tokens,
            )
            self._emit("usage", {"tokens": usage.total_tokens, "elapsed_s": deps.monotonic() - start})
            native_calls = resp.tool_calls
            self.messages.append(Message(role="assistant", content=resp.text, tool_calls=native_calls))
            said = strip_action_fences(resp.text)
            if said:
                self._emit("thought", {"text": said})

            if native_calls:
                acts = [tc.to_action() for tc in native_calls]
            else:
                acts = parse_actions(resp.text)
            if not acts:
                self.messages.append(
                    Message(
                        role="user",
                        content="Observation: no action block found; emit a fenced ```action {...}``` block",
                    )
                )
                continue
            if len(acts) > 1 and not native_calls:
                self.messages.append(
                    Message(
                        role="user",
                        content=f"Observation: 仅执行首个 action，忽略其余 {len(acts) - 1} 个（每轮只允许一个 action 块）",
                    )
                )
            action = acts[0]
            self._emit("action", action.model_dump())

            if action.tool == "finish":
                # the agent only CLAIMS completion; the independent verifier decides success
                return self._halt(HaltReason.FINISH, snapshot(HaltReason.FINISH))

            verdict = self._policy(action, self._session)
            low_warn: str | None = None
            if verdict.severity == "high":
                self.state = TaskState.WAITING_APPROVAL
                self._emit("approval_request", {"action": action.model_dump(), "reasons": verdict.reasons})
                dec = await deps.approval.request(action, verdict.reasons)
                self._emit("approval_decision", dec.model_dump())
                self.state = TaskState.RUNNING
                if dec.decision == "deny":
                    if has_abort_intent(dec.reason):
                        return self._halt(
                            HaltReason.USER_ABORT, snapshot(HaltReason.USER_ABORT), user_reason=dec.reason
                        )
                    self._session.last_denied = True
                    denied_text = f"DENIED: {dec.reason} (reasons: {'; '.join(verdict.reasons)})"
                    self._append_tool_result(native_calls, denied_text)
                    self._emit("observation", {"denied": f"Observation: {denied_text}"})
                    continue
            elif verdict.severity == "low":
                low_warn = f"WARN(low): {'; '.join(verdict.reasons)}"
                if not native_calls:
                    self.messages.append(Message(role="user", content=f"Observation: {low_warn}"))

            self._session.last_denied = False
            if steps >= deps.budgets.max_steps:
                return self._halt(
                    HaltReason.BUDGET_EXCEEDED, snapshot(HaltReason.BUDGET_EXCEEDED), budget="steps"
                )
            try:
                obs = await asyncio.wait_for(
                    deps.registry.dispatch(action, ctx),
                    timeout=max(deps.budgets.max_wall_seconds - (deps.monotonic() - start), 0.001),
                )
            except TimeoutError:
                return self._halt(
                    HaltReason.BUDGET_EXCEEDED, snapshot(HaltReason.BUDGET_EXCEEDED), budget="wall_seconds"
                )
            steps += 1

            if (
                action.tool == "run_tests"
                and not obs.ok
                and (obs.exit_code is not None or obs.error == "timeout")
            ):
                fb = deps.feedback.parse(obs)
                loc = f"{fb.location.file}:{fb.location.line}" if fb.location else ""
                key = f"{fb.kind.value}|{','.join(sorted(fb.failed_tests))}|{loc}"
                if key == last_fail_key:
                    same_count += 1
                else:
                    same_count = 1
                    last_fail_key = key
                payload_text = fb.model_dump_json()
                if obs.content:
                    payload_text = f"{payload_text}\n{obs.content}"
                self._append_tool_result(native_calls, payload_text, warn=low_warn)
                self._emit("observation", fb.model_dump())
                if same_count >= deps.budgets.max_same_failure:
                    return self._halt(HaltReason.STUCK, snapshot(HaltReason.STUCK), key=key)
            else:
                self._append_tool_result(native_calls, obs.model_dump_json(), warn=low_warn)
                self._emit("observation", obs.model_dump())
                if action.tool == "apply_patch" and obs.ok:
                    # actual progress: a landed patch resets the repeated-failure counter
                    same_count = 0
                    last_fail_key = None
