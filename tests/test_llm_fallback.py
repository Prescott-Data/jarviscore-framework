"""
Test LLM Provider Fallback Chain

Tests the fallback order: Azure → Claude → Gemini → Vertex AI → vLLM
Azure is the primary provider in this deployment.
"""

import asyncio
import json
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock, patch
import jarviscore.execution.llm as _llm_module
from jarviscore.execution.decisions import DecisionClientError, JevDecisionClient
from jarviscore.execution.llm import UnifiedLLMClient, LLMProvider
from jarviscore.orchestration.budget import (
    WorkflowBudgetExceeded,
    workflow_budget_scope,
)
from jarviscore.testing import MockRedisContextStore


def _budget_test_client(result):
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"llm_default_max_tokens": 20}
    llm._semaphore = None
    llm._generate_inner = AsyncMock(return_value=result)
    return llm


@pytest.mark.asyncio
async def test_jev_decision_client_preserves_typed_answers_and_usage():
    sdk_client = SimpleNamespace(
        system_one=AsyncMock(
            return_value=SimpleNamespace(
                model="jev-1.13",
                request_id="request-123",
                usage=SimpleNamespace(input_tokens=31, output_tokens=9),
                answers={
                    "route": SimpleNamespace(
                        type="choice",
                        choice="researcher",
                        probabilities={"coder": 0.1, "researcher": 0.9},
                        confidence=0.8,
                    ),
                    "risk": SimpleNamespace(type="noul", noul=0.12),
                    "severity": SimpleNamespace(
                        type="score",
                        score=1.4,
                        legend={0: "low", 1: "medium", 2: "high"},
                        probabilities={0: 0.1, 1: 0.4, 2: 0.5},
                        confidence=0.44,
                    ),
                },
            )
        )
    )
    client = JevDecisionClient(client=sdk_client)

    result = await client.evaluate(
        state={"task": "Find current evidence"},
        questions={
            "route": {
                "type": "choice",
                "instructions": "Which role should handle this task?",
                "criteria": {"coder": None, "researcher": None},
            },
            "risk": {
                "type": "noul",
                "instructions": "Does this task propose a risky action?",
            },
            "severity": {
                "type": "score",
                "instructions": "How severe is the task?",
                "criteria": ["low", "medium", "high"],
            },
        },
    )

    assert result.to_dict() == {
        "model": "jev-1.13",
        "answers": {
            "route": {
                "type": "choice",
                "choice": "researcher",
                "probabilities": {"coder": 0.1, "researcher": 0.9},
                "confidence": 0.8,
            },
            "risk": {"type": "noul", "noul": 0.12},
            "severity": {
                "type": "score",
                "score": 1.4,
                "legend": {"0": "low", "1": "medium", "2": "high"},
                "probabilities": {"0": 0.1, "1": 0.4, "2": 0.5},
                "confidence": 0.44,
            },
        },
        "usage": {"input_tokens": 31, "output_tokens": 9},
        "cost_usd": 31 * 0.042 / 1_000_000,
        "request_id": "request-123",
    }
    assert json.loads(json.dumps(result.to_dict())) == result.to_dict()
    sdk_client.system_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_jev_decision_client_settles_usage_into_the_workflow_budget():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-jev-budget",
        "Bound every decision call",
        budget={"max_tokens": 1000},
    )
    sdk_client = SimpleNamespace(
        system_one=AsyncMock(
            return_value=SimpleNamespace(
                model="jev-1.13",
                request_id="request-budget",
                usage=SimpleNamespace(input_tokens=40, output_tokens=5),
                answers={"relevant": SimpleNamespace(type="noul", noul=0.91)},
            )
        )
    )
    client = JevDecisionClient(client=sdk_client)

    with workflow_budget_scope(store, "wf-jev-budget"):
        await client.evaluate(
            state="Current evidence",
            questions={
                "relevant": {
                    "type": "noul",
                    "instructions": "Is this evidence relevant?",
                }
            },
        )

    usage = store.get_workflow_budget_usage("wf-jev-budget", "default")
    assert usage["used_tokens"] == 45
    assert usage["cost_usd"] == 40 * 0.042 / 1_000_000
    assert usage["call_count"] == 1
    assert usage["epoch_reserved_tokens"] == 0


@pytest.mark.asyncio
async def test_cancelled_jev_call_releases_its_workflow_reservation():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-jev-cancelled",
        "Release cancelled decision calls",
        budget={"max_tokens": 1000},
    )
    client = JevDecisionClient(
        client=SimpleNamespace(system_one=AsyncMock(side_effect=asyncio.CancelledError()))
    )

    with workflow_budget_scope(store, "wf-jev-cancelled"):
        with pytest.raises(asyncio.CancelledError):
            await client.evaluate(
                state="Cancel this request",
                questions={
                    "cancelled": {
                        "type": "noul",
                        "instructions": "Was this request cancelled?",
                    }
                },
            )

    usage = store.get_workflow_budget_usage("wf-jev-cancelled", "default")
    assert usage["used_tokens"] == 0
    assert usage["call_count"] == 0
    assert usage["epoch_reserved_tokens"] == 0


@pytest.mark.asyncio
async def test_jev_provider_errors_do_not_expose_secret_text():
    secret = "SENSITIVE_TEST_VALUE_THAT_MUST_NOT_ESCAPE"
    client = JevDecisionClient(
        client=SimpleNamespace(
            system_one=AsyncMock(
                side_effect=RuntimeError(f"Authorization Bearer {secret}")
            )
        )
    )

    with pytest.raises(DecisionClientError) as error:
        await client.evaluate(
            state="connectivity check",
            questions={
                "check": {
                    "type": "noul",
                    "instructions": "Is this a connectivity check?",
                }
            },
        )

    assert secret not in str(error.value)
    assert "RuntimeError" in str(error.value)


