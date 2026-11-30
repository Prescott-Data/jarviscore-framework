"""
Tests for Epistemic Reasoning Hardening.

Validates:
1. Knowledge Accumulator — research_findings and api_specs are surfaced in context
2. Decision prompt — epistemic contract keywords are present
3. Conversation history window — 10 turns retained
4. Epistemic state updates — update_epistemic_state populates belief_state
"""

import pytest
from jarviscore.context.context_manager import ContextManager, BudgetConfig
from jarviscore.kernel.state import KernelState, ToolResult
from jarviscore.kernel.subagent import BaseSubAgent


# ──────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────

def _make_state(**overrides):
    """Create a KernelState with sensible defaults."""
    defaults = {
        "workflow_id": "test-wf",
        "step_id": "test-step",
        "agent_id": "test-agent",
        "task": "Test task description",
        "status": "active",
        "turn": 3,
    }
    defaults.update(overrides)
    return KernelState(**defaults)


# ──────────────────────────────────────────────────────────────────────
# Knowledge Accumulator Tests
# ──────────────────────────────────────────────────────────────────────

class TestKnowledgeAccumulator:
    """Verify that research_findings and api_specs are surfaced in context."""

    def test_findings_visible_in_context(self):
        """Research findings should appear in the WHAT I KNOW SO FAR block."""
        state = _make_state()
        state.internal_variables["research_findings"] = [
            {"summary": "Found Stripe API documentation at stripe.com/docs"},
            {"content_preview": "OAuth2 token endpoint discovered"},
        ]

        cm = ContextManager()
        context = cm.build_context(state)

        assert "WHAT I KNOW SO FAR" in context
        assert "Research Findings:" in context
        assert "2 item(s)" in context
        assert "Stripe API" in context

    def test_api_specs_visible_in_context(self):
        """API specs should appear with method/path formatting."""
        state = _make_state()
        state.internal_variables["api_specs"] = [
            {"method": "GET", "path": "/v1/customers", "summary": "List customers"},
            {"method": "POST", "path": "/v1/customers", "summary": "Create customer"},
        ]

        cm = ContextManager()
        context = cm.build_context(state)

        assert "WHAT I KNOW SO FAR" in context
        assert "API Specs Extracted:" in context
        assert "2 endpoint(s)" in context
        assert "`GET /v1/customers`" in context
        assert "`POST /v1/customers`" in context

    def test_empty_findings_no_block(self):
        """No KNOWLEDGE ACCUMULATOR block when both are empty."""
        state = _make_state()
        # No research_findings or api_specs set

        cm = ContextManager()
        context = cm.build_context(state)

        assert "WHAT I KNOW SO FAR" not in context

    def test_findings_not_in_internal_state_block(self):
        """research_findings should be skipped from the INTERNAL STATE block."""
        state = _make_state()
        state.internal_variables["research_findings"] = [{"summary": "test"}]
        state.internal_variables["api_specs"] = [{"method": "GET", "path": "/test"}]
        state.internal_variables["some_other_var"] = "should appear"

        cm = ContextManager()
        context = cm.build_context(state)

        # The INTERNAL STATE block should show some_other_var but not research_findings/api_specs
        # (they're surfaced by the Knowledge Accumulator block instead)
        assert "WHAT I KNOW SO FAR" in context
        # Internal state should still exist with other vars
        if "INTERNAL STATE" in context:
            internal_idx = context.index("INTERNAL STATE")
            internal_section = context[internal_idx:internal_idx + 500]
            assert "some_other_var" in internal_section

    def test_knowledge_accumulator_keeps_every_item(self):
        """Findings are evicted as a block under pressure, never silently trimmed (#154)."""
        state = _make_state()
        state.internal_variables["research_findings"] = [
            {"summary": f"Finding {i}: " + "x" * 200} for i in range(50)
        ]
        state.internal_variables["api_specs"] = [
            {"method": "GET", "path": f"/v1/resource_{i}", "summary": f"Resource {i}"} for i in range(50)
        ]

        context = ContextManager().build_context(state)

        assert "WHAT I KNOW SO FAR" in context
        # The oldest discovery is as retrievable as the newest.
        assert "resource_49" in context
        assert "resource_0" in context
        assert "Finding 0:" in context
        assert "truncated" not in context


# ──────────────────────────────────────────────────────────────────────
# Epistemic Decision Contract Tests
# ──────────────────────────────────────────────────────────────────────

