"""AgentLoop state machine: halt decisions, budgets, cancellation, and progress-aware retry."""

import asyncio

from safefix.agent.loop import AgentLoop, LoopDeps
from safefix.agent.state import Budgets, HaltReason
from safefix.feedback.classifier import FeedbackClassifier
from safefix.feedback.pytest_parser import PytestParser
from safefix.llm.base import LLMResponse
from safefix.llm.mock import ScriptedMock
from safefix.models import ApprovalDecision, TokenUsage, ToolCall
from safefix.runtime.executor import ExecResult
from safefix.security.approval import AutoApproveGateway, MockApprovalGateway
from safefix.tools.files import ListFilesTool, ReadFileTool
from safefix.tools.patch import ApplyPatchTool
from safefix.tools.registry import ToolRegistry
from safefix.tools.tests import RunTestsTool

FINISH = '```action\n{"tool": "finish", "args": {}}\n```'
LIST = '```action\n{"tool": "list_files", "args": {"path": "."}}\n```'

PYTEST_FAIL = """FAILED tests/test_math.py::test_add - assert 3 == 4
tests/test_math.py:4: AssertionError
1 failed
"""


class FakeExecutor:
    def __init__(self, result: ExecResult):
        self.result = result
        self.calls = 0

    async def run(self, command, *, cwd, timeout):
        self.calls += 1
        return self.result

    async def run_argv(self, argv, *, cwd, timeout, stdin=None):
        self.calls += 1
        return self.result


class NativeMock:
    """Provider returning native tool calls (no fenced text)."""

    def __init__(self, responses: list[LLMResponse]):
        self._queue = list(responses)

    async def complete(self, messages):
        if not self._queue:
            raise RuntimeError("exhausted")
        return self._queue.pop(0)


def make_loop(tmp_path, responses, *, approval=None, executor=None, budgets=None, **kw):
    registry = ToolRegistry([ReadFileTool(), ListFilesTool(), ApplyPatchTool(), RunTestsTool()])
    deps = LoopDeps(
        llm=ScriptedMock(responses)
        if isinstance(responses, list) and all(isinstance(r, str) for r in responses)
        else responses,
        registry=registry,
        workspace=tmp_path,
        approval=approval or AutoApproveGateway(),
        feedback=FeedbackClassifier(PytestParser()),
        executor=executor,
        budgets=budgets or Budgets(),
        **kw,
    )
    return AgentLoop(deps)


async def test_finish_halts(tmp_path):
    result = await make_loop(tmp_path, [FINISH]).run()
    assert result.halt_reason == HaltReason.FINISH and result.iterations == 1


async def test_cap_with_sticky_mock(tmp_path):
    loop = make_loop(tmp_path, ScriptedMock([LIST], sticky=True), budgets=Budgets(max_llm_calls=3))
    result = await loop.run()
    assert result.halt_reason == HaltReason.CAP and result.iterations == 3


async def test_provider_error_halts(tmp_path):
    result = await make_loop(tmp_path, []).run()
    assert result.halt_reason == HaltReason.PROVIDER_ERROR


async def test_no_action_reprompts(tmp_path):
    loop = make_loop(tmp_path, ["just talking", FINISH])
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH and result.iterations == 2
    assert any("no action block" in m.content for m in loop.messages)


async def test_multi_action_warning(tmp_path):
    two = LIST + "\n" + FINISH
    loop = make_loop(tmp_path, [two, FINISH])
    await loop.run()
    assert any(
        "仅执行首个 action" in m.content or "only the first action" in m.content for m in loop.messages
    )