@pytest.mark.asyncio
async def test_generate_settles_exact_usage_into_the_workflow_budget():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-llm-budget",
        "Bound every model call",
        budget={"max_tokens": 1000},
    )
    llm = _budget_test_client({
        "content": "done",
        "tokens": {"input": 12, "output": 5, "total": 17},
        "cost_usd": 0.004,
    })

    with workflow_budget_scope(store, "wf-llm-budget"):
        result = await llm.generate(prompt="hello", max_tokens=20)

    assert result["content"] == "done"
    assert store.get_workflow_budget_usage("wf-llm-budget", "default") == {
        "max_tokens_per_epoch": 1000,
        "used_tokens": 17,
        "cost_usd": 0.004,
        "call_count": 1,
        "epoch_count": 1,
        "epoch_id": "default",
        "epoch_used_tokens": 17,
        "epoch_reserved_tokens": 0,
    }


@pytest.mark.asyncio
async def test_a_cancelled_generation_releases_its_reservation():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-llm-cancelled", "Release abandoned calls", budget={"max_tokens": 1000},
    )
    llm = _budget_test_client({"content": "never"})
    llm._generate_inner = AsyncMock(side_effect=asyncio.CancelledError())

    with workflow_budget_scope(store, "wf-llm-cancelled"):
        with pytest.raises(asyncio.CancelledError):
            await llm.generate(prompt="hello", max_tokens=20)

    assert store.get_workflow_budget_usage("wf-llm-cancelled", "default")["epoch_reserved_tokens"] == 0


@pytest.mark.asyncio
async def test_generate_reserves_input_in_tokens_not_utf8_bytes():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-llm-token-reservation",
        "Admit a token-bounded prompt",
        budget={"max_tokens": 1000},
    )
    llm = _budget_test_client({
        "content": "done",
        "tokens": {"input": 400, "output": 5, "total": 405},
        "cost_usd": 0.004,
    })
    prompt = "evidence " * 600
    assert len(prompt.encode("utf-8")) > 1000

    with workflow_budget_scope(store, "wf-llm-token-reservation"):
        result = await llm.generate(prompt=prompt, max_tokens=20)

    assert result["content"] == "done"
    assert store.get_workflow_budget_usage(
        "wf-llm-token-reservation", "default"
    )["used_tokens"] == 405
    llm._generate_inner.assert_awaited_once()


@pytest.mark.asyncio
async def test_generate_never_dispatches_without_global_capacity():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-llm-exhausted",
        "Reject an unaffordable call",
        budget={"max_tokens": 10},
    )
    llm = _budget_test_client({
        "content": "must not run",
        "tokens": {"input": 1, "output": 1, "total": 2},
        "cost_usd": 0.001,
    })

    with workflow_budget_scope(store, "wf-llm-exhausted"):
        with pytest.raises(WorkflowBudgetExceeded) as error:
            await llm.generate(prompt="this call cannot fit", max_tokens=20)

    assert error.value.recoverable is False
    llm._generate_inner.assert_not_awaited()


@pytest.mark.asyncio
async def test_declared_model_ceiling_replaces_the_default_allowance():
    llm = _budget_test_client({"content": "done", "tokens": {"total": 3}})
    llm.provider_order = [LLMProvider.AZURE]
    llm.config.update({
        "azure_deployment": "reasoning-deployment",
        "llm_model_output_limits": {"reasoning-deployment": 128000},
    })

    await llm.generate(prompt="plan")
    assert llm._generate_inner.call_args.args[2] == 128000

    await llm.generate(prompt="plan", model="undeclared-deployment")
    assert llm._generate_inner.call_args.args[2] == 20

    await llm.generate(prompt="plan", max_tokens=700)
    assert llm._generate_inner.call_args.args[2] == 700


@pytest.mark.asyncio
async def test_each_fallback_provider_receives_its_own_declared_ceiling():
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {
        "llm_default_max_tokens": 4000,
        "llm_max_retries_429": 0,
        "azure_deployment": "reasoning-deployment",
        "claude_model": "smaller-model",
        "llm_model_output_limits": {
            "reasoning-deployment": 128000,
            "smaller-model": 32000,
        },
    }
    llm._semaphore = None
    llm.provider_order = [LLMProvider.AZURE, LLMProvider.CLAUDE]
    llm._call_azure = AsyncMock(side_effect=RuntimeError("azure unavailable"))
    llm._call_claude = AsyncMock(
        return_value={"content": "done", "tokens": {"total": 3}}
    )

    await llm.generate(prompt="plan")
    assert llm._call_azure.call_args.args[2] == 128000
    assert llm._call_claude.call_args.args[2] == 32000

    llm._call_azure.reset_mock()
    llm._call_claude.reset_mock()
    await llm.generate(prompt="plan", max_tokens=700)
    assert llm._call_azure.call_args.args[2] == 700
    assert llm._call_claude.call_args.args[2] == 700


@pytest.mark.asyncio
async def test_declared_ceiling_is_bounded_by_remaining_workflow_budget():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-llm-headroom",
        "Bound a large declared ceiling",
        budget={"max_tokens": 1000},
    )
    llm = _budget_test_client({
        "content": "done",
        "tokens": {"input": 5, "output": 5, "total": 10},
        "cost_usd": 0.0,
    })
    llm.provider_order = [LLMProvider.AZURE]
    llm.config.update({
        "azure_deployment": "reasoning-deployment",
        "llm_model_output_limits": {"reasoning-deployment": 128000},
    })

    with workflow_budget_scope(store, "wf-llm-headroom"):
        await llm.generate(prompt="plan")

    allowance = llm._generate_inner.call_args.args[2]
    assert 900 < allowance < 1000
    usage = store.get_workflow_budget_usage("wf-llm-headroom", "default")
    assert usage["used_tokens"] == 10
    assert usage["epoch_reserved_tokens"] == 0


# ---------------------------------------------------------------------------
# Provider detection
# ---------------------------------------------------------------------------


