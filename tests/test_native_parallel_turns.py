"""A turn with several native tool calls is replayed as one assistant turn.

Gemini attaches its thought signature to the first call of a parallel turn only and refuses
a later call sent back without one ("Function call is missing a thought_signature"). The
canonical conversation therefore has to keep the turn's calls together, as one assistant
message carrying all of them, followed by their results.
"""

import base64

import pytest

from jarviscore.execution import native_tools
from jarviscore.kernel.subagent import BaseSubAgent, _thread_history

SIGNATURE = base64.b64encode(b"opaque-thought").decode("ascii")


def parallel_reply():
    return {"content": "Reading both.", "tool_calls": [
        {"id": "c1", "name": "read_a", "arguments": "{}", "signature": SIGNATURE},
        {"id": "c2", "name": "read_b", "arguments": "{}"},
    ]}


def test_calls_from_one_reply_share_their_turn():
    parsed = BaseSubAgent._parse_native_turn(parallel_reply(), {"read_a": "read_a", "read_b": "read_b"})
    second = parsed["more_calls"][0]
    assert parsed["native_turn"] and parsed["native_turn"] == second["native_turn"]
    other = BaseSubAgent._parse_native_turn(parallel_reply(), {"read_a": "read_a", "read_b": "read_b"})
    assert other["native_turn"] != parsed["native_turn"]


def history(turn_a="t1", turn_b="t1"):
    return [
        {"assistant": "Reading both.", "observation": "A result", "native_turn": turn_a,
         "tool_call": {"id": "c1", "name": "read_a", "arguments": "{}", "signature": SIGNATURE}},
        {"assistant": "", "observation": "B result", "native_turn": turn_b,
         "tool_call": {"id": "c2", "name": "read_b", "arguments": "{}"}},
    ]


def test_a_parallel_turn_is_replayed_as_one_assistant_message():
    messages = []
    _thread_history(messages, history())
    assert [message["role"] for message in messages] == ["assistant", "tool", "tool"]
    calls = messages[0]["tool_calls"]
    assert [call["id"] for call in calls] == ["c1", "c2"]
    assert calls[0]["signature"] == SIGNATURE and "signature" not in calls[1]
    assert messages[0]["content"] == "Reading both."
    assert [(m["tool_call_id"], m["content"]) for m in messages[1:]] == [
        ("c1", "A result"), ("c2", "B result")]


def test_separate_turns_and_older_histories_stay_separate():
    for entries in (history("t1", "t2"), [{k: v for k, v in e.items() if k != "native_turn"}
                                          for e in history()]):
        messages = []
        _thread_history(messages, entries)
        assert [message["role"] for message in messages] == ["assistant", "tool", "assistant", "tool"]


def test_gemini_receives_the_turn_with_its_signature_on_the_first_call():
    types = pytest.importorskip("google.genai.types")
    messages = [{"role": "user", "content": "Read both."}]
    _thread_history(messages, history())
    _, contents = native_tools.genai_contents(messages, types)
    assert [content.role for content in contents] == ["user", "model", "user"]
    calls = [part for part in contents[1].parts if part.function_call]
    assert [part.function_call.name for part in calls] == ["read_a", "read_b"]
    assert calls[0].thought_signature == b"opaque-thought" and not calls[1].thought_signature
    assert [part.function_response.name for part in contents[2].parts] == ["read_a", "read_b"]


def test_text_after_tool_results_goes_before_them_in_the_gemini_turn():
    # Vertex refuses a user turn whose text follows its function responses ("Requests ending
    # with a model turn are not supported"); with the text first it is accepted.
    types = pytest.importorskip("google.genai.types")
    messages = [{"role": "user", "content": "Read both."}]
    _thread_history(messages, history())
    messages.append({"role": "user", "content": "## INTERNAL STATE\n- read: True"})
    _, contents = native_tools.genai_contents(messages, types)
    assert [content.role for content in contents] == ["user", "model", "user"]
    last = contents[-1].parts
    assert last[0].text == "## INTERNAL STATE\n- read: True"
    assert [part.function_response.name for part in last[1:]] == ["read_a", "read_b"]


def test_the_history_window_never_starts_part_way_through_a_turn():
    from jarviscore.kernel.subagent import _CONVERSATION_WINDOW, _in_view

    def entry(index, turn):
        call = {"id": f"c{index}", "name": "read", "arguments": "{}"}
        if index == 0 or turn != f"t{index - 1}":
            call["signature"] = SIGNATURE
        return {"assistant": "", "observation": str(index), "native_turn": turn, "tool_call": call}

    # A long run whose window cut would fall inside a three-call parallel turn.
    entries = [entry(i, f"t{i}") for i in range(20)]
    cut = len(entries) - len(_in_view(entries))
    for i in (cut - 1, cut, cut + 1):
        entries[i]["native_turn"] = "parallel"
        entries[i]["tool_call"].pop("signature", None)
    entries[cut - 1]["tool_call"]["signature"] = SIGNATURE
    visible = _in_view(entries)
    assert visible[0] is entries[cut - 1]  # The whole turn is in view, from its first call.
    assert len(visible) <= len(entries) - cut + 1 + _CONVERSATION_WINDOW
    messages = []
    _thread_history(messages, entries)
    first = next(m for m in messages if m.get("tool_calls"))
    assert first["tool_calls"][0].get("signature") == SIGNATURE


def test_a_checkpoint_keeps_a_parallel_turn_whole():
    import json as _json

    from jarviscore.kernel.state import KernelState
    from jarviscore.kernel.subagent import _CONVERSATION_WINDOW, _checkpoint

    entries = [{"assistant": "", "observation": str(i), "native_turn": f"t{i}",
                "tool_call": {"id": f"c{i}", "name": "read", "arguments": "{}",
                              "signature": SIGNATURE}} for i in range(14)]
    cut = len(entries) - _CONVERSATION_WINDOW
    for i in (cut - 2, cut - 1, cut):          # a three-call turn across the cut
        entries[i]["native_turn"] = "parallel"
        if i != cut - 2:
            entries[i]["tool_call"].pop("signature")
    state = KernelState(task="t")
    kept = _json.loads(_checkpoint(state, entries))["conversation"]
    assert kept[0]["observation"] == str(cut - 2)  # From the turn's first, signed call.
    assert kept[0]["tool_call"]["signature"] == SIGNATURE


def test_the_same_call_repeated_in_one_reply_runs_once():
    """A reply that asks for the same thing many times asked for it once.

    Live, one reply carried 1,396 identical calls and every one was executed.
    """
    reply = {"content": "Reading.", "tool_calls": [
        {"id": "c1", "name": "read_a", "arguments": '{"path": "a.md", "limit": 5}',
         "signature": SIGNATURE},
        {"id": "c2", "name": "read_a", "arguments": '{"limit": 5, "path": "a.md"}'},
        {"id": "c3", "name": "read_b", "arguments": "{}"},
        {"id": "c4", "name": "read_a", "arguments": '{"path": "a.md", "limit": 5}'},
        {"id": "c5", "name": "read_a", "arguments": '{"path": "b.md", "limit": 5}'},
    ]}
    parsed = BaseSubAgent._parse_native_turn(reply, {"read_a": "read_a", "read_b": "read_b"})
    kept = [parsed, *parsed["more_calls"]]
    assert [action["native_call"]["id"] for action in kept] == ["c1", "c3", "c5"]
    # The turn keeps the first call, which is the one Gemini signed.
    assert kept[0]["native_call"]["signature"] == SIGNATURE
