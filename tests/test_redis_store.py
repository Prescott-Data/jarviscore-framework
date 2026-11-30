"""
Tests for Phase 1: RedisContextStore (via fakeredis)

What these tests prove:
- Step outputs survive save/read roundtrip with proper JSON serialization
- Shared context merging accumulates facts from multiple agents
- Shared facts (TruthContext data) store typed values with metadata
- get_shared_facts_flat() strips metadata and returns just values
- Mailbox is durable and ordered: FIFO, destructive read, non-destructive peek
- Workflow DAG tracks step status and dependency satisfaction correctly
- Atomic step claiming prevents double-execution (two agents can't claim same step)
- Checkpoints enable crash recovery (save state → crash → load state → resume)
- Episodic ledger preserves chronological order (Redis Streams)
- Trace events publish to PubSub AND persist to List (dual-channel)
- HITL lifecycle: create → pending → resolve → human decision recorded
- Workflow flush cleans up all keys (prevents Redis bloat)

WHY THIS MATTERS FOR THE FRAMEWORK:
RedisContextStore is the backbone of v1.0.0. Without it:
- Agents can't share discoveries (no TruthContext distillation)
- Agents can't message each other (no mailbox)
- Workflows can't run parallel steps safely (no atomic claiming)
- Kernels can't resume after crash (no checkpoints)
- No audit trail of agent reasoning (no ledger/traces)
- No human oversight of risky actions (no HITL)

Every subsequent phase depends on this store working correctly.
"""

import json
import os
import time

import pytest

from jarviscore.testing import MockRedisContextStore


@pytest.fixture
def store():
    """Fresh Redis store (fakeredis) for each test."""
    return MockRedisContextStore()


# ======================================================================
# Step Outputs
# ======================================================================