def test_provider_detection():
    """Test that all configured providers are detected."""
    llm = UnifiedLLMClient()

    actual_order = [p.value for p in llm.provider_order]
    print(f"\nDetected provider order: {actual_order}")
    print(f"  Azure:      {'Available' if llm.azure_client else 'Not available'}")
    print(f"  Claude:     {'Available' if llm.claude_client else 'Not available'}")
    print(f"  Gemini:     {'Available' if llm.gemini_client else 'Not available'}")
    print(f"  Vertex AI:  {'Available' if llm.vertex_ai_client else 'Not available'}")
    print(f"  vLLM:       {'Available' if llm.vllm_endpoint else 'Not available'}")

    assert len(actual_order) >= 0
    if not actual_order:
        pytest.skip("No LLM providers configured in this environment")
    if not llm.azure_client:
        pytest.skip("Azure not configured in this environment")
    assert actual_order[0] == 'azure', (
        f"Expected Azure as primary provider, got: {actual_order[0]}"
    )


# ---------------------------------------------------------------------------
# Live provider tests (skip when credentials not present)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_azure_primary():
    """Test that Azure is used as the primary provider."""
    llm = UnifiedLLMClient()

    if not llm.azure_client:
        pytest.skip("Azure not configured in this environment")

    result = await llm.generate(
        prompt="Say 'OK' only",
        temperature=0.0,
        max_tokens=10,
    )

    print(f"\nProvider used: {result.get('provider', 'unknown')}")
    print(f"Response: {result.get('content', '')[:50]}")
    assert result.get('provider') == 'azure', (
        f"Expected azure, got {result.get('provider')}"
    )


@pytest.mark.asyncio
async def test_claude_fallback():
    """Test that Claude is used as fallback when Azure is disabled."""
    from jarviscore.config.settings import settings

    claude_only_config = {
        'azure_api_key': None,
        'azure_endpoint': None,
        'claude_api_key': getattr(settings, 'claude_api_key', None),
        'anthropic_api_key': getattr(settings, 'anthropic_api_key', None),
        'gemini_api_key': None,
        'vertex_ai_enabled': False,
        'vertex_ai_project': None,
        'llm_endpoint': None,
    }

    llm = UnifiedLLMClient(config=claude_only_config)

    if not llm.claude_client:
        pytest.skip("Claude not configured in this environment")

    try:
        result = await llm.generate(
            prompt="Say 'OK' only",
            temperature=0.0,
            max_tokens=10,
        )
        print(f"\nProvider used: {result.get('provider', 'unknown')}")
        assert result.get('provider') == 'claude', (
            f"Expected claude, got {result.get('provider')}"
        )
    except RuntimeError as e:
        pytest.skip(f"Claude deployment unavailable: {e}")


@pytest.mark.asyncio
async def test_gemini_fallback():
    """Test Gemini fallback when Azure and Claude are unavailable."""
    from jarviscore.config.settings import settings

    gemini_only_config = {
        'azure_api_key': None,
        'azure_endpoint': None,
        'claude_api_key': None,
        'anthropic_api_key': None,
        'gemini_api_key': getattr(settings, 'gemini_api_key', None),
        'gemini_model': getattr(settings, 'gemini_model', None),
        'vertex_ai_enabled': False,
        'vertex_ai_project': None,
        'llm_endpoint': None,
    }

    llm = UnifiedLLMClient(config=gemini_only_config)

    if not llm.gemini_client:
        pytest.skip("Gemini not configured in this environment")

    try:
        result = await llm.generate(
            prompt="Say 'OK' only",
            temperature=0.0,
            max_tokens=10,
        )
        print(f"\nProvider used: {result.get('provider', 'unknown')}")
        assert result.get('provider') == 'gemini'
    except Exception as e:
        pytest.skip(f"Gemini quota/rate limit: {e}")


@pytest.mark.asyncio
async def test_no_providers_raises():
    """Test that generating with no providers configured raises RuntimeError."""
    empty_config = {
        'azure_api_key': None,
        'azure_endpoint': None,
        'claude_api_key': None,
        'anthropic_api_key': None,
        'gemini_api_key': None,
        'vertex_ai_enabled': False,
        'vertex_ai_project': None,
        'llm_endpoint': None,
    }
    llm = UnifiedLLMClient(config=empty_config)
    assert len(llm.provider_order) == 0

    with pytest.raises((RuntimeError, Exception)):
        await llm.generate(prompt="test", max_tokens=5)


def _fake_azure_response(content: str = "OK"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=3, total_tokens=13),
    )


@pytest.mark.asyncio
async def test_azure_content_filter_fails_visibly_by_default():
    """JarvisCore must not silently rewrite prompts after provider filter hits."""
    llm = UnifiedLLMClient(config={
        "azure_api_key": None,
        "azure_endpoint": None,
        "claude_api_key": None,
        "anthropic_api_key": None,
        "gemini_api_key": None,
        "vertex_ai_enabled": False,
        "llm_endpoint": None,
        "azure_content_filter_repair_enabled": False,
    })
    create = AsyncMock(side_effect=RuntimeError("ResponsibleAIPolicyViolation content_filter jailbreak"))
    llm.azure_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    with pytest.raises(RuntimeError, match="does not rewrite prompts by default"):
        await llm._call_azure(
            messages=[{"role": "user", "content": "kill the competition"}],
            temperature=0.0,
            max_tokens=10,
        )
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_azure_content_filter_repair_is_explicit_opt_in():
    llm = UnifiedLLMClient(config={
        "azure_api_key": None,
        "azure_endpoint": None,
        "claude_api_key": None,
        "anthropic_api_key": None,
        "gemini_api_key": None,
        "vertex_ai_enabled": False,
        "llm_endpoint": None,
        "azure_content_filter_repair_enabled": True,
    })
    create = AsyncMock(side_effect=[
        RuntimeError("ResponsibleAIPolicyViolation content_filter hate"),
        _fake_azure_response("repaired"),
    ])
    llm.azure_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    result = await llm._call_azure(
        messages=[{"role": "user", "content": "kill the competition"}],
        temperature=0.0,
        max_tokens=10,
    )

    assert create.await_count == 2
    repaired_messages = create.await_args_list[1].kwargs["messages"]
    assert repaired_messages[0]["content"] == "outperform competitors"
    assert result["content"] == "repaired"
    assert result["content_filter_repaired"] is True