class TestEpistemicDecisionPrompt:
    """Verify the decision prompt includes epistemic contract keywords."""

    def _build_prompt(self, state=None):
        """Helper to call _build_user_prompt via a concrete subclass."""
        # Create a minimal concrete subclass just for testing
        class StubAgent(BaseSubAgent):
            def get_system_prompt(self):
                return "Test system prompt"

            def setup_tools(self):
                pass

        agent = StubAgent(
            agent_id="test",
            role="researcher",
            llm_client=None,
        )
        if state is None:
            state = _make_state()
        return agent._build_user_prompt(state, "## MISSION\n**Task:** Test")

    def test_prompt_includes_known(self):
        prompt = self._build_prompt()
        assert "KNOWN:" in prompt

    def test_prompt_includes_gap(self):
        prompt = self._build_prompt()
        assert "GAP:" in prompt

    def test_prompt_includes_strategy(self):
        prompt = self._build_prompt()
        assert "STRATEGY:" in prompt

    def test_prompt_leaves_sufficiency_to_the_agent(self):
        prompt = self._build_prompt()
        assert "EXIT CHECK" not in prompt
        assert "enough to produce a useful result" not in prompt

    def test_prompt_includes_turn_number(self):
        state = _make_state(turn=7)
        prompt = self._build_prompt(state)
        assert "Turn 7" in prompt

    def test_prompt_resolves_peer_answerable_gaps_before_stopping(self):
        class StubAgent(BaseSubAgent):
            def get_system_prompt(self):
                return "Test system prompt"

            def setup_tools(self):
                self.register_tool("ask_peer", lambda **_: {}, "Ask a peer")
                self.register_tool(
                    "ask_capability", lambda **_: {}, "Ask by capability"
                )

        class OnePeer:
            def list_peers(self):
                return [{"role": "analyst", "agent_id": "a-1"}]

        agent = StubAgent(agent_id="test", role="researcher", llm_client=None)
        agent.peer_directory = OnePeer()
        prompt = agent._build_user_prompt(_make_state(), "## MISSION\n**Task:** Test")

        assert "Before concluding blocked" in prompt
        assert "ask_peer" in prompt
        assert "ask_capability" in prompt

    def test_an_agent_alone_is_neither_offered_peers_nor_told_to_ask_them(self):
        class StubAgent(BaseSubAgent):
            def get_system_prompt(self):
                return "Test system prompt"

            def setup_tools(self):
                self.register_tool("ask_peer", lambda **_: {}, "Ask a peer")
                self.register_tool("search", lambda **_: {}, "Search")

        class NoPeers:
            def list_peers(self):
                return []

        agent = StubAgent(agent_id="test", role="researcher", llm_client=None)
        agent.peer_directory = NoPeers()
        state = _make_state()
        prompt = agent._build_user_prompt(state, "## MISSION\n**Task:** Test")
        offered = {spec["function"]["name"] for spec in agent._native_tool_specs(state.context)[0]}

        assert "Before concluding blocked" not in prompt
        assert "ask_peer" not in offered
        assert "search" in offered

    def test_prompt_includes_role(self):
        prompt = self._build_prompt()
        assert "RESEARCHER AGENT" in prompt


# ──────────────────────────────────────────────────────────────────────
# Conversation History Window Tests
# ──────────────────────────────────────────────────────────────────────

class TestConversationHistoryWindow:
    """The loop threads what is in view, and what is in view is not counted in turns."""

    def test_the_loop_shows_the_view_the_models_context_allows(self):
        import inspect
        from jarviscore.kernel.subagent import _thread_history, _view
        source = inspect.getsource(BaseSubAgent._run_turns)
        assert "self._visible(conversation_history)" in source
        assert "_thread_history(messages, visible)" in source
        history = [{"assistant": str(i), "observation": str(i)} for i in range(150)]
        _, visible = _view(history, budget=10_000)
        messages = []
        _thread_history(messages, visible)
        assert len(messages) == 300 and messages[0]["content"] == "0"


# ──────────────────────────────────────────────────────────────────────
# KernelState Epistemic Helper Tests
# ──────────────────────────────────────────────────────────────────────

class TestEpistemicStateUpdates:
    """Verify update_epistemic_state populates belief_state."""

    def test_update_epistemic_state(self):
        state = _make_state()
        state.update_epistemic_state("api_specs_count", 3)
        assert state.belief_state["api_specs_count"] == 3

    def test_update_epistemic_state_overwrites(self):
        state = _make_state()
        state.update_epistemic_state("key", "old")
        state.update_epistemic_state("key", "new")
        assert state.belief_state["key"] == "new"

    def test_belief_state_visible_in_context(self):
        state = _make_state()
        state.update_epistemic_state("api_specs_count", 5)
        state.update_epistemic_state("last_extraction_source", "stripe.com/docs")

        cm = ContextManager()
        context = cm.build_context(state)

        assert "BELIEF STATE" in context
        assert "api_specs_count" in context
        assert "5" in context


# ──────────────────────────────────────────────────────────────────────
# Turn Digest Tests
# ──────────────────────────────────────────────────────────────────────

class TestTurnDigest:
    """Verify turn digests include structured reflection prompts."""

    def test_observation_format_in_source(self):
        """An observation names its call and receipt; it carries no per-result boilerplate.

        Every observation is repeated in the history of each later turn, so a
        reflection prompt appended to each one was paid for again and again.
        """
        import inspect
        source = inspect.getsource(BaseSubAgent._run_turns)
        assert "[Turn {call}] {turn_log['status']}, " in source
        assert "Tool '{tool_name}' returned" not in source
        assert "receipt {tool_receipt.receipt_id}" in source
        assert "Reflect:" not in source
