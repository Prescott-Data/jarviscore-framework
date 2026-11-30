"""What the agent sees of its own work is sized by the model it runs on.

The kernel used to keep a fixed number of exchanges and a fixed number of characters of
earlier results in view, whatever the model's context held, and replaced an earlier result
with a pointer once the characters ran out. Live, a review whose findings came to 100,000
characters lost them from view on a model with room for a million tokens, and read them
again five times.

Now: everything the agent has done in a step stays in view, whole, until it would not fit
the share of the model's context the conversation may fill. Only then do the oldest whole
turns leave, the agent is told before they do, and nothing is ever swapped for a pointer.
"""

import json

from jarviscore.kernel.state import KernelState
from jarviscore.kernel.subagent import (
    BaseSubAgent,
    _checkpoint,
    _entry_tokens,
    _leaves_view_soon,
    _retain_turn_result,
    _thread_history,
    _view,
)


def turn(number, calls=1, characters=400):
    """One reply's exchanges: ``calls`` tool calls made together."""
    return [{
        "assistant": "", "observation": f"[Turn {number}.{call}] " + "word " * (characters // 5),
        "native_turn": f"t{number}", "receipt_id": f"tool:{number}.{call}",
        "tool_call": {"id": f"c{number}-{call}", "name": "read", "arguments": "{}"},
    } for call in range(calls)]


def history(turns, calls=1, characters=400):
    return [entry for number in range(turns) for entry in turn(number, calls, characters)]


def tokens(entries):
    return sum(_entry_tokens(entry) for entry in entries)


def test_everything_stays_in_view_while_it_fits_the_model():
    entries = history(turns=60, calls=7, characters=2000)   # 420 exchanges, ~840k characters
    start, visible = _view(entries, budget=tokens(entries) + 1)
    assert start == 0 and visible == entries


def test_no_result_in_view_is_replaced_by_a_pointer():
    entries = history(turns=12, calls=7, characters=20_000)  # far past the old 120k characters
    _, visible = _view(entries, budget=tokens(entries) + 1)
    messages = []
    _thread_history(messages, visible)
    shown = [message["content"] for message in messages if message["role"] == "tool"]
    assert shown == [entry["observation"] for entry in entries]
    assert not any("read_turn_result" in text for text in shown)


def test_past_the_models_room_the_oldest_whole_turns_leave_and_the_view_then_holds_still():
    entries = history(turns=40, calls=3, characters=2000)
    budget = tokens(entries) // 2
    start, visible = _view(entries, budget=budget)
    assert 0 < start < len(entries) and tokens(visible) <= budget
    # It begins with a turn's first call (Gemini signs only that one) ...
    assert entries[start]["native_turn"] != entries[start - 1]["native_turn"]
    # ... and room was made for the work to go on, so the next turns do not move it.
    grown = entries + turn(40, calls=3, characters=2000)
    again, _ = _view(grown, budget=budget, start=start)
    assert again == start


def test_the_agent_is_told_before_its_oldest_turns_leave():
    entries = history(turns=20, calls=3, characters=2000)
    used = tokens(entries)
    assert not _leaves_view_soon(entries, budget=used * 3)
    assert _leaves_view_soon(entries, budget=used + tokens(entries[-3:]))


def test_a_checkpoint_carries_what_was_in_view():
    entries = history(turns=30, calls=4, characters=500)
    start, visible = _view(entries, budget=tokens(entries) // 2)
    kept = json.loads(_checkpoint(KernelState(task="t"), visible))["conversation"]
    assert [entry["observation"] for entry in kept] == [e["observation"] for e in visible]


def test_an_earlier_result_stays_readable_however_many_calls_ago_it_was():
    variables = {}
    for call in range(1, 301):
        _retain_turn_result(variables, call, f"result {call}")
    assert variables["_turn_results"]["1"] == "result 1" and len(variables["_turn_results"]) == 300


class Client:
    def __init__(self, window, output):
        self.window, self.output = window, output

    def context_window(self, model=None):
        return self.window

    def _declared_output_allowance(self, model=None, provider=None):
        return self.output


def test_the_room_for_the_conversation_comes_from_the_model():
    class Agent(BaseSubAgent):
        def get_system_prompt(self):
            return "x"

        def setup_tools(self):
            pass

    large = Agent("a", "reader", Client(window=1_000_000, output=32_000))
    small = Agent("a", "reader", Client(window=128_000, output=8_000))
    share = BaseSubAgent.context_share
    assert large._view_budget(None) == int((1_000_000 - 32_000) * share)
    assert small._view_budget(None) == int((128_000 - 8_000) * share)
    assert 0 < share < 1


def test_a_models_context_is_declared_like_its_output_limit():
    from jarviscore.execution.llm import UnifiedLLMClient

    llm = UnifiedLLMClient.__new__(UnifiedLLMClient)
    llm.config = {"llm_model_context_windows": {"gemini-big": 1_000_000},
                  "llm_default_context_window": 128_000, "vertex_ai_model": "gemini-big"}
    llm.provider_order = []
    assert llm.context_window("gemini-big") == 1_000_000
    assert llm.context_window("some-other-model") == 128_000


def test_an_output_ceiling_that_fills_the_whole_context_is_refused_out_loud():
    """Nothing would be left for the agent's own work; it would see only its newest turn."""
    import pytest

    class Agent(BaseSubAgent):
        def get_system_prompt(self):
            return "x"

        def setup_tools(self):
            pass

    agent = Agent("a", "reader", Client(window=128_000, output=128_000))
    with pytest.raises(ValueError, match="LLM_MODEL_CONTEXT_WINDOWS"):
        agent._view_budget("gpt-5.2-chat")


def test_a_retired_view_setting_still_set_is_named_in_a_warning(monkeypatch, caplog):
    import logging

    from jarviscore.kernel import subagent

    class Agent(BaseSubAgent):
        def get_system_prompt(self):
            return "x"

        def setup_tools(self):
            pass

    monkeypatch.setenv("SUBAGENT_THREAD_RESULT_BUDGET", "120000")
    monkeypatch.setattr(subagent, "_retired_settings_noted", False)
    with caplog.at_level(logging.WARNING, logger="jarviscore.kernel.subagent"):
        Agent("a", "reader", Client(window=128_000, output=8_000))._view_budget(None)
    assert "SUBAGENT_THREAD_RESULT_BUDGET no longer apply" in caplog.text