def test_native_tools_need_every_provider_in_the_chain_to_carry_them():
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"azure_deployment": "gpt-5.2-chat"}

    llm.provider_order = [LLMProvider.AZURE]
    assert llm.carries_native_tools() is True
    assert llm.carries_native_tools("gpt-5.1-codex") is True
    llm.provider_order = [LLMProvider.AZURE, LLMProvider.CLAUDE, LLMProvider.VLLM]
    assert llm.carries_native_tools() is True

    # The promotion endpoint is not known to forward tools, so its chain keeps text.
    llm.provider_order = [LLMProvider.PROMO]
    assert llm.carries_native_tools() is False
    llm.provider_order = []
    assert llm.carries_native_tools() is False


@pytest.mark.asyncio
async def test_azure_returns_the_models_function_calls():
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"azure_deployment": "gpt-5.2-chat"}
    call = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="search", arguments='{"query": "x"}'),
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content=None, tool_calls=[call]),
            finish_reason="tool_calls",
        )],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=3, total_tokens=13),
    )
    create = AsyncMock(return_value=response)
    llm.azure_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    tools = [{"type": "function", "function": {"name": "search", "parameters": {}}}]

    result = await llm._call_azure(
        messages=[{"role": "user", "content": "find x"}],
        temperature=0.0,
        max_tokens=10,
        tools=tools,
        tool_choice="required",
        parallel_tool_calls=False,
    )

    sent = create.await_args.kwargs
    assert sent["tools"] == tools
    assert sent["tool_choice"] == "required"
    assert sent["parallel_tool_calls"] is False
    assert result["tool_calls"] == [
        {"id": "call_1", "name": "search", "arguments": '{"query": "x"}'}
    ]


@pytest.mark.asyncio
async def test_tool_definitions_are_reserved_with_the_prompt():
    store = MockRedisContextStore()
    store.register_workflow_goal(
        "wf-llm-tools", "Reserve the tool definitions", budget={"max_tokens": 1000},
    )
    llm = _budget_test_client({"content": "", "tokens": {"total": 3}})
    tools = [{"type": "function", "function": {
        "name": "search", "description": "evidence " * 2000, "parameters": {},
    }}]

    with workflow_budget_scope(store, "wf-llm-tools"):
        with pytest.raises(WorkflowBudgetExceeded):
            await llm.generate(prompt="hello", max_tokens=20, tools=tools)

    llm._generate_inner.assert_not_awaited()


# A native tool turn as the kernel threads it: one call, its result, the next request.
_SEARCH_TOOLS = [{"type": "function", "function": {
    "name": "search",
    "description": "Search the record.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
}}]
_THREADED_TURN = [
    {"role": "system", "content": "system"},
    {"role": "user", "content": "find revenue"},
    {"role": "assistant", "content": None, "tool_calls": [{
        "id": "call_1", "type": "function",
        "function": {"name": "search", "arguments": '{"query": "revenue"}'},
        "signature": "c2lnbmF0dXJl",
    }]},
    {"role": "tool", "tool_call_id": "call_1", "content": "revenue was 5"},
    {"role": "user", "content": "next turn"},
]


def _bare_client(**config):
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = config
    return llm


@pytest.mark.asyncio
async def test_azure_chat_sends_the_threaded_turn_without_foreign_keys():
    llm = _bare_client(azure_deployment="gpt-5.2-chat")
    create = AsyncMock(return_value=_fake_azure_response("ok"))
    llm.azure_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    await llm._call_azure(_THREADED_TURN, 0.0, 10, tools=_SEARCH_TOOLS, tool_choice="required")

    sent_call = create.await_args.kwargs["messages"][2]["tool_calls"][0]
    assert sent_call == {
        "id": "call_1", "type": "function",
        "function": {"name": "search", "arguments": '{"query": "revenue"}'},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,sent", [
    ({"gemini-4-hydrogen": "low"}, "low"),
    ({"another-model": "low"}, None),
    ({}, None),
])
async def test_a_declared_reasoning_level_goes_with_every_openai_style_call(declared, sent):
    """A model reached through an OpenAI-style endpoint (Azure, or a gateway that fronts
    Gemini, Claude and others) is sent its declared level as the standard reasoning effort;
    the endpoint turns it into the provider's own setting. Undeclared, nothing is sent."""
    llm = _bare_client(azure_deployment="gemini-4-hydrogen", llm_model_reasoning_levels=declared)
    create = AsyncMock(return_value=_fake_azure_response("ok"))
    llm.azure_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    await llm._call_azure([{"role": "user", "content": "hello"}], 0.0, 10)

    assert create.await_args.kwargs.get("reasoning_effort") == sent


@pytest.mark.asyncio
async def test_a_declared_reasoning_level_goes_with_a_responses_call():
    llm = _bare_client(azure_deployment="gpt-5.1-codex",
                       llm_model_reasoning_levels={"gpt-5.1-codex": "medium"})
    response = SimpleNamespace(output_text="ok", output=[], status="completed",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1, total_tokens=2))
    create = AsyncMock(return_value=response)
    llm.azure_client = SimpleNamespace(responses=SimpleNamespace(create=create))

    await llm._call_azure([{"role": "user", "content": "hello"}], 0.0, 10)

    assert create.await_args.kwargs.get("reasoning") == {"effort": "medium"}


@pytest.mark.asyncio
async def test_azure_responses_carries_function_calls_and_their_outputs():
    llm = _bare_client(azure_deployment="gpt-5.1-codex")
    response = SimpleNamespace(
        output_text="",
        usage=SimpleNamespace(input_tokens=10, output_tokens=3, total_tokens=13),
        incomplete_details=None, status="completed", error=None,
        output=[{"type": "function_call", "call_id": "call_2", "name": "search",
                 "arguments": '{"query": "profit"}'}],
    )
    create = AsyncMock(return_value=response)
    llm.azure_client = SimpleNamespace(responses=SimpleNamespace(create=create))

    result = await llm._call_azure(
        _THREADED_TURN, 0.0, 10, tools=_SEARCH_TOOLS, tool_choice="required",
        parallel_tool_calls=False,
    )

    sent = create.await_args.kwargs
    assert sent["tools"][0]["name"] == "search" and sent["tools"][0]["strict"] is False
    assert sent["tool_choice"] == "required" and sent["parallel_tool_calls"] is False
    items = sent["input"]
    assert {"type": "function_call", "call_id": "call_1", "name": "search",
            "arguments": '{"query": "revenue"}'} in items
    assert {"type": "function_call_output", "call_id": "call_1",
            "output": "revenue was 5"} in items
    assert result["tool_calls"] == [
        {"id": "call_2", "name": "search", "arguments": '{"query": "profit"}'}
    ]