class TestStepOutputs:
    """
    Step outputs are how agents pass results to downstream steps.
    In v0.3.2 this was in-memory dicts — lost on crash.
    Now it's in Redis — durable, shared, queryable.
    """

    def test_save_and_read(self, store):
        """Basic roundtrip: save output, read it back."""
        store.save_step_output("wf-1", "step-1",
                               output={"result": 42, "data": [1, 2, 3]},
                               summary="Computed result")
        result = store.get_step_output("wf-1", "step-1")

        assert result["output"] == {"result": 42, "data": [1, 2, 3]}
        assert result["summary"] == "Computed result"

    def test_read_nonexistent_returns_none(self, store):
        """Reading a step that hasn't run returns None."""
        assert store.get_step_output("wf-1", "nonexistent") is None

    def test_listing_a_workflows_outputs_never_scans_the_keyspace(self, store, monkeypatch):
        store.save_step_output("wf-1", "step-1", output="a")
        store.save_step_output("wf-1", "step-2", output="b")
        store.save_step_output("wf-2", "step-1", output="c")
        store._redis.hset("workflow_graph:wf-1", "step-3", "{}")
        store._redis.hset("step_output:wf-1:step-3", "output", "\"before the index\"")

        def scan_forbidden(*args, **kwargs):
            raise AssertionError("SCAN walks every key in the database")

        monkeypatch.setattr(store._redis, "scan_iter", scan_forbidden)

        assert store.list_step_output_ids("wf-1") == ["step-1", "step-2", "step-3"]

    def test_overwrite(self, store):
        """Saving the same step again overwrites (retry/repair scenario)."""
        store.save_step_output("wf-1", "step-1", output="first")
        store.save_step_output("wf-1", "step-1", output="second")
        result = store.get_step_output("wf-1", "step-1")
        assert result["output"] == "second"

    def test_large_step_output_is_replaced_by_bounded_failure(self, store):
        store._store._max_step_output_bytes = 100

        store.save_step_output(
            "wf-large-output",
            "step-1",
            output={"content": "x" * 10_000},
        )

        saved = store.get_step_output("wf-large-output", "step-1")["output"]
        assert saved["status"] == "failure"
        assert saved["typed_outcome"] == "STEP_OUTPUT_TOO_LARGE"
        assert len(json.dumps(saved).encode("utf-8")) < 1_000

    def test_oversized_claimed_step_fails_atomically(self, store):
        store._store._max_step_output_bytes = 100
        store.init_workflow_graph(
            "wf-large-claim",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        claim_id = "agent-a:claim-a"
        assert store.claim_step("wf-large-claim", "step-1", claim_id, lease_seconds=30)

        assert store.finish_claimed_step(
            "wf-large-claim",
            "step-1",
            claim_id,
            {"status": "success", "output": "x" * 10_000},
        )

        assert store.get_step_status("wf-large-claim", "step-1") == "failed"
        saved = store.get_step_output("wf-large-claim", "step-1")["output"]
        assert saved["typed_outcome"] == "STEP_OUTPUT_TOO_LARGE"

    def test_one_consequential_writer_per_system_at_a_time(self, store):
        def step(step_id, effect, systems):
            return {"id": step_id, "capability": "shop", "task": step_id,
                    "effect": effect, "systems": systems, "depends_on": []}

        store.init_workflow_graph("wf-shop", [
            step("order", "write", ["browser"]),
            step("interim", "write", ["browser"]),
            step("track", "read", ["browser"]),
            step("email", "notify", ["gmail"]),
        ])

        assert store.claim_step("wf-shop", "order", "agent-a:1", lease_seconds=30)
        assert not store.claim_step("wf-shop", "interim", "agent-b:1", lease_seconds=30)
        assert store.claim_step("wf-shop", "track", "agent-c:1", lease_seconds=30)
        assert store.claim_step("wf-shop", "email", "agent-d:1", lease_seconds=30)

        assert store.finish_claimed_step(
            "wf-shop", "order", "agent-a:1", {"status": "success", "output": "placed"},
        )
        assert store.claim_step("wf-shop", "interim", "agent-b:2", lease_seconds=30)

    def test_circular_step_output_is_replaced_by_bounded_failure(self, store):
        circular = []
        circular.append(circular)

        store.save_step_output("wf-circular", "step-1", output=circular)

        saved = store.get_step_output("wf-circular", "step-1")["output"]
        assert saved["status"] == "failure"
        assert saved["typed_outcome"] == "STEP_OUTPUT_SERIALIZATION_FAILED"

    def test_circular_claimed_step_fails_and_releases_claim(self, store):
        store.init_workflow_graph(
            "wf-circular-claim",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        claim_id = "agent-a:claim-a"
        assert store.claim_step(
            "wf-circular-claim", "step-1", claim_id, lease_seconds=30
        )
        circular = []
        circular.append(circular)

        assert store.finish_claimed_step(
            "wf-circular-claim", "step-1", claim_id, circular
        )

        assert store.get_step_status("wf-circular-claim", "step-1") == "failed"
        saved = store.get_step_output("wf-circular-claim", "step-1")["output"]
        assert saved["typed_outcome"] == "STEP_OUTPUT_SERIALIZATION_FAILED"
        assert not store._store._redis.exists(
            "step_lock:wf-circular-claim:step-1"
        )

    def test_context_vars(self, store):
        """Context variables are stored alongside output."""
        store.save_step_output("wf-1", "step-1",
                               output="done",
                               context_vars={"api_key": "redacted", "endpoint": "https://api.example.com"})
        result = store.get_step_output("wf-1", "step-1")
        assert result["context_vars"]["endpoint"] == "https://api.example.com"


class TestWorkflowTokenBudget:

    def test_reservations_are_atomic_and_settle_exact_usage(self, store):
        store.register_workflow_goal(
            "wf-budget",
            "Do bounded work",
            budget={"max_tokens": 100},
        )

        assert store.reserve_workflow_tokens("wf-budget", "epoch-1", "call-1", 60)
        assert not store.reserve_workflow_tokens("wf-budget", "epoch-1", "call-2", 50)
        assert store.settle_workflow_tokens("wf-budget", "epoch-1", "call-1", 40, 0.25)
        assert store.reserve_workflow_tokens("wf-budget", "epoch-1", "call-2", 50)

        usage = store.get_workflow_budget_usage("wf-budget", "epoch-1")
        assert usage == {
            "max_tokens_per_epoch": 100,
            "used_tokens": 40,
            "cost_usd": 0.25,
            "call_count": 1,
            "epoch_count": 1,
            "epoch_id": "epoch-1",
            "epoch_used_tokens": 40,
            "epoch_reserved_tokens": 50,
        }

    def test_failed_dispatch_releases_its_reservation(self, store):
        store.register_workflow_goal(
            "wf-release",
            "Do bounded work",
            budget={"max_tokens": 100},
        )
        assert store.reserve_workflow_tokens("wf-release", "epoch-1", "call-1", 80)
        assert store.release_workflow_token_reservation("wf-release", "epoch-1", "call-1")
        assert store.reserve_workflow_tokens("wf-release", "epoch-1", "call-2", 100)

    def test_new_execution_epoch_renews_capacity_without_resetting_totals(self, store):
        store.register_workflow_goal(
            "wf-long",
            "Continue across durable progress",
            budget={"max_tokens": 100},
        )
        assert store.reserve_workflow_tokens("wf-long", "step:a", "call-1", 100)
        assert store.settle_workflow_tokens("wf-long", "step:a", "call-1", 90, 0.2)
        assert not store.reserve_workflow_tokens("wf-long", "step:a", "call-2", 20)
        assert store.reserve_workflow_tokens("wf-long", "step:b", "call-3", 100)
        assert store.settle_workflow_tokens("wf-long", "step:b", "call-3", 80, 0.3)

        usage = store.get_workflow_budget_usage("wf-long")
        assert usage["used_tokens"] == 170
        assert usage["cost_usd"] == 0.5
        assert usage["epoch_count"] == 2

    def test_pre_upgrade_workflow_lazily_gets_a_budget_account(self, store):
        store.register_workflow_goal(
            "wf-upgrade",
            "Resume old work",
            budget={"max_tokens": 75},
        )
        store._redis.delete("workflow_budget:wf-upgrade")

        assert store.reserve_workflow_tokens(
            "wf-upgrade", "resume:1", "resume-call", 50
        )
        usage = store.get_workflow_budget_usage("wf-upgrade", "resume:1")
        assert usage["max_tokens_per_epoch"] == 75
        assert usage["epoch_reserved_tokens"] == 50

    def test_legacy_lifetime_hash_migrates_to_epoch_limit(self, store):
        store.register_workflow_goal(
            "wf-legacy-hash",
            "Resume legacy accounting",
            budget={"max_tokens": 75},
        )
        key = "workflow_budget:wf-legacy-hash"
        store._redis.hset(key, "max_tokens", 75)
        store._redis.hdel(key, "max_tokens_per_epoch")

        assert store.reserve_workflow_tokens(
            "wf-legacy-hash", "resume:2", "call-1", 50
        )
        assert store._redis.hget(key, "max_tokens_per_epoch") == "75"

    def test_isolation_between_workflows(self, store):
        """Different workflows don't see each other's outputs."""
        store.save_step_output("wf-1", "step-1", output="workflow 1")
        store.save_step_output("wf-2", "step-1", output="workflow 2")

        assert store.get_step_output("wf-1", "step-1")["output"] == "workflow 1"
        assert store.get_step_output("wf-2", "step-1")["output"] == "workflow 2"


# ======================================================================
# Shared Context / Truth Distillation
# ======================================================================

class TestSharedContext:
    """
    Shared context is how agents share discoveries.
    In v0.3.2: in-memory dict passed through workflow engine.
    Now: Redis hash, merged by multiple agents, queryable by any agent.

    This is the foundation for TruthContext (Phase 2).
    """

    def test_merge_and_read(self, store):
        """Agent merges context, another agent reads it."""
        store.merge_shared_context("wf-1",
                                   {"db_host": "prod-db-3.internal", "api_version": "v2"},
                                   source="researcher-agent")
        ctx = store.get_shared_context("wf-1")
        assert ctx["db_host"] == "prod-db-3.internal"
        assert ctx["api_version"] == "v2"

    def test_multiple_agents_merge(self, store):
        """Multiple agents contribute to the same shared context."""
        store.merge_shared_context("wf-1", {"host": "db-1"}, source="agent-a")
        store.merge_shared_context("wf-1", {"port": 5432}, source="agent-b")
        store.merge_shared_context("wf-1", {"schema": "public"}, source="agent-c")

        ctx = store.get_shared_context("wf-1")
        assert ctx["host"] == "db-1"
        assert ctx["port"] == 5432
        assert ctx["schema"] == "public"

    def test_later_merge_overwrites(self, store):
        """If two agents write the same key, last write wins."""
        store.merge_shared_context("wf-1", {"version": "v1"}, source="agent-a")
        store.merge_shared_context("wf-1", {"version": "v2"}, source="agent-b")

        ctx = store.get_shared_context("wf-1")
        assert ctx["version"] == "v2"

    def test_empty_workflow(self, store):
        """Reading context for a workflow with no data returns empty dict."""
        assert store.get_shared_context("wf-empty") == {}


class TestSharedFacts:
    """
    Shared facts store typed TruthFacts with metadata (value + confidence + evidence).
    get_shared_facts_flat() strips the metadata for simple access.

    This proves the Redis layer can handle the TruthContext pattern
    that Phase 2 will build on top of.
    """

    def test_merge_typed_facts(self, store):
        """Store facts with metadata (value, confidence, evidence)."""
        store.merge_shared_facts("wf-1", {
            "database_host": {
                "value": "prod-db-3.internal",
                "confidence": 0.95,
                "evidence": "runtime_observation",
            },
            "api_version": {
                "value": "v2",
                "confidence": 1.0,
                "evidence": "doc_url",
            },
        }, source="researcher")

        facts = store.get_shared_facts("wf-1")
        assert facts["database_host"]["value"] == "prod-db-3.internal"
        assert facts["database_host"]["confidence"] == 0.95

    def test_flat_view_strips_metadata(self, store):
        """get_shared_facts_flat returns key→value without metadata."""
        store.merge_shared_facts("wf-1", {
            "host": {"value": "db-1", "confidence": 0.9},
            "port": {"value": 5432, "confidence": 1.0},
        })

        flat = store.get_shared_facts_flat("wf-1")
        assert flat["host"] == "db-1"
        assert flat["port"] == 5432

    def test_raw_values_pass_through_flat(self, store):
        """If a fact is a plain value (no metadata dict), flat returns it as-is."""
        store.merge_shared_facts("wf-1", {"simple_key": "simple_value"})
        flat = store.get_shared_facts_flat("wf-1")
        assert flat["simple_key"] == "simple_value"


# ======================================================================
# Mailbox (Durable Agent-to-Agent Messaging)
# ======================================================================

class TestMailbox:
    """
    In v0.3.2: agents communicate via ZMQ (fire-and-forget, in-memory).
    Now: Redis-backed durable mailbox. Messages survive crashes,
    can be peeked without consuming, and are ordered FIFO.

    This is the transport layer for Phase 4 (MailboxManager).
    """

    def test_send_and_read(self, store):
        """Send a message envelope, read it back."""
        store.send_mailbox_message("agent-2", {"sender": "agent-1", "message": {"text": "Hello!"}})
        msgs = store.read_mailbox("agent-2")

        assert len(msgs) == 1
        assert msgs[0]["message"]["text"] == "Hello!"

    def test_fifo_ordering(self, store):
        """Messages are read in the order they were sent."""
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"seq": 1}})
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"seq": 2}})
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"seq": 3}})

        msgs = store.read_mailbox("agent-2", max_messages=10)
        assert [m["message"]["seq"] for m in msgs] == [1, 2, 3]

    def test_read_is_destructive(self, store):
        """read_mailbox removes messages (like popping from a queue)."""
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"text": "one"}})
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"text": "two"}})

        # Read first message only
        msgs = store.read_mailbox("agent-2", max_messages=1)
        assert len(msgs) == 1
        assert msgs[0]["message"]["text"] == "one"

        # Second read gets the remaining message
        msgs = store.read_mailbox("agent-2", max_messages=10)
        assert len(msgs) == 1
        assert msgs[0]["message"]["text"] == "two"

        # Third read — empty
        msgs = store.read_mailbox("agent-2")
        assert len(msgs) == 0

    def test_peek_is_non_destructive(self, store):
        """peek_mailbox reads without removing messages."""
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"text": "peek me"}})

        # Peek twice — same message both times
        msgs1 = store.peek_mailbox("agent-2")
        msgs2 = store.peek_mailbox("agent-2")
        assert len(msgs1) == 1
        assert len(msgs2) == 1
        assert msgs1[0]["message"]["text"] == msgs2[0]["message"]["text"]

    def test_empty_mailbox(self, store):
        """Reading/peeking an empty mailbox returns empty list."""
        assert store.read_mailbox("agent-empty") == []
        assert store.peek_mailbox("agent-empty") == []

    def test_per_agent_isolation(self, store):
        """Messages to agent-1 don't appear in agent-2's mailbox."""
        store.send_mailbox_message("agent-1", {"sender": "s", "message": {"for": "agent-1"}})
        store.send_mailbox_message("agent-2", {"sender": "s", "message": {"for": "agent-2"}})

        msgs = store.read_mailbox("agent-1")
        assert len(msgs) == 1
        assert msgs[0]["message"]["for"] == "agent-1"


# ======================================================================
# Workflow DAG
# ======================================================================