async def test_high_risk_denied_feeds_back(tmp_path):
    dangerous = '```action\n{"tool": "run_tests", "args": {"command": "rm -rf /"}}\n```'
    ex = FakeExecutor(ExecResult(exit_code=0))
    loop = make_loop(
        tmp_path,
        [dangerous, FINISH],
        approval=MockApprovalGateway([ApprovalDecision(decision="deny", reason="too risky")]),
        executor=ex,
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH
    assert ex.calls == 0  # denied action never executed
    assert any("DENIED" in m.content for m in loop.messages)


async def test_deny_with_abort_intent_halts_immediately(tmp_path):
    dangerous = '```action\n{"tool": "run_tests", "args": {"command": "rm -rf /"}}\n```'
    loop = make_loop(
        tmp_path,
        [dangerous, FINISH],
        approval=MockApprovalGateway([ApprovalDecision(decision="deny", reason="stop, do not continue")]),
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.USER_ABORT and result.iterations == 1


async def test_low_risk_warns_but_executes(tmp_path):
    from safefix.models import GuardrailVerdict

    cmd = '```action\n{"tool": "run_tests", "args": {"pytest_args": ["-q"]}}\n```'
    ex = FakeExecutor(ExecResult(exit_code=0))
    loop = make_loop(
        tmp_path,
        [cmd, FINISH],
        executor=ex,
        policy=lambda _a, _s: GuardrailVerdict(severity="low", reasons=["custom-low: advisory"]),
    )
    await loop.run()
    assert ex.calls == 1
    assert any("WARN" in m.content for m in loop.messages)


async def test_stuck_after_repeated_same_failure(tmp_path):
    run = '```action\n{"tool": "run_tests", "args": {"command": "pytest -q"}}\n```'
    ex = FakeExecutor(ExecResult(stdout=PYTEST_FAIL, exit_code=1))
    loop = make_loop(
        tmp_path,
        ScriptedMock([run], sticky=True),
        executor=ex,
        budgets=Budgets(max_llm_calls=10, max_same_failure=3),
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.STUCK and ex.calls == 3


async def test_two_same_failures_not_stuck(tmp_path):
    run = '```action\n{"tool": "run_tests", "args": {"command": "pytest -q"}}\n```'
    ex = FakeExecutor(ExecResult(stdout=PYTEST_FAIL, exit_code=1))
    loop = make_loop(
        tmp_path,
        [run, run, FINISH],
        executor=ex,
        budgets=Budgets(max_same_failure=3),
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH


async def test_successful_patch_resets_failure_counter(tmp_path):
    (tmp_path / "app.py").write_text("a = 1\n", encoding="utf-8")
    run = '```action\n{"tool": "run_tests", "args": {"command": "pytest -q"}}\n```'
    patch = (
        '```action\n{"tool": "apply_patch", "args": {"diff": '
        '"--- a/app.py\\n+++ b/app.py\\n@@ -1 +1 @@\\n-a = 1\\n+a = 2\\n"}}\n```'
    )
    ex = FakeExecutor(ExecResult(stdout=PYTEST_FAIL, exit_code=1))
    loop = make_loop(
        tmp_path,
        [run, run, patch, run, run, FINISH],
        executor=ex,
        budgets=Budgets(max_same_failure=3),
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH


async def test_cancel_before_start(tmp_path):
    ev = asyncio.Event()
    ev.set()
    loop = make_loop(tmp_path, [FINISH], cancel_event=ev)
    result = await loop.run()
    assert result.halt_reason == HaltReason.CANCELLED and result.iterations == 0


async def test_wall_clock_budget(tmp_path):
    clock = {"t": 0.0}

    def monotonic():
        clock["t"] += 100.0
        return clock["t"]

    loop = make_loop(
        tmp_path,
        ScriptedMock([LIST], sticky=True),
        budgets=Budgets(max_wall_seconds=1.0),
        monotonic=monotonic,
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.BUDGET_EXCEEDED


async def test_native_tool_call_finish(tmp_path):
    provider = NativeMock([LLMResponse(tool_calls=[ToolCall(name="finish")])])
    result = await make_loop(tmp_path, provider).run()
    assert result.halt_reason == HaltReason.FINISH


async def test_native_unknown_tool_feedback(tmp_path):
    provider = NativeMock(
        [
            LLMResponse(tool_calls=[ToolCall(name="drop_db")]),
            LLMResponse(tool_calls=[ToolCall(name="finish")]),
        ]
    )
    loop = make_loop(tmp_path, provider)
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH
    assert any("unknown tool" in m.content for m in loop.messages)


async def test_events_recorded(tmp_path):
    from safefix.agent.events import EventLog

    log = EventLog()
    loop = make_loop(tmp_path, ["thinking\n" + FINISH], sink=log)
    await loop.run()
    types = [e.type for e in log.events]
    assert "thought" in types and "action" in types and "halt" in types


async def test_usage_accumulated(tmp_path):
    provider = NativeMock(
        [
            LLMResponse(text=LIST, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
            LLMResponse(tool_calls=[ToolCall(name="finish")]),
        ]
    )
    result = await make_loop(tmp_path, provider).run()
    assert result.usage.prompt_tokens == 10 and result.usage.completion_tokens == 5


async def test_text_endpoint_default_does_not_send_tools_and_uses_fenced_actions(tmp_path):
    import json

    import httpx

    from safefix.llm.openai_compatible import OpenAICompatProvider

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    requests_seen: list[dict] = []
    replies = [
        {"choices": [{"message": {"content": LIST}}]},
        {"choices": [{"message": {"content": FINISH}}]},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=replies.pop(0))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("https://example.test/v1", "sk-test", client=client)
        result = await make_loop(tmp_path, provider).run()

    assert result.halt_reason == HaltReason.FINISH
    assert len(requests_seen) == 2
    assert "tools" not in requests_seen[0]
    assert "tools" not in requests_seen[1]


async def test_auth_failure_halts_without_retry(tmp_path):
    import httpx

    from safefix.llm.openai_compatible import OpenAICompatProvider

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, text="invalid api key")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("https://example.test/v1", "sk-bad", client=client, max_retries=3)
        result = await make_loop(tmp_path, provider, native_tool_calling=True).run()

    assert result.halt_reason == HaltReason.PROVIDER_ERROR
    assert attempts == 1


async def test_native_tool_calling_two_turns_preserves_tool_history_in_second_request(tmp_path):
    import json

    import httpx

    from safefix.llm.openai_compatible import OpenAICompatProvider

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    requests_seen: list[dict] = []
    replies = [
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_read_1",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path": "app.py"}'},
                            }
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_finish_2",
                                "type": "function",
                                "function": {"name": "finish", "arguments": "{}"},
                            }
                        ],
                    }
                }
            ]
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=replies.pop(0))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("https://example.test/v1", "sk-test", client=client)
        result = await make_loop(tmp_path, provider, native_tool_calling=True).run()

    assert result.halt_reason == HaltReason.FINISH
    assert len(requests_seen) == 2
    tool_names = {t["function"]["name"] for t in requests_seen[0]["tools"]}
    assert {"read_file", "list_files", "apply_patch", "run_tests", "finish"} <= tool_names

    msgs = requests_seen[1]["messages"]
    assistant_msg = next(m for m in msgs if m["role"] == "assistant")
    assert assistant_msg["tool_calls"] == [
        {
            "id": "call_read_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "app.py"}'},
        }
    ]
    tool_msg = msgs[msgs.index(assistant_msg) + 1]
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"] == "call_read_1"
    assert "x = 1" in tool_msg["content"]