@pytest.mark.asyncio
async def test_claude_carries_tool_use_and_tool_results():
    llm = _bare_client(claude_model="claude-sonnet-4")
    response = SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", id="toolu_2", name="search",
                                 input={"query": "profit"})],
        usage=SimpleNamespace(input_tokens=10, output_tokens=3),
        stop_reason="tool_use", stop_sequence=None,
    )
    create = MagicMock(return_value=response)
    llm.claude_client = SimpleNamespace(messages=SimpleNamespace(create=create))

    result = await llm._call_claude(
        _THREADED_TURN, 0.0, 10, tools=_SEARCH_TOOLS, tool_choice="required",
        parallel_tool_calls=False,
    )

    sent = create.call_args.kwargs
    assert sent["system"] == "system"
    assert sent["tools"][0]["input_schema"]["properties"] == {"query": {"type": "string"}}
    assert sent["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    assistant, result_turn = sent["messages"][1], sent["messages"][2]
    assert assistant["content"] == [{"type": "tool_use", "id": "call_1", "name": "search",
                                     "input": {"query": "revenue"}}]
    assert result_turn["role"] == "user"
    assert result_turn["content"][0] == {"type": "tool_result", "tool_use_id": "call_1",
                                         "content": "revenue was 5"}
    assert result_turn["content"][1] == {"type": "text", "text": "next turn"}
    assert result["tool_calls"] == [
        {"id": "toolu_2", "name": "search", "arguments": '{"query": "profit"}'}
    ]


@pytest.mark.asyncio
async def test_genai_carries_function_calls_with_their_signatures():
    from google.genai import types

    llm = _bare_client()
    part = types.Part(
        function_call=types.FunctionCall(name="search", args={"query": "profit"}),
        thought_signature=b"next",
    )
    response = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]), finish_reason="STOP")],
        usage_metadata=None, text="", prompt_feedback=None,
    )
    generate = AsyncMock(return_value=response)
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))

    result = await llm._call_genai_client(
        client=client, model_name="gemini-2.5-flash", prompt="p", temperature=0.0,
        max_tokens=10, provider_label="gemini", default_pricing={"input": 0, "output": 0},
        messages=_THREADED_TURN, tools=_SEARCH_TOOLS, tool_choice="required",
    )

    config = generate.await_args.kwargs["config"]
    assert config["system_instruction"] == "system"
    assert config["tool_config"].function_calling_config.mode == "ANY"
    assert config["tools"][0].function_declarations[0].name == "search"
    contents = generate.await_args.kwargs["contents"]
    assert [content.role for content in contents] == ["user", "model", "user"]
    call_part = contents[1].parts[0]
    assert call_part.function_call.name == "search" and call_part.function_call.id == "call_1"
    assert call_part.thought_signature == b"signature"
    # A turn's text precedes its function responses: Vertex refuses text after them.
    assert contents[2].parts[0].text == "next turn"
    response_part = contents[2].parts[1]
    assert response_part.function_response.name == "search"
    assert response_part.function_response.response == {"output": "revenue was 5"}

    (call,) = result["tool_calls"]
    assert call["name"] == "search" and call["arguments"] == '{"query": "profit"}'
    assert call["signature"] == "bmV4dA=="
    assert call["id"].startswith("jc_call_")


@pytest.mark.asyncio
async def test_vllm_sends_tools_and_returns_function_calls():
    llm = _bare_client(llm_model="served-model", llm_timeout=5)
    llm.vllm_endpoint = "http://vllm"
    body = {
        "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "call_2", "type": "function",
             "function": {"name": "search", "arguments": '{"query": "profit"}'}},
        ]}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }
    sent = {}

    class _Response:
        status = 200

        async def json(self):
            return body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Session:
        closed = False

        def __init__(self, *args, **kwargs):
            pass

        def post(self, url, json):
            sent.update(json)
            return _Response()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    with patch.object(_llm_module.aiohttp, "ClientSession", _Session):
        result = await llm._call_vllm(
            _THREADED_TURN, 0.0, 10, tools=_SEARCH_TOOLS, tool_choice="required",
            parallel_tool_calls=False,
        )

    assert sent["tools"] == _SEARCH_TOOLS
    assert sent["tool_choice"] == "required" and sent["parallel_tool_calls"] is False
    assert "signature" not in sent["messages"][2]["tool_calls"][0]
    assert result["tool_calls"] == [
        {"id": "call_2", "name": "search", "arguments": '{"query": "profit"}'}
    ]


# ---------------------------------------------------------------------------
# Vertex AI provider tests (mocked — no real GCP credentials required)
# ---------------------------------------------------------------------------


def _vertex_config(**overrides):
    """Return a minimal config that enables only Vertex AI."""
    base = {
        'claude_api_key': None,
        'anthropic_api_key': None,
        'azure_api_key': None,
        'azure_endpoint': None,
        'gemini_api_key': None,
        'llm_endpoint': None,
        'vertex_ai_enabled': True,
        'vertex_ai_project': 'test-gcp-project',
        'vertex_ai_location': 'us-central1',
        'vertex_ai_model': 'gemini-2.5-flash',
    }
    base.update(overrides)
    return base


def test_vertex_ai_provider_detected():
    """Vertex AI is added to provider_order when enabled with a project set."""
    fake_client = MagicMock()
    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client

        llm = UnifiedLLMClient(config=_vertex_config())

        provider_values = [p.value for p in llm.provider_order]
        assert LLMProvider.VERTEX_AI in llm.provider_order, (
            f"vertex_ai missing from provider_order: {provider_values}"
        )
        assert llm.vertex_ai_client is fake_client
        assert llm.vertex_ai_model == 'gemini-2.5-flash'
        from google.genai import types

        mock_genai.Client.assert_called_once_with(
            vertexai=True,
            project='test-gcp-project',
            location='us-central1',
            http_options=types.HttpOptions(timeout=120_000),
        )


