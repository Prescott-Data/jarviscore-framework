"""Claude requests carry only what the model is declared to accept, and Claude 5 is priced."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jarviscore.execution import native_tools
from jarviscore.execution.llm import TOKEN_PRICING, UnifiedLLMClient, _call_cost

_TOOLS = [{"type": "function", "function": {
    "name": "search", "description": "Search.", "parameters": {"type": "object", "properties": {}}}}]


def _client(**config):
    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"claude_model": "claude-opus-5-5", **config}
    create = MagicMock(return_value=SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        stop_reason="end_turn", stop_sequence=None))
    llm.claude_client = SimpleNamespace(messages=SimpleNamespace(create=create))
    return llm, create


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,sent", [
    ({}, "any"),                                   # undeclared: asked what the call asks
    ({"claude-opus-5-5": "auto"}, "auto"),         # declared to refuse forced tool use
    ({"claude-sonnet-5-5": "auto"}, "any"),        # another model's declaration
])
async def test_a_required_tool_choice_is_sent_as_declared_for_the_model(declared, sent):
    llm, create = _client(llm_model_tool_choice=declared)
    await llm._call_claude([{"role": "user", "content": "hi"}], 0.0, 10,
                           tools=_TOOLS, tool_choice="required")
    assert create.call_args.kwargs["tool_choice"]["type"] == sent


def test_only_a_required_choice_is_relaxed_and_single_calls_stay_single():
    assert native_tools.anthropic_tool_choice("none", None, forceable=False) == {"type": "none"}
    assert native_tools.anthropic_tool_choice("required", False, forceable=False) == {
        "type": "auto", "disable_parallel_tool_use": True}


@pytest.mark.parametrize("model,rates", [
    ("claude-fable-5-2", (8.00, 40.00, 0.20)),
    ("claude-fable-5-1", (10.00, 50.00, 0.25)),
    ("claude-fable-5", (10.00, 50.00, 1.00)),
    ("claude-opus-5-5", (4.00, 20.00, 0.20)),
    ("claude-opus-5", (5.00, 25.00, 0.50)),
    ("claude-opus-4-8", (5.00, 25.00, 0.50)),
    ("claude-opus-4-7", (5.00, 25.00, 0.50)),
    ("claude-sonnet-5-5", (2.00, 10.00, 0.10)),
    ("claude-sonnet-5", (2.00, 10.00, 0.20)),
    ("claude-haiku-5-5", (0.10, 0.50, 0.01)),
])
def test_claude_models_are_priced(model, rates):
    price = TOKEN_PRICING[model]
    assert (price["input"], price["output"], price["cached"]) == rates
    cost, source = _call_cost(model, 1_000_000, 1_000_000, cached_tokens=500_000)
    assert source == "builtin"
    assert cost == pytest.approx(rates[0] / 2 + rates[2] / 2 + rates[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,sent", [
    ({}, 0.0),                                 # undeclared: sent what the call asked
    ({"claude-opus-5-5": False}, None),        # declared to refuse sampling: none
    ({"claude-sonnet-5-5": False}, 0.0),       # another model's declaration
])
async def test_a_temperature_the_call_names_is_sent_only_to_a_model_that_takes_one(declared, sent):
    """The mesh planner and the classifier ask for temperature 0; a model that refuses
    sampling answered that with a 400, and the call fell to another provider."""
    llm, create = _client(llm_model_sampling=declared)
    await llm._call_claude([{"role": "user", "content": "plan"}], 0.0, 10, temperature_set=True)
    assert create.call_args.kwargs.get("temperature") == sent


def test_llm_temperature_is_unset_by_default():
    """Set by default, every call counted as one that named a temperature, so Claude 5 was
    sent 0.7 on every turn of an agent and refused it."""
    from jarviscore.config.settings import Settings

    assert Settings().llm_temperature is None
