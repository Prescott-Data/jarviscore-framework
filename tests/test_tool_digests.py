"""Working state an agent can keep: what each successful tool call established.

Live, an evidence agent's prompts reached 150-235k tokens: every old tool result was
re-sent whole (in view, in RECENT ACTIONS and as receipts) while nothing compact recorded
what it established, so after each epoch restart the agent re-read the same pages and
lost exact ids. A tool may now declare a digest; the runtime keeps it, keyed by receipt,
in the belief state the agent sees every turn and that every checkpoint carries."""

from jarviscore.context.context_manager import ContextManager
from jarviscore.kernel.state import KernelState
from jarviscore.kernel.subagent import BaseSubAgent


class Agent(BaseSubAgent):
    def __init__(self):
        super().__init__(agent_id="digest", role="tester", llm_client=object())

    def get_system_prompt(self, *args, **kwargs) -> str:
        return "system"

    def setup_tools(self) -> None:
        self.register_tool(
            "read_passage", lambda **kw: {}, "Read a passage.",
            digest=lambda result: f"{result['document_id']}/{result['segment_id']} "
                                  f"({result['filename']}): {result['text'][:40]}",
        )
        self.register_tool("plain", lambda **kw: {}, "No digest.")


PASSAGE = {"document_id": "accounts-v1", "segment_id": "s1", "filename": "Accounts.pdf",
           "text": "Revenue for FY26 was GBP 412.6 million. " + "detail " * 4000}


def state():
    return KernelState(workflow_id="wf", step_id="s", agent_id="digest", task="t")


def test_a_successful_call_keeps_its_digest_as_an_established_fact_across_restarts():
    agent, current = Agent(), state()
    receipt = current.add_tool_result("read_passage", {}, PASSAGE)
    agent._keep_digest(current, receipt)
    fact = current.belief_state[receipt.receipt_id]
    assert fact.startswith("accounts-v1/s1 (Accounts.pdf): Revenue for FY26")
    assert len(fact) < 400
    restored = KernelState.model_validate_json(current.model_dump_json())
    assert restored.belief_state[receipt.receipt_id] == fact
    failed = current.add_tool_result("read_passage", {}, {"status": "error", "error": "no"})
    agent._keep_digest(current, failed)
    plain = current.add_tool_result("plain", {}, {"x": 1})
    agent._keep_digest(current, plain)
    assert failed.receipt_id not in current.belief_state
    assert plain.receipt_id not in current.belief_state


def test_an_old_result_with_a_digest_is_not_re_sent_whole():
    agent, current = Agent(), state()
    receipt = current.add_tool_result("read_passage", {}, PASSAGE)
    agent._keep_digest(current, receipt)
    context = ContextManager().build_context(current)
    assert "detail detail detail" not in context
    assert "accounts-v1/s1 (Accounts.pdf)" in context


def test_working_memory_thoughts_are_bounded():
    current = state()
    current.add_thought("[DONE_GATE] " + "rejected payload " * 5000)
    context = ContextManager().build_context(current)
    assert len(context) < 6000


def test_a_digest_is_kept_as_the_tool_wrote_it_for_every_call():
    """No fixed length and no fixed count: the line is the tool's, and each call keeps its own."""
    agent, current = Agent(), state()
    agent._tools["read_passage"].digest = lambda result: "ref " + "finding; " * 100
    receipts = [current.add_tool_result("read_passage", {}, PASSAGE) for _ in range(200)]
    for receipt in receipts:
        agent._keep_digest(current, receipt)
    assert len(current.belief_state) == 200
    assert current.belief_state[receipts[0].receipt_id] == "ref " + "finding; " * 100


def test_a_digest_is_shown_once_its_result_has_left_view_not_beside_it():
    agent, current = Agent(), state()
    receipt = current.add_tool_result("read_passage", {}, PASSAGE)
    agent._keep_digest(current, receipt)
    manager = ContextManager()
    in_view = manager.build_context(current, in_conversation=frozenset({receipt.receipt_id}))
    assert "accounts-v1/s1 (Accounts.pdf)" not in in_view
    out_of_view = manager.build_context(current)
    assert "accounts-v1/s1 (Accounts.pdf)" in out_of_view