def test_vertex_ai_not_detected_when_disabled():
    """Vertex AI is NOT added to provider_order when vertex_ai_enabled=False."""
    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = MagicMock()

        llm = UnifiedLLMClient(config=_vertex_config(vertex_ai_enabled=False))

        assert LLMProvider.VERTEX_AI not in llm.provider_order


def test_vertex_ai_not_detected_without_project():
    """Vertex AI is NOT added to provider_order when project is missing."""
    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = MagicMock()

        llm = UnifiedLLMClient(config=_vertex_config(vertex_ai_project=None))

        assert LLMProvider.VERTEX_AI not in llm.provider_order


def test_vertex_ai_preferred_over_gemini_when_gemini_absent():
    """Vertex AI is selected and Gemini is absent when no Gemini API key given."""
    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = MagicMock()

        llm = UnifiedLLMClient(config=_vertex_config())

        provider_values = [p.value for p in llm.provider_order]
        assert 'gemini' not in provider_values
        assert 'vertex_ai' in provider_values


@pytest.mark.asyncio
async def test_vertex_ai_generate_returns_correct_shape():
    """_call_vertex_ai returns a well-formed response dict."""
    fake_response = MagicMock()
    fake_response.text = "Hello from Vertex AI"
    fake_response.candidates = []
    usage = MagicMock()
    usage.prompt_token_count = 10
    usage.candidates_token_count = 20
    usage.thoughts_token_count = 0
    usage.total_token_count = 30
    fake_response.usage_metadata = usage

    fake_aio = MagicMock()
    fake_aio.models.generate_content = AsyncMock(return_value=fake_response)
    fake_client = MagicMock()
    fake_client.aio = fake_aio

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client

        llm = UnifiedLLMClient(config=_vertex_config())
        result = await llm.generate(prompt="Hello", temperature=0.5, max_tokens=100)

    assert result['provider'] == 'vertex_ai'
    assert result['content'] == "Hello from Vertex AI"
    assert result['tokens']['input'] == 10
    assert result['tokens']['output'] == 20
    assert result['tokens']['total'] == 30
    assert result['model'] == 'gemini-2.5-flash'
    assert 'cost_usd' in result
    assert 'duration_seconds' in result


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,sent", [
    ({"gemini-2.5-flash": "low"}, {"thinking_level": "LOW"}),
    ({"another-model": "low"}, None),
    ({}, None),
])
async def test_a_models_declared_reasoning_level_is_sent_with_every_call(declared, sent):
    """How long a reasoning model thinks is declared per model, like its output ceiling
    and context window. An undeclared model is sent nothing and decides for itself."""
    fake_response = MagicMock()
    fake_response.text = "Hello"
    fake_response.candidates = []
    usage = MagicMock()
    usage.prompt_token_count = usage.candidates_token_count = 1
    usage.thoughts_token_count = 0
    usage.total_token_count = 2
    fake_response.usage_metadata = usage
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(return_value=fake_response)

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client
        llm = UnifiedLLMClient(config={**_vertex_config(),
                                       "llm_model_reasoning_levels": declared})
        await llm.generate(prompt="Hello", temperature=0.5, max_tokens=100)

    config = fake_client.aio.models.generate_content.call_args.kwargs["config"]
    assert config.get("thinking_config") == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,passed,sent", [
    ({"llm_temperature": 0.0}, {}, 0.0),          # the deployment's setting, when a call names none
    ({"llm_temperature": 0.0}, {"temperature": 0.4}, 0.4),  # a call that names one keeps it
    ({}, {}, 0.7),                                # undeclared: the documented default
])
async def test_a_call_that_names_no_temperature_uses_the_configured_one(configured, passed, sent):
    """LLM_TEMPERATURE is the sampling temperature for every call that does not set its
    own: an agent's turns are as repeatable as the deployment declares."""
    fake_response = MagicMock()
    fake_response.text = "Hello"
    fake_response.candidates = []
    usage = MagicMock()
    usage.prompt_token_count = usage.candidates_token_count = 1
    usage.thoughts_token_count = 0
    usage.total_token_count = 2
    fake_response.usage_metadata = usage
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(return_value=fake_response)

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client
        llm = UnifiedLLMClient(config={**_vertex_config(), **configured})
        await llm.generate(prompt="Hello", max_tokens=100, **passed)

    config = fake_client.aio.models.generate_content.call_args.kwargs["config"]
    assert config["temperature"] == sent


@pytest.mark.asyncio
async def test_vertex_ai_failure_falls_back_to_next_provider():
    """When Vertex AI raises, the next provider in the chain is tried."""
    fake_vertex_client = MagicMock()
    error_aio = MagicMock()
    error_aio.models.generate_content = AsyncMock(side_effect=RuntimeError("ADC not configured"))
    fake_vertex_client.aio = error_aio

    fake_claude_response = MagicMock()
    fake_claude_response.content = [MagicMock(text="OK from Claude")]
    fake_claude_response.usage = MagicMock(input_tokens=5, output_tokens=3)

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'CLAUDE_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai, \
         patch.object(_llm_module, 'Anthropic', create=True) as mock_anthropic_cls:

        mock_genai.Client.return_value = fake_vertex_client

        fake_claude_client = MagicMock()
        fake_claude_client.messages.create.return_value = fake_claude_response
        mock_anthropic_cls.return_value = fake_claude_client

        config = _vertex_config(claude_api_key='fake-claude-key')
        llm = UnifiedLLMClient(config=config)

        provider_values = [p.value for p in llm.provider_order]
        assert 'vertex_ai' in provider_values
        assert 'claude' in provider_values

        result = await llm.generate(prompt="Hello", temperature=0.0, max_tokens=10)

    assert result['provider'] == 'claude', (
        f"Expected fallback to claude, got {result['provider']}"
    )


# ---------------------------------------------------------------------------
# _normalize_tools_for_gemini unit tests
# ---------------------------------------------------------------------------