class TestWorkflowDAG:

    def test_existing_goal_binding_ignores_mapping_insertion_order(self, store):
        first_context = {"workflow_id": "thread", "run_id": "run-1"}
        reordered_context = {"run_id": "run-1", "workflow_id": "thread"}

        assert store.register_workflow_goal(
            "wf-existing", "Do the work", first_context,
        )
        assert not store.register_workflow_goal(
            "wf-existing", "Do the work", reordered_context,
        )
        assert [
            event["event"] for event in store.get_ledger_full("wf-existing")
        ].count("goal_registered") == 1
    """
    In v0.3.2: workflow engine executes steps sequentially with
    in-memory dependency polling.
    Now: Redis DAG tracks step status, dependencies, and atomic claiming.

    This proves parallel execution (Phase 7) will work correctly.
    """

    @pytest.fixture
    def dag(self, store):
        """Initialize a 3-step DAG: research → code → report (code depends on research)."""
        steps = [
            {"id": "research", "agent": "researcher", "task": "Gather data", "depends_on": []},
            {"id": "code", "agent": "coder", "task": "Write analysis", "depends_on": ["research"]},
            {"id": "report", "agent": "reporter", "task": "Generate report",
             "depends_on": ["research", "code"]},
        ]
        store.init_workflow_graph("wf-dag", steps)
        return store

    def test_initial_status_is_pending(self, dag):
        """All steps start as pending."""
        assert dag.get_step_status("wf-dag", "research") == "pending"
        assert dag.get_step_status("wf-dag", "code") == "pending"
        assert dag.get_step_status("wf-dag", "report") == "pending"

    def test_no_dependencies_met(self, dag):
        """Step with no dependencies can run immediately."""
        assert dag.are_dependencies_met("wf-dag", "research") is True

    def test_unmet_dependencies(self, dag):
        """Step with unmet dependencies cannot run yet."""
        assert dag.are_dependencies_met("wf-dag", "code") is False
        assert dag.are_dependencies_met("wf-dag", "report") is False

    def test_dependencies_met_after_completion(self, dag):
        """Completing a dependency unblocks the next step."""
        dag.update_step_status("wf-dag", "research", "completed")
        assert dag.are_dependencies_met("wf-dag", "code") is True
        # report still blocked (needs code too)
        assert dag.are_dependencies_met("wf-dag", "report") is False

    def test_all_dependencies_met(self, dag):
        """Step with multiple dependencies needs ALL of them completed."""
        dag.update_step_status("wf-dag", "research", "completed")
        dag.update_step_status("wf-dag", "code", "completed")
        assert dag.are_dependencies_met("wf-dag", "report") is True

    def test_nonexistent_step_status(self, dag):
        """Querying status of a non-existent step returns None."""
        assert dag.get_step_status("wf-dag", "ghost") is None

    def test_publish_workflow_preserves_goal_obligations_and_complete_steps(self, store):
        steps = [{
            "id": "research",
            "capability": "account_research",
            "task": "Research Acme",
            "success_criterion": "Evidence is cited",
            "expected_findings": ["account_evidence"],
            "covers": ["obligation-1"],
            "depends_on": [],
        }]
        obligations = [{
            "id": "obligation-1",
            "description": "Research Acme without inventing evidence",
            "source_quote": "Research Acme",
        }]

        store.publish_workflow(
            "wf-lossless",
            goal="Research Acme without inventing evidence",
            obligations=obligations,
            steps=steps,
        )

        workflow = store.get_workflow_definition("wf-lossless")
        assert workflow["goal"] == "Research Acme without inventing evidence"
        assert workflow["obligations"] == obligations
        assert workflow["steps"][0] == {
            **steps[0], "status": "pending", "plan_revision": 1,
        }
        assert "wf-lossless" in store.get_active_workflows()

    def test_register_planned_workflow_is_atomic_idempotent_and_immutable(self, store):
        goal = "Research Acme"
        obligations = [{
            "id": "o1",
            "description": "Research Acme",
            "source_quote": goal,
        }]
        steps = [{
            "id": "research",
            "capability": "research",
            "effect": "read",
            "systems": [],
            "task": "Research Acme",
            "success_criterion": "Evidence is cited",
            "expected_findings": ["evidence"],
            "depends_on": [],
            "covers": ["o1"],
            "dependency_policy": "satisfied",
        }]

        assert store.register_planned_workflow(
            "wf-template",
            goal,
            obligations=obligations,
            steps=steps,
            context={"tenant_id": "tenant-1"},
        )

        assert store.get_pending_workflow_goals() == []
        assert store.get_workflow_definition("wf-template")["steps"][0]["id"] == (
            "research"
        )
        assert store.get_workflow_planning_status("wf-template")["source"] == (
            "template"
        )
        events = store.get_ledger_full("wf-template")
        assert [event["event"] for event in events] == [
            "goal_registered", "dag_published",
        ]
        assert events[-1]["source"] == "template"
        assert not store.register_planned_workflow(
            "wf-template",
            goal,
            obligations=obligations,
            steps=steps,
            context={"tenant_id": "tenant-1"},
        )
        store.amend_workflow(
            "wf-template",
            expected_revision=1,
            obligations=obligations,
            steps=[{
                **steps[0],
                "id": "research_revision",
                "depends_on": ["research"],
            }],
            reason="Correct incomplete evidence",
        )
        assert not store.register_planned_workflow(
            "wf-template",
            goal,
            obligations=obligations,
            steps=steps,
            context={"tenant_id": "tenant-1"},
        )
        store._redis.delete("workflow_initial_plan:wf-template")
        assert not store.register_planned_workflow(
            "wf-template",
            goal,
            obligations=obligations,
            steps=steps,
            context={"tenant_id": "tenant-1"},
        )
        changed = [{**steps[0], "task": "Different work"}]
        with pytest.raises(ValueError, match="another plan"):
            store.register_planned_workflow(
                "wf-template",
                goal,
                obligations=obligations,
                steps=changed,
                context={"tenant_id": "tenant-1"},
            )

    def test_dependency_outputs_are_read_from_the_shared_ledger(self, store):
        store.publish_workflow(
            "wf-context",
            goal="Research then analyse",
            obligations=[],
            steps=[
                {"id": "research", "capability": "research", "task": "Research", "depends_on": []},
                {"id": "analyse", "capability": "analysis", "task": "Analyse", "depends_on": ["research"]},
                {"id": "report", "capability": "reporting", "task": "Report", "depends_on": ["analyse"]},
            ],
        )
        store.save_step_output("wf-context", "research", output={"evidence": ["source-1"]})
        store.update_step_status("wf-context", "research", "completed")
        store.save_step_output("wf-context", "analyse", output={"conclusion": "supported"})
        store.update_step_status("wf-context", "analyse", "completed")

        assert store.get_dependency_outputs("wf-context", "analyse") == {
            "research": {"evidence": ["source-1"]},
        }
        assert store.get_dependency_outputs("wf-context", "report") == {
            "analyse": {"conclusion": "supported"},
        }

    def test_dependency_interpretations_are_preserved_separately_from_artifacts(self, store):
        store.publish_workflow(
            "wf-interpretation",
            goal="Qualify an account",
            obligations=[],
            steps=[
                {"id": "research", "capability": "research", "task": "Research", "depends_on": []},
                {"id": "analyse", "capability": "analysis", "task": "Analyse", "depends_on": ["research"]},
            ],
        )
        assert store.claim_step("wf-interpretation", "research", "peer:claim", 30)
        assert store.finish_claimed_step(
            "wf-interpretation",
            "research",
            "peer:claim",
            {
                "status": "success",
                "output": {"status": "research_incomplete", "account": "Acme"},
                "interpretation": {
                    "verdict": "partial",
                    "meaning": "Fit is plausible but the buyer is unresolved.",
                    "decision": "hold",
                    "unmet_requirements": ["Verified buyer"],
                },
            },
        )

        assert store.get_dependency_outputs("wf-interpretation", "analyse") == {
            "research": {"status": "research_incomplete", "account": "Acme"},
        }
        assert store.get_dependency_interpretations("wf-interpretation", "analyse") == {
            "research": {
                "verdict": "partial",
                "meaning": "Fit is plausible but the buyer is unresolved.",
                "decision": "hold",
                "unmet_requirements": ["Verified buyer"],
            },
        }

    def test_dag_amendment_preserves_completed_steps_and_source_goal(self, store):
        obligations = [
            {"id": "o1", "description": "Research", "source_quote": "Research"},
            {"id": "o2", "description": "Analyse", "source_quote": "analyse"},
        ]
        store.publish_workflow(
            "wf-amend",
            goal="Research and analyse",
            obligations=obligations,
            steps=[
                {"id": "research", "capability": "research", "task": "Research", "depends_on": [], "covers": ["o1"]},
                {"id": "analyse", "capability": "analysis", "task": "Analyse", "depends_on": ["research"], "covers": ["o2"]},
            ],
        )
        assert store.claim_step("wf-amend", "research", "researcher:claim", 30)
        assert store.finish_claimed_step(
            "wf-amend", "research", "researcher:claim",
            {"status": "success", "output": {"evidence": ["source-1"]}},
        )
        completed = store.get_step_definition("wf-amend", "research")
        assert completed["completed_by"] == "researcher"

        store.amend_workflow(
            "wf-amend",
            expected_revision=1,
            obligations=obligations,
            steps=[{
                "id": "analyse_v2", "capability": "analysis",
                "task": "Analyse using another method",
                "depends_on": ["research"], "covers": ["o2"],
            }],
            reason="Original analysis path failed",
        )

        definition = store.get_workflow_definition("wf-amend")
        assert definition["goal"] == "Research and analyse"
        assert definition["revision"] == 2
        assert [step["id"] for step in definition["steps"]] == [
            "research", "analyse", "analyse_v2",
        ]
        assert store.get_step_status("wf-amend", "research") == "completed"
        assert store.get_step_output("wf-amend", "research")["output"]["output"] == {"evidence": ["source-1"]}
        assert store.get_step_status("wf-amend", "analyse") == "superseded"
        assert store.claim_step("wf-amend", "analyse", "stale:claim", 30) is False
        assert store.get_step_status("wf-amend", "analyse_v2") == "pending"
        assert store.get_ledger_tail("wf-amend")[-1]["event"] == "dag_amended"
        store.append_ledger_entry("wf-amend", {
            "event": "semantic_reconciliation_requested",
            "revision": 2,
            "decision": "amend",
            "reason": "More evidence is available",
            "target_obligation_ids": ["o2"],
        })
        history = store.get_workflow_reconciliation_history("wf-amend")
        assert [entry["event"] for entry in history] == [
            "dag_amended",
            "semantic_reconciliation_requested",
        ]
        assert history[-1]["target_obligation_ids"] == ["o2"]

        with pytest.raises(ValueError, match="revision changed"):
            store.amend_workflow(
                "wf-amend",
                expected_revision=1,
                obligations=obligations,
                steps=[{
                    "id": "late", "capability": "analysis", "task": "Late",
                    "depends_on": ["research"], "covers": ["o2"],
                }],
                reason="Stale planner",
            )

        with pytest.raises(ValueError, match="already exists"):
            store.amend_workflow(
                "wf-amend",
                expected_revision=2,
                obligations=obligations,
                steps=[{
                    "id": "research", "capability": "research",
                    "task": "Rewrite completed research", "depends_on": [],
                    "covers": ["o1"],
                }],
                reason="Invalid rewrite",
            )

        assert store.claim_step("wf-amend", "analyse_v2", "analyst:claim", 30)
        assert store.finish_claimed_step(
            "wf-amend", "analyse_v2", "analyst:claim",
            {"status": "success", "output": {"analysis": "complete"}},
        )
        with pytest.raises(ValueError, match="at least one new step"):
            store.amend_workflow(
                "wf-amend",
                expected_revision=2,
                obligations=obligations,
                steps=[],
                reason="No new work",
            )

    def test_reconciliation_lease_and_settlement_are_revision_scoped(self, store):
        assert store.claim_workflow_reconciliation("wf-r", 1, "node-a", 30)
        assert not store.claim_workflow_reconciliation("wf-r", 1, "node-b", 30)
        assert not store.release_workflow_reconciliation("wf-r", 1, "node-b")
        assert store.release_workflow_reconciliation("wf-r", 1, "node-a")
        assert store.claim_workflow_reconciliation("wf-r", 2, "node-b", 30)

        settlement = {
            "event": "semantic_reconciliation_settled",
            "obligation_status": "blocked",
            "reason": "No available capability can obtain the missing fact.",
        }
        assert store.save_workflow_reconciliation_settlement("wf-r", 1, settlement)
        assert not store.save_workflow_reconciliation_settlement("wf-r", 1, settlement)
        assert store.get_workflow_reconciliation_settlement("wf-r", 1) == {
            **settlement, "revision": 1,
        }
        events = [
            event for event in store.get_ledger_full("wf-r")
            if event.get("event") == "semantic_reconciliation_settled"
        ]
        assert len(events) == 1

    def test_obligation_projection_tracks_current_revision_and_supersession(self, store):
        obligations = [{
            "id": "o1", "description": "Verify stage", "source_quote": "Verify stage",
        }]
        first = {
            "id": "verify_first", "capability": "verification", "effect": "read",
            "task": "Verify stage", "depends_on": [], "covers": ["o1"],
        }
        store.publish_workflow(
            "wf-projection", goal="Verify stage", obligations=obligations, steps=[first],
        )
        assert store.get_obligation_projection("wf-projection")["o1"]["state"] == "pending"
        assert store.claim_step("wf-projection", "verify_first", "peer:first", 30)
        assert store.finish_claimed_step(
            "wf-projection", "verify_first", "peer:first", {
                "status": "success", "output": {"stage": None},
                "interpretation": {
                    "verdict": "unsatisfied", "decision": "reject",
                    "satisfied_requirements": [], "unmet_requirements": ["o1"],
                },
            },
        )
        assert store.get_obligation_projection("wf-projection")["o1"]["state"] == "unresolved"

        store.amend_workflow(
            "wf-projection", expected_revision=1, obligations=obligations,
            steps=[{
                "id": "verify_retry", "capability": "verification", "effect": "read",
                "task": "Verify stage from fresh evidence", "depends_on": ["verify_first"],
                "covers": ["o1"], "dependency_policy": "terminal_evidence",
            }],
            reason="Fresh evidence is available",
        )
        pending = store.get_obligation_projection("wf-projection")["o1"]
        assert pending["state"] == "pending"
        assert pending["current_step_ids"] == ["verify_retry"]
        assert pending["superseded_step_ids"] == ["verify_first"]

        assert store.claim_step("wf-projection", "verify_retry", "peer:retry", 30)
        assert store.finish_claimed_step(
            "wf-projection", "verify_retry", "peer:retry", {
                "status": "success", "output": {"stage": "appointmentscheduled"},
                "interpretation": {
                    "verdict": "satisfied", "decision": "proceed",
                    "satisfied_requirements": ["o1"], "unmet_requirements": [],
                },
            },
        )
        current = store.get_obligation_projection("wf-projection")["o1"]
        assert current["state"] == "satisfied"
        assert current["revision"] == 2
        assert current["attempt_states"] == {"verify_retry": "satisfied"}

    def test_a_blanket_verdict_does_not_satisfy_an_unnamed_obligation(self, store):
        obligations = [
            {"id": "o1", "description": "Verify stage", "source_quote": "Verify stage"},
            {"id": "o2", "description": "Verify owner", "source_quote": "Verify owner"},
        ]
        step = {
            "id": "verify", "capability": "verification", "effect": "read",
            "task": "Verify stage", "depends_on": [], "covers": ["o1", "o2"],
        }
        store.publish_workflow(
            "wf-blanket", goal="Verify stage", obligations=obligations, steps=[step],
        )
        assert store.claim_step("wf-blanket", "verify", "peer:verify", 30)
        assert store.finish_claimed_step(
            "wf-blanket", "verify", "peer:verify", {
                "status": "success",
                "output": {"stage": "unknown"},
                "interpretation": {
                    "verdict": "satisfied", "decision": "proceed",
                    "satisfied_requirements": ["o1"],
                    "unmet_requirements": [],
                },
            },
        )
        projection = store.get_obligation_projection("wf-blanket")
        assert projection["o1"]["state"] == "satisfied"
        assert projection["o2"]["state"] == "unresolved"

    def test_a_completed_step_without_interpretation_still_satisfies_its_obligation(self, store):
        obligations = [{
            "id": "o1", "description": "Verify stage", "source_quote": "Verify stage",
        }]
        step = {
            "id": "verify", "capability": "verification", "effect": "read",
            "task": "Verify stage", "depends_on": [], "covers": ["o1"],
        }
        store.publish_workflow(
            "wf-no-interpretation", goal="Verify stage", obligations=obligations, steps=[step],
        )
        assert store.claim_step("wf-no-interpretation", "verify", "peer:verify", 30)
        assert store.finish_claimed_step(
            "wf-no-interpretation", "verify", "peer:verify",
            {"status": "success", "output": {"stage": "done"}},
        )
        assert store.get_obligation_projection("wf-no-interpretation")["o1"]["state"] == "satisfied"

    def test_obligation_projection_resolves_not_applicable_condition(self, store):
        obligations = [{
            "id": "o1",
            "description": "Verify fail-before for any repaired issue",
            "source_quote": "Verify fail-before for any repaired issue",
        }]
        step = {
            "id": "verify", "capability": "verification", "effect": "read",
            "task": "Verify the repair transition when a repair exists",
            "depends_on": [], "covers": ["o1"],
        }
        store.publish_workflow(
            "wf-not-applicable", goal=obligations[0]["source_quote"],
            obligations=obligations, steps=[step],
        )
        assert store.claim_step("wf-not-applicable", "verify", "peer:verify", 30)

        assert store.finish_claimed_step(
            "wf-not-applicable", "verify", "peer:verify", {
                "status": "success",
                "output": {"status": "no_verified_findings"},
                "interpretation": {
                    "verdict": "satisfied", "decision": "proceed",
                    "satisfied_requirements": [],
                    "not_applicable_requirements": ["o1"],
                    "unmet_requirements": [],
                    "evidence_refs": ["reproduction.status:no_candidates"],
                },
            },
        )

        current = store.get_obligation_projection("wf-not-applicable")["o1"]
        assert current["state"] == "satisfied"
        assert current["resolution"] == "not_applicable"
        assert current["attempt_states"] == {"verify": "not_applicable"}

    def test_not_applicable_attempt_does_not_hide_unresolved_attempt(self, store):
        obligations = [{
            "id": "o1", "description": "Verify stage", "source_quote": "Verify stage",
        }]
        steps = [
            {
                "id": "verify_unresolved", "capability": "verification", "effect": "read",
                "task": "Verify stage", "depends_on": [], "covers": ["o1"],
            },
            {
                "id": "verify_not_applicable", "capability": "verification", "effect": "read",
                "task": "Check applicability", "depends_on": [], "covers": ["o1"],
            },
        ]
        store.publish_workflow(
            "wf-mixed-not-applicable", goal="Verify stage",
            obligations=obligations, steps=steps,
        )
        assert store.claim_step(
            "wf-mixed-not-applicable", "verify_unresolved", "peer:first", 30
        )
        assert store.finish_claimed_step(
            "wf-mixed-not-applicable", "verify_unresolved", "peer:first", {
                "status": "success",
                "interpretation": {
                    "verdict": "unsatisfied", "decision": "reject",
                    "satisfied_requirements": [], "unmet_requirements": ["o1"],
                },
            },
        )
        assert store.claim_step(
            "wf-mixed-not-applicable", "verify_not_applicable", "peer:second", 30
        )
        assert store.finish_claimed_step(
            "wf-mixed-not-applicable", "verify_not_applicable", "peer:second", {
                "status": "success",
                "interpretation": {
                    "verdict": "satisfied", "decision": "proceed",
                    "satisfied_requirements": [],
                    "not_applicable_requirements": ["o1"],
                    "unmet_requirements": [],
                },
            },
        )

        current = store.get_obligation_projection("wf-mixed-not-applicable")["o1"]
        assert current["state"] == "unresolved"
        assert current["resolution"] == "unresolved"
        assert current["attempt_states"] == {
            "verify_unresolved": "unresolved",
            "verify_not_applicable": "not_applicable",
        }

    def test_cancelled_workflow_rejects_an_inflight_amendment(self, store):
        obligations = [{"id": "o1", "description": "Work", "source_quote": "Work"}]
        steps = [{
            "id": "work", "capability": "research", "task": "Work",
            "depends_on": [], "covers": ["o1"],
        }]
        store.publish_workflow(
            "wf-cancel-amend", goal="Work", obligations=obligations, steps=steps,
        )
        assert store.cancel_workflow("wf-cancel-amend", reason="User cancelled")

        with pytest.raises(ValueError, match="cancelled workflow"):
            store.amend_workflow(
                "wf-cancel-amend", expected_revision=1,
                obligations=obligations,
                steps=[*steps, {
                    "id": "retry", "capability": "research", "task": "Retry",
                    "depends_on": [], "covers": ["o1"],
                }],
                reason="Late planner response",
            )


