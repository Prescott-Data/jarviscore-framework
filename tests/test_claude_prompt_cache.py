"""A Claude tool loop asks for Anthropic's prompt cache on the part every turn repeats."""

import asyncio
from types import SimpleNamespace

import pytest

from jarviscore.execution import native_tools
from jarviscore.execution.llm import UnifiedLLMClient, _call_cost

TOOL = [{"type": "function", "function": {"name": "t", "description": "d",
                                          "parameters": {"type": "object", "properties": {}}}}]
LOOP = [
    {"role": "system", "content": "You act for one person."},
    {"role": "user", "content": "the task"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "a long document"},
]
MARK = {"type": "ephemeral"}


def _loop(config, tools=TOOL, usage=None):
    sent = {}

    def create(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(text="ok")], stop_reason="end_turn", stop_sequence=None,
            usage=usage or SimpleNamespace(input_tokens=1, output_tokens=1),
        )

    client = UnifiedLLMClient.__new__(UnifiedLLMClient)
    client.claude_client = SimpleNamespace(messages=SimpleNamespace(create=create))
    client.config = config
    extra = {"tools": tools, "tool_choice": "auto"} if tools else {}
    out = asyncio.run(client._call_claude(LOOP, 0.7, 50, model="claude-sonnet-4", **extra))
    return sent, out


def _marks(sent):
    return sum("cache_control" in block for turn in sent["messages"] for block in turn["content"])


def test_a_tool_loops_request_marks_the_system_prompt_by_default():
    """The tools, then the system prompt, are the same on every turn of a loop: one mark at
    the end of the system prompt covers both, and the conversation is not marked."""
    sent, _ = _loop({})
    assert sent["system"] == [
        {"type": "text", "text": "You act for one person.", "cache_control": MARK}]
    assert _marks(sent) == 0 and "cache_control" not in sent["tools"][-1]


def test_a_request_with_no_tools_or_with_caching_off_is_sent_as_before():
    """A one-shot call (a plan, a summary) repeats nothing: a cache write there is only cost."""
    for config, tools in (({}, None), ({"claude_prompt_cache": False}, TOOL)):
        sent, _ = _loop(config, tools=tools)
        assert sent["system"] == "You act for one person."
        assert _marks(sent) == 0
        assert all("cache_control" not in t for t in sent.get("tools", []))


def test_with_no_system_prompt_the_last_tool_is_marked_and_the_inputs_are_left_alone():
    tools = [{"name": "a"}, {"name": "b"}]
    system, marked = native_tools.anthropic_cache_points(None, tools)
    assert system is None
    assert marked == [{"name": "a"}, {"name": "b", "cache_control": MARK}]
    assert tools == [{"name": "a"}, {"name": "b"}]  # not changed in place


def test_cache_reads_and_writes_are_counted_as_input_and_priced(monkeypatch):
    """Claude reports cached and written input beside input_tokens. All of it is input; a
    read bills at the cached rate, a write a quarter above the input rate."""
    from jarviscore.config import settings

    monkeypatch.setattr(settings, "llm_prices", {
        "claude-sonnet-4": {"input": 3.0, "output": 15.0, "cached": 0.30}})
    usage = SimpleNamespace(input_tokens=1_000, output_tokens=100,
                            cache_read_input_tokens=100_000, cache_creation_input_tokens=10_000)
    _, out = _loop({}, usage=usage)
    assert out["tokens"] == {"input": 111_000, "output": 100, "total": 111_100}
    expected = (1_000 * 3 + 100_000 * 0.30 + 10_000 * 3 * 1.25 + 100 * 15) / 1_000_000
    assert out["cost_usd"] == pytest.approx(expected)
    uncached, _ = _call_cost("claude-sonnet-4", 111_000, 100)
    assert out["cost_usd"] < uncached / 3


def test_a_declared_write_price_is_used():
    cost, _ = _call_cost("m", 0, 0, cache_written_tokens=1_000_000,
                         default={"input": 1.0, "output": 1.0, "cache_write": 2.0})
    assert cost == pytest.approx(2.0)