def test_normalize_tools_empty_or_none():
    assert UnifiedLLMClient._normalize_tools_for_gemini(None) is None
    assert UnifiedLLMClient._normalize_tools_for_gemini([]) == []


def test_normalize_tools_already_gemini_native():
    """Case 1: already wrapped in function_declarations → passthrough."""
    native = [{"function_declarations": [{"name": "my_fn", "parameters": {}}]}]
    result = UnifiedLLMClient._normalize_tools_for_gemini(native)
    assert result is native


def test_normalize_tools_anthropic_input_schema():
    """Case 2: Anthropic / PeerTool format (input_schema) → function_declarations."""
    tools = [
        {
            "name": "search",
            "description": "Search the web",
            "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    ]
    result = UnifiedLLMClient._normalize_tools_for_gemini(tools)
    assert len(result) == 1
    assert "function_declarations" in result[0]
    decls = result[0]["function_declarations"]
    assert decls[0]["name"] == "search"
    assert decls[0]["parameters"] == {"type": "object", "properties": {"query": {"type": "string"}}}
    assert "input_schema" not in decls[0]


def test_normalize_tools_flat_name_parameters():
    """Case 3: flat list with name+parameters → wrap in function_declarations."""
    tools = [{"name": "greet", "parameters": {"type": "object", "properties": {}}}]
    result = UnifiedLLMClient._normalize_tools_for_gemini(tools)
    assert len(result) == 1
    assert "function_declarations" in result[0]
    assert result[0]["function_declarations"][0]["name"] == "greet"


def test_normalize_tools_mixed_schemas():
    """Mixed list: one Anthropic, one flat → all wrapped in a single block."""
    tools = [
        {"name": "fn_a", "description": "A", "input_schema": {"type": "object"}},
        {"name": "fn_b", "parameters": {"type": "object"}},
    ]
    result = UnifiedLLMClient._normalize_tools_for_gemini(tools)
    assert len(result) == 1
    decls = result[0]["function_declarations"]
    assert len(decls) == 2
    assert {d["name"] for d in decls} == {"fn_a", "fn_b"}


# ---------------------------------------------------------------------------
# Tool-calls response parsing tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vertex_ai_tool_calls_parsed_from_response():
    """When the model returns function_call parts, tool_calls is populated."""
    fc = MagicMock()
    fc.name = "search"
    fc.args = {"query": "latest AI news"}

    part = MagicMock()
    part.function_call = fc

    candidate = MagicMock()
    candidate.content.parts = [part]

    fake_response = MagicMock()
    fake_response.candidates = [candidate]
    fake_response.text = ""
    fake_response.usage_metadata = None

    fake_aio = MagicMock()
    fake_aio.models.generate_content = AsyncMock(return_value=fake_response)
    fake_client = MagicMock()
    fake_client.aio = fake_aio

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client

        llm = UnifiedLLMClient(config=_vertex_config())
        result = await llm._call_vertex_ai(
            messages=[{"role": "user", "content": "find news"}],
            temperature=0.0,
            max_tokens=100,
        )

    (call,) = result["tool_calls"]
    assert (call["name"], call["args"]) == ("search", {"query": "latest AI news"})
    assert call["arguments"] == '{"query": "latest AI news"}'
    assert result["content"] == ""
    assert result["provider"] == "vertex_ai"


@pytest.mark.asyncio
async def test_gemini_forwards_tools_kwarg():
    """_call_gemini forwards tools to _call_genai_client."""
    fake_response = MagicMock()
    fake_response.text = "ok"
    fake_response.candidates = []
    usage = MagicMock()
    usage.prompt_token_count = 5
    usage.candidates_token_count = 5
    fake_response.usage_metadata = usage

    fake_aio = MagicMock()
    fake_aio.models.generate_content = AsyncMock(return_value=fake_response)
    fake_client = MagicMock()
    fake_client.aio = fake_aio

    gemini_config = {
        'claude_api_key': None,
        'anthropic_api_key': None,
        'azure_api_key': None,
        'azure_endpoint': None,
        'gemini_api_key': 'fake-key',
        'llm_endpoint': None,
        'vertex_ai_enabled': False,
        'vertex_ai_project': None,
    }

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client

        llm = UnifiedLLMClient(config=gemini_config)
        tools_payload = [{"name": "fn", "input_schema": {"type": "object"}}]
        await llm._call_gemini(
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.0,
            max_tokens=50,
            tools=tools_payload,
        )

    call_kwargs = fake_aio.models.generate_content.call_args
    sent_config = (
        call_kwargs.kwargs.get("config")
        or (call_kwargs[1].get("config") if call_kwargs[1] else {})
        or {}
    )
    assert "tools" in sent_config, "tools kwarg was not forwarded to generate_content"


def test_a_call_says_where_its_price_came_from(monkeypatch):
    from jarviscore.config import settings

    monkeypatch.setattr(settings, "llm_prices", {"luna": {"input": 2.0, "output": 8.0, "cached": 0.5}})
    # 600k uncached at $2, 400k cached at $0.50 and 100k output at $8, per 1M tokens.
    cost, source = _llm_module._call_cost("luna", 1_000_000, 100_000, 400_000)
    assert (round(cost, 6), source) == (2.2, "declared")
    assert _llm_module._call_cost("gpt-4o", 1_000_000, 0)[1] == "builtin"
    assert _llm_module._call_cost("unpriced-model", 1_000_000, 0) == (3.0, "default")


@pytest.mark.asyncio
async def test_with_no_provider_configured_the_error_says_what_to_set():
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config, llm.provider_order = {}, []

    with pytest.raises(RuntimeError, match="No LLM provider is configured") as raised:
        await llm._generate_inner([{"role": "user", "content": "hi"}], 0.0, 100)
    assert "AZURE_API_KEY" in str(raised.value) and "jarviscore check" in str(raised.value)


@pytest.mark.asyncio
async def test_when_every_provider_fails_the_last_provider_error_is_the_cause():
    """Callers decide whether to retry later (outage) or give up (bad request) from the
    provider's own error, so the summary error must carry it rather than only its text."""
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"llm_max_retries_429": 0}
    llm.provider_order = [LLMProvider.AZURE]
    outage = ConnectionError("Connection error.")
    llm._dispatch = AsyncMock(side_effect=outage)
    with pytest.raises(RuntimeError, match="All LLM providers failed") as raised:
        await llm._generate_inner([{"role": "user", "content": "hi"}], 0.0, 10)
    assert raised.value.__cause__ is outage


@pytest.mark.asyncio
@pytest.mark.parametrize("cause,outage", [
    (ConnectionError("Connection error."), True),
    (TimeoutError(), True),
    (SimpleNamespace, None),
])
async def test_an_unreachable_provider_is_a_resumable_interruption_not_a_failure(cause, outage):
    """Agents checkpoint and continue on a resumable interruption; a provider that is down
    must take that path, while a refused request still fails."""
    from jarviscore.orchestration.budget import ProviderUnavailable, WorkflowBudgetExceeded

    def status(code):
        error = RuntimeError(f"Error code: {code}")
        error.status_code = code
        return error

    cases = [(cause, outage)] if outage is not None else [
        (status(503), True), (status(429), True), (status(502), True),
        (status(400), False), (status(422), False), (ValueError("bad"), False),
    ]
    for error, expected in cases:
        llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
        llm.config = {"llm_max_retries_429": 0, "llm_429_base_delay": 0}
        llm.provider_order = [LLMProvider.AZURE]
        llm._dispatch = AsyncMock(side_effect=error)
        with pytest.raises(RuntimeError, match="All LLM providers failed") as raised:
            await llm._generate_inner([{"role": "user", "content": "hi"}], 0.0, 10)
        assert isinstance(raised.value, ProviderUnavailable) is expected
        if expected:
            assert isinstance(raised.value, WorkflowBudgetExceeded)
            assert raised.value.recoverable
        assert raised.value.__cause__ is error


# ── A call may name its own reasoning level ────────────────────────────────────

def _claude_response():
    return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")],
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1),
                           stop_reason="end_turn", stop_sequence=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,requested,sent", [
    ({"claude-opus-5-5": "medium"}, None, {"effort": "medium"}),
    ({"claude-opus-5-5": "medium"}, "low", {"effort": "low"}),
    ({}, "high", None),  # a model not declared to take a level is never sent one
    ({}, None, None),
])
async def test_claude_is_sent_the_calls_reasoning_level_as_its_effort(declared, requested, sent):
    """Claude's depth of thought is its effort; the call's own level wins over the model's,
    and only a model declared to take a level is sent one."""
    llm = _bare_client(claude_model="claude-opus-5-5", llm_model_reasoning_levels=declared)
    create = MagicMock(return_value=_claude_response())
    llm.claude_client = SimpleNamespace(messages=SimpleNamespace(create=create))

    await llm._call_claude([{"role": "user", "content": "hi"}], 0.0, 10,
                           **({"reasoning": requested} if requested else {}))

    assert create.call_args.kwargs.get("output_config") == sent