class TestAtomicStepClaiming:
    """
    Atomic claiming prevents two agents from executing the same step.
    This is critical for parallel workflows — without it, two agents
    could both grab the same step and do duplicate work.

    Uses Redis SETNX (set-if-not-exists) for lock-free atomic operation.
    """

    def test_first_claim_succeeds(self, store):
        steps = [{"id": "step-1", "agent": "any", "task": "work", "depends_on": []}]
        store.init_workflow_graph("wf-claim", steps)

        assert store.claim_step("wf-claim", "step-1", "agent-a") is True
        assert store.get_step_status("wf-claim", "step-1") == "in_progress"

    def test_second_claim_fails(self, store):
        """Two agents racing to claim the same step — only one wins."""
        steps = [{"id": "step-1", "agent": "any", "task": "work", "depends_on": []}]
        store.init_workflow_graph("wf-race", steps)

        assert store.claim_step("wf-race", "step-1", "agent-a") is True
        assert store.claim_step("wf-race", "step-1", "agent-b") is False

    def test_only_current_claimant_can_renew_or_commit(self, store):
        store.init_workflow_graph(
            "wf-fenced",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        claim_id = "agent-a:claim-a"
        assert store.claim_step("wf-fenced", "step-1", claim_id, lease_seconds=30)
        assert store.get_step_definition("wf-fenced", "step-1")["claimed_by"] == "agent-a"

        assert store.renew_step_claim("wf-fenced", "step-1", "agent-b:claim-b", 30) is False
        assert store.finish_claimed_step(
            "wf-fenced", "step-1", "agent-b:claim-b", {"status": "success", "output": "stale"}
        ) is False
        assert store.get_step_output("wf-fenced", "step-1") is None

        assert store.renew_step_claim("wf-fenced", "step-1", claim_id, 30) is True
        assert store.get_step_definition("wf-fenced", "step-1")["claimed_by"] == "agent-a"
        assert store.finish_claimed_step(
            "wf-fenced", "step-1", claim_id, {"status": "success", "output": "fresh"}
        ) is True
        assert store.get_step_status("wf-fenced", "step-1") == "completed"
        assert store.get_step_output("wf-fenced", "step-1")["output"]["output"] == "fresh"

    def test_expired_claim_is_recovered_for_another_peer(self, store):
        store.init_workflow_graph(
            "wf-recover-claim",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        assert store.claim_step("wf-recover-claim", "step-1", "claim-a", lease_seconds=30)
        store._store._redis.delete("step_lock:wf-recover-claim:step-1")

        assert store.recover_expired_step_claim("wf-recover-claim", "step-1") is True
        assert store.get_step_status("wf-recover-claim", "step-1") == "pending"
        assert store.claim_step("wf-recover-claim", "step-1", "claim-b", lease_seconds=30)

    def test_epoch_exhaustion_requeues_same_peer_without_terminal_output(self, store):
        store.init_workflow_graph(
            "wf-epoch-rollover",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        claim_id = "agent-a:epoch-1"
        assert store.claim_step(
            "wf-epoch-rollover", "step-1", claim_id, lease_seconds=30
        )

        assert store.continue_claimed_step(
            "wf-epoch-rollover",
            "step-1",
            claim_id,
            resume_agent_id="agent-a",
        )

        step = store.get_step_definition("wf-epoch-rollover", "step-1")
        assert step["status"] == "pending"
        assert step["resume_agent_id"] == "agent-a"
        assert step["resume_context"] == {
            "_resume": True,
            "_new_execution_epoch": True,
        }
        assert step["execution_epochs"] == 2
        assert store.get_step_output("wf-epoch-rollover", "step-1") is None
        assert not store.continue_claimed_step(
            "wf-epoch-rollover",
            "step-1",
            claim_id,
            resume_agent_id="agent-a",
        )

    def test_a_provider_outage_requeues_the_step_after_a_wait_without_spending_an_epoch(
        self, store, monkeypatch,
    ):
        """A model provider that is down says nothing about the step: it resumes from its
        checkpoint once the wait ends, and the epoch limit is not spent on the outage."""
        now = [1000.0]
        monkeypatch.setattr("jarviscore.storage.redis_store.time.time", lambda: now[0])
        store.init_workflow_graph(
            "wf-outage",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        for outages, wait in ((1, 60), (2, 120)):
            claim_id = f"agent-a:attempt-{outages}"
            assert store.claim_step("wf-outage", "step-1", claim_id, lease_seconds=30)
            assert store.postpone_claimed_step(
                "wf-outage", "step-1", claim_id, resume_agent_id="agent-a",
            )
            step = store.get_step_definition("wf-outage", "step-1")
            assert step["status"] == "pending" and step["provider_outages"] == outages
            assert step["not_before"] == now[0] + wait
            assert step["resume_context"] == {"_resume": True, "_new_execution_epoch": True}
            assert int(step.get("execution_epochs") or 1) == 1
            assert not store.claim_step("wf-outage", "step-1", "agent-b:early", lease_seconds=30)
            now[0] += wait
        assert store.claim_step("wf-outage", "step-1", "agent-a:back", lease_seconds=30)
        assert not store.postpone_claimed_step(
            "wf-outage", "step-1", "agent-a:attempt-2", resume_agent_id="agent-a",
        )

    def test_resuming_a_waiting_step_renews_its_execution_epoch(self, store):
        store.init_workflow_graph(
            "wf-human-resume",
            [{"id": "step-1", "capability": "purchase", "task": "buy", "depends_on": []}],
        )
        claim_id = "agent-a:approval"
        assert store.claim_step("wf-human-resume", "step-1", claim_id, lease_seconds=30)
        assert store.finish_claimed_step(
            "wf-human-resume",
            "step-1",
            claim_id,
            {"status": "waiting", "typed_outcome": "WAITING_FOR_APPROVAL"},
            status="waiting",
        )

        step = store.resume_workflow_step(
            "wf-human-resume",
            "step-1",
            context={"_approved_actions": ["purchase-1"]},
        )

        assert step["status"] == "pending"
        assert step["resume_agent_id"] == "agent-a"
        assert step["resume_context"] == {
            "_approved_actions": ["purchase-1"],
            "_resume": True,
            "_new_execution_epoch": True,
        }

    def test_empty_epoch_delta_clears_prior_continuation_workspace(self, store):
        store.init_workflow_graph(
            "wf-clear-delta",
            [{"id": "step-1", "capability": "analysis", "task": "work", "depends_on": []}],
        )
        first_claim = "agent-a:epoch-1"
        assert store.claim_step("wf-clear-delta", "step-1", first_claim, lease_seconds=30)
        assert store.continue_claimed_step(
            "wf-clear-delta",
            "step-1",
            first_claim,
            resume_agent_id="agent-a",
            continuation_workspace_delta={"manifest_blob_path": "delta-1.json"},
        )
        assert store.get_step_definition("wf-clear-delta", "step-1")[
            "continuation_workspace_delta"
        ]["manifest_blob_path"] == "delta-1.json"

        second_claim = "agent-a:epoch-2"
        assert store.claim_step("wf-clear-delta", "step-1", second_claim, lease_seconds=30)
        assert store.continue_claimed_step(
            "wf-clear-delta",
            "step-1",
            second_claim,
            resume_agent_id="agent-a",
            continuation_workspace_delta=None,
        )

        assert "continuation_workspace_delta" not in store.get_step_definition(
            "wf-clear-delta", "step-1"
        )

    def test_partial_semantics_are_available_for_recipient_authorization(self, store):
        store.publish_workflow(
            "wf-semantic-gate",
            goal="Verify then act",
            obligations=[],
            steps=[
                {
                    "id": "verify", "capability": "verification", "effect": "read",
                    "task": "Verify", "depends_on": [],
                },
                {
                    "id": "write", "capability": "writer", "effect": "write",
                    "task": "Write", "depends_on": ["verify"],
                },
                {
                    "id": "respond", "capability": "response", "effect": "final_response",
                    "task": "Respond", "depends_on": ["verify"],
                },
            ],
        )
        assert store.claim_step("wf-semantic-gate", "verify", "peer:verify", 30)
        assert store.finish_claimed_step(
            "wf-semantic-gate",
            "verify",
            "peer:verify",
            {
                "status": "success",
                "output": {"verified": False},
                "interpretation": {
                    "verdict": "partial",
                    "decision": "hold",
                    "meaning": "Verification is incomplete.",
                    "satisfied_requirements": [],
                    "unmet_requirements": ["Verified identity"],
                    "evidence_refs": [],
                },
            },
        )

        verify = store.get_step_definition("wf-semantic-gate", "verify")
        assert verify["semantic_outcome"] == "partial"
        assert verify["semantic_decision"] == "hold"
        assert store.are_dependencies_met("wf-semantic-gate", "write") is True
        assert store.get_dependency_blockers("wf-semantic-gate", "write") == {}
        assert store.get_dependency_blockers("wf-semantic-gate", "respond") == {}
        assert store.are_dependencies_met("wf-semantic-gate", "respond") is True
        assert store.claim_step("wf-semantic-gate", "respond", "peer:respond", 30) is True

    def test_final_response_waits_for_semantic_reconciliation_settlement(self, store):
        store.publish_workflow(
            "wf-response-reconciliation",
            goal="Verify then report",
            obligations=[{
                "id": "o1", "description": "Verify", "source_quote": "Verify",
            }],
            steps=[
                {
                    "id": "verify", "capability": "verification", "effect": "read",
                    "task": "Verify", "depends_on": [], "covers": ["o1"],
                    "plan_revision": 1,
                },
                {
                    "id": "respond", "capability": "response",
                    "effect": "final_response", "task": "Respond",
                    "depends_on": ["verify"], "plan_revision": 1,
                },
            ],
        )
        assert store.claim_step(
            "wf-response-reconciliation", "verify", "peer:verify", 30
        )
        assert store.finish_claimed_step(
            "wf-response-reconciliation",
            "verify",
            "peer:verify",
            {
                "status": "success",
                "output": {"verified": False},
                "interpretation": {
                    "verdict": "unsatisfied",
                    "decision": "reject",
                    "meaning": "Verification is incomplete.",
                    "satisfied_requirements": [],
                    "unmet_requirements": ["o1"],
                    "evidence_refs": [],
                },
            },
        )

        assert not store.are_dependencies_met(
            "wf-response-reconciliation", "respond"
        )
        assert not store.claim_step(
            "wf-response-reconciliation", "respond", "peer:respond", 30
        )
        assert store.save_workflow_reconciliation_settlement(
            "wf-response-reconciliation",
            1,
            {
                "event": "semantic_reconciliation_settled",
                "obligation_status": "blocked",
                "reason": "No executable remediation remains.",
            },
        )
        assert store.are_dependencies_met(
            "wf-response-reconciliation", "respond"
        )
        assert store.claim_step(
            "wf-response-reconciliation", "respond", "peer:respond", 30
        )

    def test_resuming_a_step_rejects_a_response_still_composing_from_the_pause(self, store):
        store.publish_workflow(
            "wf-response-inflight",
            goal="Order then report",
            obligations=[{"id": "o1", "description": "Order", "source_quote": "Order"}],
            steps=[
                {
                    "id": "order", "capability": "shop", "effect": "write",
                    "task": "Order", "depends_on": [], "covers": ["o1"],
                    "plan_revision": 1,
                },
                {
                    "id": "respond", "capability": "response",
                    "effect": "final_response", "task": "Respond",
                    "depends_on": ["order"], "plan_revision": 1,
                },
            ],
        )
        assert store.claim_step("wf-response-inflight", "order", "peer:order", 30)
        assert store.finish_claimed_step(
            "wf-response-inflight", "order", "peer:order",
            {"status": "waiting", "reason": "approval required"},
        )
        assert store.claim_step("wf-response-inflight", "respond", "peer:respond", 30)

        store.resume_workflow_step("wf-response-inflight", "order")

        assert store.get_step_status("wf-response-inflight", "respond") == "pending"
        assert not store.finish_claimed_step(
            "wf-response-inflight", "respond", "peer:respond",
            {"status": "success", "result_summary": "Awaiting your approval."},
        )
        assert store.get_step_output("wf-response-inflight", "respond") is None

    def test_final_response_cannot_satisfy_source_obligations(self, store):
        store.publish_workflow(
            "wf-response-projection",
            goal="Verify and report",
            obligations=[{
                "id": "o1", "description": "Verify", "source_quote": "Verify",
            }],
            steps=[{
                "id": "respond", "capability": "response", "effect": "final_response",
                "task": "Report", "depends_on": [], "covers": ["o1"],
            }],
        )
        assert store.claim_step(
            "wf-response-projection", "respond", "peer:respond", 30
        )
        assert store.finish_claimed_step(
            "wf-response-projection", "respond", "peer:respond",
            {"status": "success", "result_summary": "Verification is incomplete."},
        )

        obligation = store.get_obligation_projection("wf-response-projection")["o1"]
        assert obligation["state"] == "pending"
        assert obligation["current_step_ids"] == []
        assert obligation["attempt_states"] == {}

    def test_large_step_output_round_trips_without_losing_artifact_evidence(self, store):
        store.publish_workflow(
            "wf-large-artifact",
            goal="Preserve evidence",
            obligations=[],
            steps=[{
                "id": "evidence", "capability": "research", "effect": "read",
                "task": "Return evidence", "depends_on": [],
            }],
        )
        large_evidence = {
            "status": "verified",
            "observations": ["evidence"] * 100_000,
        }
        assert store.claim_step(
            "wf-large-artifact", "evidence", "peer:evidence", 30
        )
        assert store.finish_claimed_step(
            "wf-large-artifact",
            "evidence",
            "peer:evidence",
            {"status": "success", "output": large_evidence},
        )

        assert store.get_dependency_outputs(
            "wf-large-artifact", "missing-consumer"
        ) == {}
        saved = store.get_step_output("wf-large-artifact", "evidence")
        assert saved["output"]["output"] == large_evidence

    def test_semantic_proceed_authorizes_ordinary_dependency(self, store):
        store.publish_workflow(
            "wf-semantic-proceed",
            goal="Verify then write",
            obligations=[],
            steps=[
                {
                    "id": "verify", "capability": "verification", "effect": "read",
                    "task": "Verify", "depends_on": [],
                },
                {
                    "id": "write", "capability": "writer", "effect": "write",
                    "task": "Write", "depends_on": ["verify"],
                },
            ],
        )
        assert store.claim_step("wf-semantic-proceed", "verify", "peer:verify", 30)
        assert store.finish_claimed_step(
            "wf-semantic-proceed",
            "verify",
            "peer:verify",
            {
                "status": "success",
                "output": {"verified": True},
                "interpretation": {
                    "verdict": "satisfied",
                    "decision": "proceed",
                    "meaning": "Verification succeeded.",
                    "satisfied_requirements": ["Verified identity"],
                    "unmet_requirements": [],
                    "evidence_refs": ["verified"],
                },
            },
        )

        assert store.are_dependencies_met("wf-semantic-proceed", "write") is True
        assert store.get_dependency_blockers("wf-semantic-proceed", "write") == {}

    def test_recipient_terminal_block_is_not_requeued(self, store):
        store.publish_workflow(
            "wf-recipient-block",
            goal="Do safe work",
            obligations=[],
            steps=[{
                "id": "write", "capability": "writer", "effect": "write",
                "task": "Write safely", "depends_on": [],
            }],
        )
        assert store.claim_step(
            "wf-recipient-block", "write", "peer:write", 30
        )
        assert store.finish_claimed_step(
            "wf-recipient-block",
            "write",
            "peer:write",
            {"status": "blocked", "error": "Relevant evidence is missing"},
        )

        assert store.requeue_blocked_step(
            "wf-recipient-block", "write"
        ) is False
        assert store.get_step_status("wf-recipient-block", "write") == "blocked"

    def test_cancelled_workflow_cannot_be_claimed_renewed_committed_or_recovered(self, store):
        store.publish_workflow(
            "wf-cancelled",
            goal="Do work",
            obligations=[],
            steps=[
                {"id": "active", "capability": "work", "effect": "write", "task": "Work", "depends_on": []},
                {"id": "later", "capability": "work", "effect": "write", "task": "Later", "depends_on": ["active"]},
            ],
        )
        assert store.claim_step("wf-cancelled", "active", "peer:claim", 30)

        assert store.cancel_workflow("wf-cancelled", reason="User cancelled") is True
        assert store.is_workflow_cancelled("wf-cancelled") is True
        assert "wf-cancelled" not in store.get_active_workflows()
        assert store.get_step_status("wf-cancelled", "active") == "cancelled"
        assert store.get_step_status("wf-cancelled", "later") == "cancelled"
        assert store.renew_step_claim("wf-cancelled", "active", "peer:claim", 30) is False
        assert store.finish_claimed_step(
            "wf-cancelled", "active", "peer:claim", {"status": "success"}
        ) is False
        assert store.recover_expired_step_claim("wf-cancelled", "active") is False
        assert store.claim_step("wf-cancelled", "later", "peer:new", 30) is False
        assert store.get_ledger_tail("wf-cancelled")[-1]["event"] == "workflow_cancelled"


# ======================================================================
# Capability Needs (Adaptive Peer Collaboration)
# ======================================================================

class TestCapabilityNeeds:

    def test_need_is_claimed_once_by_matching_capability_and_fulfilled(self, store):
        need_id = store.publish_capability_need(
            "wf-needs",
            requester_agent_id="calendar-1",
            requester_step_id="schedule",
            capability="contact_verification",
            question="Resolve the lead contact path.",
            context={"objective": "Prepare the meeting"},
        )

        assert store.claim_capability_need(
            "wf-needs", need_id, "pipeline-1:claim", {"contact_verification"}, 30
        )
        assert not store.claim_capability_need(
            "wf-needs", need_id, "other:claim", {"contact_verification"}, 30
        )
        assert store.fulfill_capability_need(
            "wf-needs", need_id, "pipeline-1:claim",
            {"status": "success", "output": {"email": "ephy@example.com"}},
        )

        need = store.get_capability_need("wf-needs", need_id)
        assert need["status"] == "fulfilled"
        assert need["fulfilled_by"] == "pipeline-1"
        assert need["result"]["output"]["email"] == "ephy@example.com"

    def test_expired_need_claim_can_be_recovered(self, store):
        need_id = store.publish_capability_need(
            "wf-needs-recover",
            requester_agent_id="requester",
            requester_step_id="step",
            capability="research",
            question="Find evidence.",
        )
        assert store.claim_capability_need(
            "wf-needs-recover", need_id, "peer-a:claim", {"research"}, 30
        )
        store._store._redis.delete(
            f"capability_need_lock:wf-needs-recover:{need_id}"
        )

        assert store.recover_expired_capability_need(
            "wf-needs-recover", need_id
        )
        assert store.claim_capability_need(
            "wf-needs-recover", need_id, "peer-b:claim", {"research"}, 30
        )

    def test_active_need_claim_can_be_renewed_with_fencing(self, store):
        need_id = store.publish_capability_need(
            "wf-needs-renew",
            requester_agent_id="requester",
            requester_step_id="step",
            capability="research",
            question="Find evidence.",
        )
        assert store.claim_capability_need(
            "wf-needs-renew", need_id, "peer-a:claim", {"research"}, 30
        )
        before = store.get_capability_need("wf-needs-renew", need_id)

        assert store.renew_capability_need_claim(
            "wf-needs-renew", need_id, "peer-a:claim", 60
        )
        after = store.get_capability_need("wf-needs-renew", need_id)
        assert after["claim_expires_at"] > before["claim_expires_at"]
        assert not store.renew_capability_need_claim(
            "wf-needs-renew", need_id, "peer-b:stale", 60
        )

        store.cancel_workflow("wf-needs-renew", reason="cancelled")
        assert not store.renew_capability_need_claim(
            "wf-needs-renew", need_id, "peer-a:claim", 60
        )

    def test_failed_peer_result_is_a_failed_mandate(self, store):
        need_id = store.publish_capability_need(
            "wf-needs-failed",
            requester_agent_id="requester",
            requester_step_id="step",
            capability="research",
            question="Find evidence.",
        )
        assert store.claim_capability_need(
            "wf-needs-failed", need_id, "peer-a:claim", {"research"}, 30
        )

        assert store.fulfill_capability_need(
            "wf-needs-failed",
            need_id,
            "peer-a:claim",
            {"status": "failure", "error": "Provider unavailable"},
        )
        need = store.get_capability_need("wf-needs-failed", need_id)
        assert need["status"] == "failed"
        assert need["error"] == "Provider unavailable"

    def test_peer_that_produced_no_completed_result_fails_the_mandate(self, store):
        need_id = store.publish_capability_need(
            "wf-needs-exhausted",
            requester_agent_id="requester",
            requester_step_id="step",
            capability="research",
            question="Find evidence.",
        )
        assert store.claim_capability_need(
            "wf-needs-exhausted", need_id, "peer-a:claim", {"research"}, 30
        )

        assert store.fulfill_capability_need(
            "wf-needs-exhausted",
            need_id,
            "peer-a:claim",
            {"status": "epoch_exhausted", "output": None, "error": "Gate unsatisfied"},
        )
        need = store.get_capability_need("wf-needs-exhausted", need_id)
        assert need["status"] == "failed"
        assert need["error"] == "Gate unsatisfied"

    def test_requester_can_fail_and_unclaim_a_timed_out_mandate(self, store):
        need_id = store.publish_capability_need(
            "wf-needs-timeout",
            requester_agent_id="requester",
            requester_step_id="step",
            capability="research",
            question="Find evidence.",
        )
        assert store.claim_capability_need(
            "wf-needs-timeout", need_id, "peer-a:claim", {"research"}, 30
        )

        assert store.fail_capability_need(
            "wf-needs-timeout", need_id, "requester", "Timed out"
        )
        need = store.get_capability_need("wf-needs-timeout", need_id)
        assert need["status"] == "failed"
        assert need["error"] == "Timed out"
        assert not store.fulfill_capability_need(
            "wf-needs-timeout", need_id, "peer-a:claim", {"status": "success"}
        )


# ======================================================================
# Checkpoints (Crash Recovery)
# ======================================================================

class TestCheckpoints:
    """
    In v0.3.2: process dies → all state lost.
    Now: kernel checkpoints state to Redis after every OODA turn.
    On restart, it loads the checkpoint and resumes.

    This proves the crash recovery mechanism works.
    """

    def test_save_and_load(self, store):
        """Save kernel state, simulate crash, load it back."""
        state = json.dumps({
            "turn": 5,
            "status": "active",
            "subagent_results": ["research done", "code generated"],
            "context": {"db_host": "prod-db"},
        })
        store.save_checkpoint("wf-1", "step-1", state)

        # "Crash" — create new store reference (but same fakeredis backend)
        loaded = store.load_checkpoint("wf-1", "step-1")
        assert loaded is not None
        recovered = json.loads(loaded)
        assert recovered["turn"] == 5
        assert recovered["status"] == "active"
        assert len(recovered["subagent_results"]) == 2

    def test_load_nonexistent(self, store):
        """Loading a checkpoint that doesn't exist returns None (fresh start)."""
        assert store.load_checkpoint("wf-1", "never-ran") is None

    def test_checkpoint_overwrite(self, store):
        """Each checkpoint overwrites the previous (only latest state matters)."""
        store.save_checkpoint("wf-1", "step-1", '{"turn": 1}')
        store.save_checkpoint("wf-1", "step-1", '{"turn": 2}')
        store.save_checkpoint("wf-1", "step-1", '{"turn": 3}')

        loaded = json.loads(store.load_checkpoint("wf-1", "step-1"))
        assert loaded["turn"] == 3


# ======================================================================
# Episodic Ledger (Redis Streams)
# ======================================================================

class TestEpisodicLedger:
    """
    Episodic ledger is an append-only log of agent reasoning.
    Borrowed from IA's cognitive ledger pattern using Redis Streams.

    Used by Phase 8 (Memory) for context windowing and summarization.
    """

    def test_append_and_tail(self, store):
        """Append entries, read them back in chronological order."""
        store.append_ledger_entry("wf-1", {"type": "thinking", "content": "Analyzing data..."})
        store.append_ledger_entry("wf-1", {"type": "tool_call", "tool": "web_search", "query": "API docs"})
        store.append_ledger_entry("wf-1", {"type": "result", "content": "Found 3 endpoints"})

        tail = store.get_ledger_tail("wf-1", count=10)
        assert len(tail) == 3
        # Chronological order (oldest first)
        assert tail[0]["type"] == "thinking"
        assert tail[1]["type"] == "tool_call"
        assert tail[2]["type"] == "result"

    def test_tail_limit(self, store):
        """Tail returns only the last N entries."""
        for i in range(20):
            store.append_ledger_entry("wf-1", {"seq": i})

        tail = store.get_ledger_tail("wf-1", count=5)
        assert len(tail) == 5
        # Should be the last 5
        assert tail[0]["seq"] == 15
        assert tail[4]["seq"] == 19

    def test_entries_have_ids(self, store):
        """Each ledger entry gets a unique Redis Stream ID."""
        store.append_ledger_entry("wf-1", {"type": "test"})
        tail = store.get_ledger_tail("wf-1")
        assert "_id" in tail[0]

    def test_empty_ledger(self, store):
        """Reading an empty ledger returns empty list."""
        assert store.get_ledger_tail("wf-empty") == []


# ======================================================================
# Trace Events (PubSub + List)
# ======================================================================

class TestTraceEvents:
    """
    Trace events enable real-time observability (PubSub) and
    post-hoc audit (List persistence).

    Dual-channel approach: IA only does PubSub (lost if no subscriber).
    We also persist to a List, so traces are never lost.
    """

    def test_publish_persists_to_list(self, store):
        """Trace events are persisted to a Redis List for replay."""
        store.publish_trace_event("trace_events:wf-1", {
            "type": "tool_call",
            "tool": "web_search",
            "timestamp": time.time(),
        })

        # The List key stores all published events
        # Access the internal redis client to verify List
        raw = store._store._redis.lrange("trace_log:trace_events:wf-1", 0, -1)
        assert len(raw) == 1
        parsed = json.loads(raw[0])
        assert parsed["type"] == "tool_call"


# ======================================================================
# Human-in-the-Loop (HITL)
# ======================================================================

class TestHITL:
    """
    HITL enables the kernel to pause for human approval.
    Borrowed from CA's kernel pattern — but CA left the Redis methods
    as stubs. We implemented them for real.

    Full lifecycle: create → pending → resolve (approve/reject) → decision recorded.
    """

    def test_create_request(self, store):
        """Creating a HITL request sets status to pending."""
        req = store.create_hitl_request("wf-1", "step-1", {
            "type": "approval",
            "description": "Deploy to production?",
        })
        assert req["status"] == "pending"
        assert "request_id" in req

    def test_read_pending_request(self, store):
        """A newly created request reads back as pending."""
        store.create_hitl_request("wf-1", "step-1", {"desc": "Approve?"})
        hitl = store.get_hitl_request("wf-1", "step-1")
        assert hitl["status"] == "pending"

    def test_approve_request(self, store):
        """Human approves — decision and responder are recorded."""
        store.create_hitl_request("wf-1", "step-1", {"desc": "Deploy?"})
        store.resolve_hitl_request("wf-1", "step-1",
                                   decision="approved",
                                   responder="admin@company.com",
                                   comment="Looks good, ship it")

        hitl = store.get_hitl_request("wf-1", "step-1")
        assert hitl["status"] == "resolved"
        assert hitl["decision"] == "approved"
        assert hitl["responder"] == "admin@company.com"
        assert hitl["comment"] == "Looks good, ship it"
        assert "resolved_at" in hitl

    def test_reject_request(self, store):
        """Human rejects — kernel should fail the step."""
        store.create_hitl_request("wf-1", "step-1", {"desc": "Risky change"})
        store.resolve_hitl_request("wf-1", "step-1",
                                   decision="rejected",
                                   responder="lead@company.com",
                                   comment="Too risky, needs review")

        hitl = store.get_hitl_request("wf-1", "step-1")
        assert hitl["status"] == "resolved"
        assert hitl["decision"] == "rejected"

    def test_read_nonexistent_request(self, store):
        """Reading a HITL request that doesn't exist returns None."""
        assert store.get_hitl_request("wf-1", "nonexistent") is None

    def test_resolve_nonexistent_returns_false(self, store):
        """Resolving a request that doesn't exist returns False."""
        assert store.resolve_hitl_request("wf-1", "ghost", "approved") is False


# ======================================================================
# Workflow State (full workflow crash recovery)
# ======================================================================

class TestWorkflowState:
    """
    Full workflow state persistence — used by the WorkflowEngine (Phase 7)
    to resume an entire workflow after crash.
    """

    def test_save_and_load(self, store):
        state = json.dumps({
            "workflow_id": "wf-1",
            "total_steps": 5,
            "processed_steps": ["step-1", "step-2"],
            "running_steps": {"step-3": time.time()},
            "failed_steps": [],
            "status": "running",
        })
        store.save_workflow_state("wf-1", state)
        loaded = store.load_workflow_state("wf-1")
        assert loaded is not None
        parsed = json.loads(loaded)
        assert parsed["total_steps"] == 5
        assert "step-2" in parsed["processed_steps"]

    def test_load_nonexistent(self, store):
        assert store.load_workflow_state("never-ran") is None


# ======================================================================
# Utilities
# ======================================================================

class TestUtilities:

    def test_ping(self, store):
        """Ping confirms Redis connectivity."""
        assert store.ping() is True

    def test_flush_workflow(self, store):
        """Flush cleans up all keys for a workflow."""
        store.save_step_output("wf-clean", "step-1", output="data")
        store.merge_shared_context("wf-clean", {"key": "value"})
        store.save_checkpoint("wf-clean", "step-1", "{}")

        deleted = store.flush_workflow("wf-clean")
        assert deleted > 0

        # Everything should be gone
        assert store.get_step_output("wf-clean", "step-1") is None
        assert store.get_shared_context("wf-clean") == {}
        assert store.load_checkpoint("wf-clean", "step-1") is None


# ======================================================================
# Settings Integration
# ======================================================================

class TestSettingsIntegration:
    """Prove that new settings fields exist and have correct defaults."""

    def test_redis_settings(self, monkeypatch):
        monkeypatch.delenv("REDIS_URL", raising=False)
        from jarviscore.config.settings import Settings
        s = Settings(_env_file=None)
        assert s.redis_host == "localhost"
        assert s.redis_port == 6379
        assert s.redis_db == 0
        assert s.redis_url is None
        assert s.redis_context_ttl_days == 7

    def test_storage_settings(self):
        from jarviscore.config.settings import Settings
        s = Settings()
        assert s.storage_backend == "local"
        assert s.storage_base_path == os.path.join(".jarviscore", "blob_storage")

    def test_kernel_settings(self):
        from jarviscore.config.settings import Settings
        s = Settings()
        assert s.kernel_max_turns == 30
        assert s.kernel_max_total_tokens == 80000
        assert s.kernel_thinking_budget == 56000
        assert s.kernel_action_budget == 24000

    def test_llm_routing_settings(self):
        from jarviscore.config.settings import Settings
        s = Settings()
        assert s.coding_model == "dromos-gpt-4.1"
        assert s.task_model == "gpt-4o"

    def test_hitl_settings(self):
        from jarviscore.config.settings import Settings
        s = Settings()
        assert s.hitl_enabled is False
        assert s.hitl_max_confidence == 0.8
        assert s.hitl_min_risk_score == 0.7

    def test_registry_settings(self):
        from jarviscore.config.settings import Settings
        s = Settings()
        assert s.registry_verified_threshold == 1
        assert s.registry_golden_threshold == 5
        assert s.registry_max_cache_size == 500

    def test_browser_settings(self):
        from jarviscore.config.settings import Settings
        s = Settings()
        assert s.browser_enabled is False
        assert s.browser_headless is True
