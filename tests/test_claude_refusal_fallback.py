"""A Claude request a safety classifier declines is recorded, and asked once of a declared
fallback model; the check reads the finished message, however the turn was sent."""

import asyncio
from types import SimpleNamespace

from jarviscore.execution.llm import UnifiedLLMClient, _claude_declined

TOOLS = [{"type": "function", "function": {"name": "t", "description": "d",
                                           "parameters": {"type": "object", "properties": {}}}}]


def _refusal(category="reasoning_extraction", details_as_dict=False):
    details = {"type": "refusal", "category": category} if details_as_dict \
        else SimpleNamespace(type="refusal", category=category)
    return SimpleNamespace(
        content=[], usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
        stop_reason="refusal", stop_sequence=None, stop_details=details,
    )


def _answer(text="Two mentions."):
    return SimpleNamespace(
        content=[SimpleNamespace(text=text)],
        usage=SimpleNamespace(input_tokens=1000, output_tokens=50),
        stop_reason="end_turn", stop_sequence=None,
    )


def _client(config, replies):
    """A client whose turns are answered in order from `replies`; returns what was asked."""
    asked = []

    async def message(request_kwargs):
        asked.append(request_kwargs)
        return replies[len(asked) - 1]

    client = UnifiedLLMClient.__new__(UnifiedLLMClient)
    client.claude_client = object()
    client.config = config
    client._claude_message = message  # the one place a turn is sent, whole or streamed
    out = asyncio.run(client._call_claude(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}], 0.7, 50,
        model="claude-opus-5-5", tools=TOOLS, tool_choice="required", parallel_tool_calls=True,
        temperature_set=False,
    ))
    return asked, out


def test_a_declined_request_is_asked_once_of_the_declared_fallback_shaped_for_it():
    asked, out = _client({"claude_refusal_fallback_model": "claude-opus-4-8",
                          "llm_model_tool_choice": {"claude-opus-5-5": "auto"}},
                         [_refusal(), _answer()])
    assert [a["model"] for a in asked] == ["claude-opus-5-5", "claude-opus-4-8"]
    first, second = asked
    assert second["messages"] == first["messages"] and second["system"] == first["system"]
    assert first["tool_choice"]["type"] == "auto"   # declared: refuses forced tool use
    assert second["tool_choice"]["type"] == "any"   # undeclared: asked what the call asked
    assert out["content"] == "Two mentions." and out["finish_reason"] == "end_turn"
    assert out["model"] == "claude-opus-4-8"
    assert out["provider_metadata"]["declined"] == {
        "model": "claude-opus-5-5", "category": "reasoning_extraction"}
    assert out["tokens"] == {"input": 2000, "output": 250, "total": 2250}  # both attempts
    assert out["cost_usd"] > 0


def test_without_a_fallback_the_decline_is_returned_and_recorded():
    asked, out = _client({}, [_refusal()])
    assert len(asked) == 1
    assert out["finish_reason"] == "refusal" and out["content"] == ""
    assert out["provider_metadata"]["declined"]["category"] == "reasoning_extraction"
    asked, _ = _client({"claude_refusal_fallback_model": "claude-opus-5-5"}, [_refusal()])
    assert len(asked) == 1  # the fallback is the model that declined: not asked again


def test_a_fallback_that_declines_too_is_recorded_as_well():
    asked, out = _client({"claude_refusal_fallback_model": "claude-opus-4-8"},
                         [_refusal(), _refusal("cyber")])
    assert len(asked) == 2 and out["finish_reason"] == "refusal"
    assert out["provider_metadata"]["declined"]["fallback"] == {
        "model": "claude-opus-4-8", "category": "cyber"}


def test_the_check_reads_a_finished_message_however_it_arrived():
    """A streamed reply's final message carries stop_reason and stop_details as a whole
    reply does; the details may come as an object or as a plain dict."""
    assert _claude_declined(_refusal(), "m") == {"model": "m", "category": "reasoning_extraction"}
    assert _claude_declined(_refusal(details_as_dict=True), "m")["category"] == \
        "reasoning_extraction"
    assert _claude_declined(_answer(), "m") is None
    asked, out = _client({"claude_refusal_fallback_model": "claude-opus-4-8"},
                         [_refusal(details_as_dict=True), _answer()])
    assert len(asked) == 2 and out["provider_metadata"]["declined"]["model"] == "claude-opus-5-5"