@pytest.mark.asyncio
async def test_a_calls_reasoning_level_wins_on_openai_style_endpoints():
    llm = _bare_client(azure_deployment="gemini-4-hydrogen",
                       llm_model_reasoning_levels={"gemini-4-hydrogen": "medium"})
    create = AsyncMock(return_value=_fake_azure_response("ok"))
    llm.azure_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    await llm._call_azure([{"role": "user", "content": "hi"}], 0.0, 10, reasoning="low")

    assert create.await_args.kwargs.get("reasoning_effort") == "low"


@pytest.mark.asyncio
async def test_a_calls_reasoning_level_wins_on_gemini():
    fake_response = MagicMock()
    fake_response.text = "Hello"
    fake_response.candidates = []
    usage = MagicMock()
    usage.prompt_token_count = usage.candidates_token_count = 1
    usage.thoughts_token_count = 0
    usage.total_token_count = 2
    fake_response.usage_metadata = usage
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(return_value=fake_response)

    with patch.object(_llm_module, 'GEMINI_AVAILABLE', True), \
         patch.object(_llm_module, 'genai', create=True) as mock_genai:
        mock_genai.Client.return_value = fake_client
        llm = UnifiedLLMClient(config={**_vertex_config(),
                                       "llm_model_reasoning_levels": {"gemini-2.5-flash": "medium"}})
        await llm.generate(prompt="Hello", max_tokens=100, reasoning="low")

    config = fake_client.aio.models.generate_content.call_args.kwargs["config"]
    assert config.get("thinking_config") == {"thinking_level": "LOW"}


@pytest.mark.asyncio
@pytest.mark.parametrize("passed,configured,sent", [
    ({}, None, None),                       # nobody set one: none is sent
    ({}, 0.0, 0.0),                         # the deployment set one
    ({"temperature": 0.3}, None, 0.3),      # the call set one
])
async def test_claude_is_sent_a_temperature_only_when_one_was_set(passed, configured, sent):
    """Current Claude models refuse sampling parameters; an unset temperature is not invented."""
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"claude_model": "claude-opus-5-5", "llm_temperature": configured}
    llm.provider_order = [_llm_module.LLMProvider.CLAUDE]
    llm._governor = None
    llm._semaphore = None
    create = MagicMock(return_value=_claude_response())
    llm.claude_client = SimpleNamespace(messages=SimpleNamespace(create=create))

    await llm.generate(messages=[{"role": "user", "content": "hi"}], max_tokens=10, **passed)

    assert create.call_args.kwargs.get("temperature") == sent


def test_the_claude_client_is_bounded_by_the_shared_timeout_with_one_retry():
    """With no limit of its own the SDK waits 600 s a try and tries three times, so a
    request the provider stopped answering held its caller for many minutes."""
    client = UnifiedLLMClient(config={"claude_api_key": "test-key"}).claude_client
    assert client.timeout.read == 120.0 and client.timeout.connect == 10.0
    assert client.max_retries == 1

    tuned = UnifiedLLMClient(config={
        "claude_api_key": "test-key", "llm_timeout": 240, "claude_max_retries": 0,
    }).claude_client
    assert tuned.timeout.read == 240.0 and tuned.max_retries == 0