async def test_native_tool_calling_approval_denial_preserved_in_second_request(tmp_path):
    import json

    import httpx

    from safefix.llm.openai_compatible import OpenAICompatProvider

    requests_seen: list[dict] = []
    replies = [
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_danger_1",
                                "type": "function",
                                "function": {"name": "run_tests", "arguments": '{"command": "rm -rf /"}'},
                            }
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_finish_2",
                                "type": "function",
                                "function": {"name": "finish", "arguments": "{}"},
                            }
                        ],
                    }
                }
            ]
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=replies.pop(0))

    ex = FakeExecutor(ExecResult(exit_code=0))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("https://example.test/v1", "sk-test", client=client)
        result = await make_loop(
            tmp_path,
            provider,
            approval=MockApprovalGateway([ApprovalDecision(decision="deny", reason="too risky")]),
            executor=ex,
            native_tool_calling=True,
        ).run()

    assert result.halt_reason == HaltReason.FINISH
    assert ex.calls == 0
    msgs = requests_seen[1]["messages"]
    assistant_msg = next(m for m in msgs if m["role"] == "assistant")
    assert assistant_msg["tool_calls"][0]["id"] == "call_danger_1"
    assert assistant_msg["tool_calls"][0]["function"]["name"] == "run_tests"
    tool_msg = msgs[msgs.index(assistant_msg) + 1]
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"] == "call_danger_1"
    assert "DENIED" in tool_msg["content"]


async def test_native_tool_calling_multiple_calls_executes_only_first_and_replies_all_ids(tmp_path):
    import json

    import httpx

    from safefix.llm.openai_compatible import OpenAICompatProvider

    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b = 2\n", encoding="utf-8")
    requests_seen: list[dict] = []
    replies = [
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path": "b.py"}'},
                            },
                        ],
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_finish",
                                "type": "function",
                                "function": {"name": "finish", "arguments": "{}"},
                            }
                        ],
                    }
                }
            ]
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=replies.pop(0))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider("https://example.test/v1", "sk-test", client=client)
        result = await make_loop(tmp_path, provider, native_tool_calling=True).run()

    assert result.halt_reason == HaltReason.FINISH
    assert result.steps == 1
    msgs = requests_seen[1]["messages"]
    assistant_idx = next(i for i, m in enumerate(msgs) if m["role"] == "assistant")
    assert [tc["id"] for tc in msgs[assistant_idx]["tool_calls"]] == ["call_1", "call_2"]
    tool_msgs = msgs[assistant_idx + 1 : assistant_idx + 3]
    assert [m["role"] for m in tool_msgs] == ["tool", "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2"]
    assert "a = 1" in tool_msgs[0]["content"]
    assert "b = 2" not in tool_msgs[1]["content"]
    assert "only the first" in tool_msgs[1]["content"].lower() or "仅执行首个" in tool_msgs[1]["content"]


async def test_multiline_second_segment_triggers_approval_and_blocks_execution(tmp_path):
    cmd = '```action\n{"tool": "run_tests", "args": {"command": "echo ready\\nrm -rf build"}}\n```'
    ex = FakeExecutor(ExecResult(exit_code=0))
    loop = make_loop(
        tmp_path,
        [cmd, FINISH],
        approval=MockApprovalGateway([ApprovalDecision(decision="deny", reason="dangerous second line")]),
        executor=ex,
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH
    assert ex.calls == 0
    assert any("DENIED" in m.content for m in loop.messages)


async def test_loop_routine_pytest_uses_run_argv_and_denied_shell_command_has_zero_exec(tmp_path):
    class DualExecutor:
        def __init__(self):
            self.argv_calls = []
            self.shell_calls = []

        async def run(self, command, *, cwd, timeout):
            self.shell_calls.append(command)
            return ExecResult(exit_code=0)

        async def run_argv(self, argv, *, cwd, timeout, stdin=None):
            self.argv_calls.append(argv)
            return ExecResult(stdout="1 passed", exit_code=0)

    ex = DualExecutor()
    safe_structured = (
        '```action\n{"tool": "run_tests", "args": {"pytest_args": ["-q", "-k", "test_truncate"]}}\n```'
    )
    safe_legacy = (
        '```action\n{"tool": "run_tests", "args": {"command": "python -m pytest -q -k test_add"}}\n```'
    )
    complex_shell = '```action\n{"tool": "run_tests", "args": {"command": "echo $(whoami)"}}\n```'
    loop = make_loop(
        tmp_path,
        [safe_structured, safe_legacy, complex_shell, FINISH],
        approval=MockApprovalGateway([ApprovalDecision(decision="deny", reason="no shell syntax")]),
        executor=ex,
    )
    result = await loop.run()
    assert result.halt_reason == HaltReason.FINISH
    assert ex.shell_calls == []
    assert ex.argv_calls == [
        ["python", "-m", "pytest", "-q", "-k", "test_truncate"],
        ["python", "-m", "pytest", "-q", "-k", "test_add"],
    ]
    assert any("DENIED" in m.content for m in loop.messages)


async def test_loop_low_rule_shell_run_tests_denied_zero_exec_and_approved_calls_only_run(tmp_path):
    class TrackingFakeExecutor:
        def __init__(self):
            self.run_calls: list[str] = []
            self.argv_calls: list[list[str]] = []

        async def run(self, command, *, cwd, timeout):
            self.run_calls.append(command)
            return ExecResult(stdout="removed", stderr="", exit_code=0)

        async def run_argv(self, argv, *, cwd, timeout, stdin=None):
            self.argv_calls.append(list(argv))
            return ExecResult(stdout="1 passed", stderr="", exit_code=0)

    ex_denied = TrackingFakeExecutor()
    loop_denied = make_loop(
        tmp_path,
        [
            '```action\n{"tool": "run_tests", "args": {"command": "rm build.log"}}\n```',
            '```action\n{"tool": "finish", "args": {}}\n```',
        ],
        approval=MockApprovalGateway([ApprovalDecision(decision="deny", reason="shell command denied")]),
        executor=ex_denied,
    )
    res_denied = await loop_denied.run()
    assert res_denied.halt_reason == HaltReason.FINISH
    assert ex_denied.run_calls == [] and ex_denied.argv_calls == []
    obs_msgs = [m.content for m in loop_denied.messages if m.role == "user"]
    assert any("DENIED:" in c and "plain-rm" in c for c in obs_msgs)

    ex_approved = TrackingFakeExecutor()
    loop_approved = make_loop(
        tmp_path,
        [
            '```action\n{"tool": "run_tests", "args": {"command": "rm build.log"}}\n```',
            '```action\n{"tool": "finish", "args": {}}\n```',
        ],
        approval=AutoApproveGateway(),
        executor=ex_approved,
    )
    res_approved = await loop_approved.run()
    assert res_approved.halt_reason == HaltReason.FINISH
    assert ex_approved.run_calls == ["rm build.log"]
    assert ex_approved.argv_calls == []


async def test_loop_failed_legacy_run_tests_carries_migration_hint_without_altering_classification(tmp_path):
    fail_out = "tests/test_a.py:10: AssertionError\nFAILED tests/test_a.py::test_one\n1 failed"
    ex_legacy = FakeExecutor(ExecResult(stdout=fail_out, stderr="", exit_code=1))
    loop_legacy = make_loop(
        tmp_path,
        [
            '```action\n{"tool": "run_tests", "args": {"command": "pytest -q"}}\n```',
            '```action\n{"tool": "run_tests", "args": {"command": "pytest -q"}}\n```',
            '```action\n{"tool": "run_tests", "args": {"command": "pytest -q"}}\n```',
        ],
        executor=ex_legacy,
        budgets=Budgets(max_same_failure=2),
    )
    res_legacy = await loop_legacy.run()
    assert res_legacy.halt_reason == HaltReason.STUCK
    obs_legacy = [
        m.content for m in loop_legacy.messages if m.role == "user" and '"kind":"assertion"' in m.content
    ]
    assert obs_legacy and "pytest_args" in obs_legacy[0]

    ex_struct = FakeExecutor(ExecResult(stdout=fail_out, stderr="", exit_code=1))
    loop_struct = make_loop(
        tmp_path,
        [
            '```action\n{"tool": "run_tests", "args": {"pytest_args": ["-q"]}}\n```',
            '```action\n{"tool": "finish", "args": {}}\n```',
        ],
        executor=ex_struct,
    )
    res_struct = await loop_struct.run()
    assert res_struct.halt_reason == HaltReason.FINISH
    obs_struct = [
        m.content for m in loop_struct.messages if m.role == "user" and '"kind":"assertion"' in m.content
    ]
    assert obs_struct and "compatibility note" not in obs_struct[0]
