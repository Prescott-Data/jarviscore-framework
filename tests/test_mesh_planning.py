import json

import pytest

from jarviscore.planning.mesh_planner import (
    GoalObligation,
    MeshPlan,
    MeshPlanError,
    MeshPlannedStep,
    MeshPlanner,
)
from jarviscore.testing import MockLLMClient


def responses(*, obligations=None, steps=None, audit=None):
    obligations = obligations or [{
            "id": "o1",
            "description": "Find evidence",
            "source_ref": "source-1",
        }]
    steps = steps or [{
            "step_id": "research",
            "capability": "research",
        "effect": "read",
            "systems": [],
            "task": "Find evidence and cite it",
            "success_criterion": "At least one source is cited",
            "expected_findings": ["evidence"],
            "depends_on": [],
            "covers": ["o1"],
        }]
    return [
        {"content": json.dumps({"obligations": obligations})},
        {"content": json.dumps({"steps": steps})},
        {"content": json.dumps(audit or {"complete": True, "missing": []})},
    ]


@pytest.mark.asyncio
async def test_mesh_planner_builds_capability_dag_with_complete_obligation_coverage():
    llm = MockLLMClient(responses=responses())
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.goal == "Find evidence"
    assert plan.steps[0].capability == "research"
    assert plan.steps[0].effect == "read"
    assert plan.steps[0].covers == ["o1"]
    assert "agent" not in plan.steps[0].to_dict()
    obligation_prompt = llm.calls[0]["messages"][0]["content"]
    dag_prompt = llm.calls[1]["messages"][0]["content"]
    audit_prompt = llm.calls[2]["messages"][0]["content"]
    assert "LIVE CAPABILITY CATALOG" not in obligation_prompt
    assert "research" in dag_prompt
    assert "agent ID" in dag_prompt
    assert "inspect-or-create" in dag_prompt
    assert "one provider-owned outcome" in dag_prompt
    assert "information required to execute each effectful outcome" in dag_prompt
    assert "naming an entity does not supply its provider identifiers" in dag_prompt
    assert "provider-readback evidence of usable content" in dag_prompt
    assert "umbrella obligation" in obligation_prompt
    assert "directly listed in `depends_on`" in dag_prompt
    assert "Transitive ancestry establishes ordering only" in dag_prompt
    assert "direct dependency supplies only the artifact promised" in dag_prompt
    assert "both original evidence and a transformed decision" in dag_prompt
    assert "directly listed in `depends_on`" in audit_prompt
    assert "Transitive ancestry establishes ordering only" in audit_prompt
    assert "direct dependency as supplying only the artifact promised" in audit_prompt
    assert "independently verifiable success criterion" in audit_prompt
    assert "Resource existence, title, identifier, link or MIME type" in audit_prompt
    assert "operation=`add_dependencies`" in audit_prompt
    assert "producer_step_ids" in audit_prompt
    assert all("json" in prompt for prompt in (obligation_prompt, dag_prompt, audit_prompt))


@pytest.mark.asyncio
@pytest.mark.parametrize("source_context", [
    {"open_room": True, "workspace_source": {"file_count": 6, "manifest_path": "source-manifest.json"}},
    {"source_snapshot": {"files": ["sources/register.csv"]}},
])
async def test_mesh_audit_retains_the_compiler_public_source_context(source_context):
    context = {
        **source_context,
        "acting_for": "requester-17",
        "work_method": "Inspect the exact authorized snapshot.",
        "_private_receipt": "not-for-planning",
    }
    llm = MockLLMClient(responses=responses())
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    await planner.plan("Find evidence", context=context)

    compiler = llm.calls[1]["messages"][0]["content"]
    auditor = llm.calls[2]["messages"][0]["content"]
    decoder = json.JSONDecoder()
    compiler_context, _ = decoder.raw_decode(compiler.split("PUBLIC CONTEXT:\n", 1)[1])
    audit_context, _ = decoder.raw_decode(auditor.split("PUBLIC CONTEXT:\n", 1)[1])
    assert audit_context == compiler_context
    assert all(audit_context[key] == value for key, value in source_context.items())
    assert "done_for" in audit_context and "requester-17" in audit_context["done_for"]
    assert "acting_for" not in audit_context
    assert "work_method" not in audit_context
    assert "_private_receipt" not in audit_context
    assert "not-for-planning" not in auditor


def test_mesh_planner_renders_declared_capability_artifact():
    planner = MeshPlanner(
        MockLLMClient(),
        capabilities={
            "prioritize": {
                "description": "Rank a finding",
                "effects": ["propose"],
                "systems": [],
                "produces": "DecisionRecord(subject_id, decision, rank)",
                "artifact_types": ["DecisionRecord"],
                "requires_artifact_types": ["FindingRecord"],
            },
        },
    )

    catalog = planner._render_capability_catalog()

    assert "produces: DecisionRecord(subject_id, decision, rank)" in catalog
    assert "artifact types: DecisionRecord" in catalog
    assert "requires artifact types: FindingRecord" in catalog


def test_plan_template_validates_without_calling_llm_and_adds_response_step():
    llm = MockLLMClient()
    planner = MeshPlanner(
        llm,
        capabilities={
            "research": {
                "effects": ["read"],
                "artifact_types": ["EvidenceResearch"],
            },
            "answer": {
                "effects": ["propose"],
                "requires_artifact_types": ["EvidenceResearch"],
            },
            "respond": {"effects": ["final_response"]},
        },
        response_capability="respond",
    )
    goal = "Find evidence and answer"

    plan = planner.validate_template(goal, {
        "obligations": [{
            "id": "answer-goal",
            "description": "Answer from evidence",
            "source_quote": goal,
        }],
        "steps": [{
            "id": "research",
            "capability": "research",
            "effect": "read",
            "task": "Find evidence",
            "success_criterion": "Evidence is cited",
            "covers": [],
        }, {
            "id": "answer",
            "capability": "answer",
            "effect": "propose",
            "task": "Answer from evidence",
            "success_criterion": "Answer is supported",
            "depends_on": ["research"],
            "covers": ["answer-goal"],
        }],
    })

    assert llm.calls == []
    assert [step.step_id for step in plan.steps] == [
        "research", "answer", "final_response",
    ]
    assert plan.steps[1].depends_on == ["research"]
    assert plan.steps[2].depends_on == ["research", "answer"]


def test_plan_template_rejects_capability_mismatch_without_calling_llm():
    llm = MockLLMClient()
    planner = MeshPlanner(
        llm,
        capabilities={"research": {"effects": ["read"]}},
    )

    with pytest.raises(MeshPlanError, match="unknown capability 'write' ".strip()):
        planner.validate_template("Find evidence", {
            "obligations": [{
                "id": "o1", "description": "Find evidence",
                "source_quote": "Find evidence",
            }],
            "steps": [{
                "id": "write", "capability": "write", "effect": "write",
                "systems": ["crm"], "task": "Write", "success_criterion": "Written",
                "covers": ["o1"],
            }],
        })

    assert llm.calls == []


def test_declared_artifact_requirements_close_direct_dependencies():
    planner = MeshPlanner(
        MockLLMClient(),
        capabilities={
            "discover": {
                "description": "Discover findings",
                "effects": ["read"],
                "systems": [],
                "artifact_types": ["CandidateFinding"],
            },
            "repair": {
                "description": "Repair findings",
                "effects": ["propose"],
                "systems": [],
                "artifact_types": ["PatchArtifact"],
            },
            "synthesize": {
                "description": "Join exact evidence",
                "effects": ["propose"],
                "systems": [],
                "requires_artifact_types": ["CandidateFinding", "PatchArtifact"],
            },
        },
    )
    steps = [
        MeshPlannedStep(
            "find", "discover", "read", [], "Find", "Found", [], [], []
        ),
        MeshPlannedStep(
            "fix", "repair", "propose", [], "Fix", "Fixed", [], ["find"], []
        ),
        MeshPlannedStep(
            "brief", "synthesize", "propose", [], "Brief", "Briefed", [],
            ["fix"], [],
        ),
    ]

    closed = planner._ensure_declared_artifact_dependencies(steps)

    assert closed[-1].depends_on == ["fix", "find"]

    amended = planner._ensure_declared_artifact_dependencies(
        [MeshPlannedStep(
            "brief_v2", "synthesize", "propose", [], "Brief", "Briefed", [],
            [], [],
        )],
        external_steps=[
            {"id": "find", "capability": "discover"},
            {"id": "fix", "capability": "repair"},
        ],
    )

    assert amended[0].depends_on == ["find", "fix"]


@pytest.mark.asyncio
async def test_mesh_planning_brief_informs_dag_audit_and_repair_not_obligations():
    brief = "Use the target Mesh method, including independent verification when applicable."
    initial_steps = responses()[1]
    repaired_steps = responses(steps=[{
        "step_id": "research", "capability": "research", "effect": "read",
        "systems": [], "task": "Find and independently verify evidence",
        "success_criterion": "Evidence and verification are cited",
        "expected_findings": ["evidence", "verification"],
        "depends_on": [], "covers": ["o1"],
    }])[1]
    llm = MockLLMClient(responses=[
        responses()[0],
        initial_steps,
        {"content": json.dumps({
            "complete": False,
            "missing": [{
                "description": "Independent verification is missing",
                "source_ref": "source-1",
            }],
        })},
        repaired_steps,
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={"research": "Research and verify evidence"},
        planning_brief=brief,
    )

    await planner.plan("Find evidence")

    prompts = [call["messages"][0]["content"] for call in llm.calls]
    assert brief not in prompts[0]
    assert all(brief in prompt for prompt in prompts[1:])
    for prompt in prompts[1:]:
        assert "Explicit source scope, prohibitions and approval boundaries override" in prompt
        assert "Never derive source obligations from this brief" in prompt
        assert "decision-capable outcome" in prompt
        assert "verified no-op" in prompt
    assert "Never derive\nsource provenance from TARGET MESH PLANNING BRIEF" in prompts[2]


@pytest.mark.asyncio
async def test_remembering_for_later_is_agent_memory_not_a_provider_write():
    llm = MockLLMClient(responses=[
        responses()[0],
        responses()[1],
        {"content": json.dumps({"complete": False, "missing": [{
            "description": "Keeping the preference is missing", "source_ref": "source-1",
        }]})},
        responses()[1],
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    await planner.plan("Remember that my partner is vegetarian")

    plan_prompt, audit_prompt, repair_prompt = (
        call["messages"][0]["content"] for call in llm.calls[1:4]
    )
    for prompt in (plan_prompt, repair_prompt):
        assert "own cross-session memory" in prompt
        assert "it is not a provider write and names no system" in prompt
        assert "uses effect `propose` with empty systems" in prompt
        assert "read full content only for items that evidence marks as possibly" in prompt
        assert "estimate is not a total to reconcile against" in prompt
        assert "a current status or latest result speaks for the latest state, not for" in prompt
        assert "cover each item's record for that whole period" in prompt
    assert "every agent has its own cross-session\nmemory, so it needs no provider system" in audit_prompt
    assert "do not require full-content readback of every item unless the goal asks for it" in audit_prompt
    assert "flag a plan that judges\nitems from their current status" in audit_prompt


def test_mesh_planning_brief_reaches_amendment_and_reconciliation_prompts():
    brief = "Preserve the product method while resolving unfinished work."
    planner = MeshPlanner(
        MockLLMClient(),
        capabilities={"research": "Research evidence"},
        planning_brief=brief,
    )
    obligation = GoalObligation("o1", "Find evidence", "Find evidence")
    plan = MeshPlan(
        goal="Find evidence",
        obligations=[obligation],
        steps=[MeshPlannedStep(
            step_id="research", capability="research", effect="read", systems=[],
            task="Find evidence", success_criterion="Evidence found", covers=["o1"],
        )],
    )

    prompts = [
        planner._amendment_prompt(
            plan.goal, plan.obligations, {"o1"}, [], "Evidence missing", {},
        ),
        planner._reconciliation_prompt(
            plan.goal,
            [],
            [],
            2,
            [{
                "event": "semantic_reconciliation_requested",
                "revision": 1,
                "decision": "amend",
                "reason": "Evidence missing",
                "target_obligation_ids": ["o1"],
            }],
        ),
        planner._amendment_audit_prompt(
            plan, current_steps=[], reason="Evidence missing", planning_brief=brief,
        ),
        planner._amendment_repair_prompt(
            plan, audit={"complete": False}, target_obligation_ids={"o1"},
            current_steps=[], reason="Evidence missing", planning_brief=brief,
        ),
        planner._invalid_amendment_repair_prompt(
            plan.goal, plan.obligations, current_steps=[], rejected={"steps": []},
            reason="Evidence missing", validation_error="Invalid dependency",
        ),
    ]

    assert all(brief in prompt for prompt in prompts)
    assert "PRIOR RECONCILIATION HISTORY" in prompts[1]
    assert '"target_obligation_ids": ["o1"]' in prompts[1]
    assert "do not assume another revision is progress" in prompts[1]
    step_prompts = [
        prompt
        for prompt in prompts
        if "Return one valid json object" in prompt or "Audit one reconciled" in prompt
    ]
    assert all("directly listed in `depends_on`" in prompt for prompt in step_prompts)
    assert all(
        "Transitive ancestry establishes ordering only" in prompt
        for prompt in step_prompts
    )
    assert all(
        "direct dependency supplies only its own declared artifact" in prompt
        for prompt in step_prompts
    )


def test_reconciliation_compacts_bulk_artifacts_with_exact_references():
    planner = MeshPlanner(
        MockLLMClient(),
        capabilities={"verification": "Verify evidence"},
    )
    raw_receipt = "command output that must stay durable, not in planning context" * 500
    artifact = {
        "status": "passed",
        "commit_sha": "abc123",
        "runs": [{"stdout": raw_receipt, "exit_code": 0}],
        "execution_state": "executed",
    }
    prompt = planner._reconciliation_prompt(
        "Verify evidence",
        [{"id": "o1", "state": "unresolved"}],
        [{
            "id": "verify", "capability": "verification", "effect": "read",
            "systems": [], "task": "Run checks", "success_criterion": "Checks run",
            "expected_findings": [], "depends_on": [], "covers": ["o1"],
            "status": "completed", "semantic_decision": "proceed",
            "output": {
                "status": "success", "output": artifact, "payload": artifact,
                "result_summary": "Checks ran.",
                "interpretation": {"verdict": "partial", "unmet_requirements": ["o1"]},
            },
        }],
        revision=1,
    )

    assert raw_receipt not in prompt
    assert '"execution_state": "executed"' in prompt
    assert '"artifact_ref": {"step_id": "verify", "path": ["output", "runs"]}' in prompt
    assert '"kind": "duplicate_of_output"' in prompt
    assert '"verdict": "partial"' in prompt


@pytest.mark.asyncio
async def test_mesh_planner_audit_removes_redundant_umbrella_obligation():
    goal = "Execute the launch playbook: find the account and draft the email."
    initial_obligations = [
        {
            "id": "umbrella", "description": "Execute the launch playbook",
            "source_ref": "source-1",
        },
        {
            "id": "find", "description": "Find the account",
            "source_ref": "source-1",
        },
        {
            "id": "draft", "description": "Draft the email",
            "source_ref": "source-1",
        },
    ]
    initial_step = {
        "step_id": "work", "capability": "work", "effect": "read", "systems": [],
        "task": "Execute the playbook", "success_criterion": "Everything completed",
        "expected_findings": [], "depends_on": [],
        "covers": ["umbrella", "find", "draft"],
    }
    corrected_obligations = initial_obligations[1:]
    corrected_step = {
        **initial_step,
        "task": "Find the account and draft the email",
        "covers": ["find", "draft"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"obligations": initial_obligations})},
        {"content": json.dumps({"steps": [initial_step]})},
        {"content": json.dumps({
            "complete": False,
            "missing": ["The umbrella duplicates the concrete outcomes."],
            "obligations": corrected_obligations,
        })},
        {"content": json.dumps({"steps": [corrected_step]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"work": "Perform launch work"})

    plan = await planner.plan(goal)

    assert [item.id for item in plan.obligations] == ["find", "draft"]
    assert plan.steps[0].covers == ["find", "draft"]


@pytest.mark.asyncio
async def test_mesh_planner_adds_configured_user_response_as_the_terminal_step():
    llm = MockLLMClient(responses=responses())
    planner = MeshPlanner(
        llm,
        capabilities={
            "research": "Research evidence",
            "action_briefing": "Produce the user-facing decision",
        },
        response_capability="action_briefing",
    )

    plan = await planner.plan("Find evidence")

    assert [step.step_id for step in plan.steps] == ["research", "final_response"]
    response_step = plan.steps[-1]
    assert response_step.capability == "action_briefing"
    assert response_step.depends_on == ["research"]
    assert response_step.covers == []
    assert "source goal's requested format" in response_step.task
    assert "source goal's output constraints" in response_step.success_criterion


@pytest.mark.asyncio
async def test_the_dag_prompt_says_the_framework_owns_the_response_step():
    # Unstated, planners covered obligations with their own response step,
    # which the framework replaces, and a third of plans needed a repair call.
    llm = MockLLMClient(responses=responses())
    planner = MeshPlanner(
        llm,
        capabilities={"research": "Research evidence", "action_briefing": "Produce the user-facing decision"},
        response_capability="action_briefing",
    )

    await planner.plan("Find evidence")

    dag_prompt = llm.calls[1]["messages"][0]["content"]
    assert "JarvisCore appends the user-facing response step (action_briefing" in dag_prompt
    assert "every obligation must be covered by a domain step" in dag_prompt
    assert planner._amendment_prompt("Find evidence", [], set(), [], "r", {}).count("JarvisCore appends") == 1
    assert MeshPlanner(llm, capabilities={"research": "Research evidence"})._response_rule() == ""


@pytest.mark.asyncio
async def test_mesh_planner_assigns_obligation_truth_to_terminal_domain_work():
    steps = [
        {
            "step_id": "inspect", "capability": "research", "effect": "read",
            "systems": [], "task": "Inspect", "success_criterion": "Mapped",
            "expected_findings": [], "depends_on": [], "covers": ["o1"],
        },
        {
            "step_id": "verify", "capability": "research", "effect": "read",
            "systems": [], "task": "Verify", "success_criterion": "Verified",
            "expected_findings": [], "depends_on": ["inspect"], "covers": ["o1"],
        },
    ]
    planner = MeshPlanner(
        MockLLMClient(responses=responses(steps=steps)),
        capabilities={
            "research": "Research evidence",
            "action_briefing": {
                "description": "Produce the user-facing decision",
                "effects": ["final_response"],
                "systems": [],
            },
        },
        response_capability="action_briefing",
    )

    plan = await planner.plan("Find evidence")

    assert plan.steps[0].covers == []
    assert plan.steps[1].covers == ["o1"]
    assert plan.steps[2].covers == []


@pytest.mark.asyncio
async def test_mesh_planner_owns_final_response_obligation_coverage():
    steps = responses()[1]["content"]
    domain_step = json.loads(steps)["steps"][0]
    model_response = {
        "step_id": "model_response",
        "capability": "action_briefing",
        "effect": "final_response",
        "systems": [],
        "task": "Report the outcome",
        "success_criterion": "The outcome is reported",
        "expected_findings": [],
        "depends_on": ["research"],
        "covers": ["o1"],
    }
    planner = MeshPlanner(
        MockLLMClient(responses=responses(steps=[domain_step, model_response])),
        capabilities={
            "research": "Research evidence",
            "action_briefing": {
                "description": "Produce the user-facing decision",
                "effects": ["final_response"],
                "systems": [],
            },
        },
        response_capability="action_briefing",
    )

    plan = await planner.plan("Find evidence")

    assert [step.step_id for step in plan.steps] == ["research", "final_response"]
    assert plan.steps[-1].covers == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "error"),
    [
        ([{
            "step_id": "research", "capability": "unknown", "effect": "read",
            "task": "Find evidence",
            "success_criterion": "Found", "expected_findings": [], "depends_on": [],
            "covers": ["o1"],
        }], "unknown capability"),
        ([{
            "step_id": "research", "capability": "research", "effect": "read",
            "task": "Find evidence",
            "success_criterion": "Found", "expected_findings": [], "depends_on": [],
            "covers": [],
        }], "uncovered obligation"),
        ([
            {"step_id": "a", "capability": "research", "effect": "read", "task": "A", "success_criterion": "A", "expected_findings": [], "depends_on": ["b"], "covers": ["o1"]},
            {"step_id": "b", "capability": "research", "effect": "read", "task": "B", "success_criterion": "B", "expected_findings": [], "depends_on": ["a"], "covers": []},
        ], "cycle"),
    ],
)
async def test_mesh_planner_rejects_unexecutable_or_lossy_dags(steps, error):
    llm = MockLLMClient(responses=responses(steps=steps))
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    with pytest.raises(MeshPlanError, match=error):
        await planner.plan("Find evidence")


@pytest.mark.asyncio
async def test_mesh_planner_repairs_initially_uncovered_prohibitions():
    obligations = [
        {"id": "o1", "description": "Inspect the repository", "source_ref": "source-1"},
        {"id": "o2", "description": "Do not publish", "source_ref": "source-1"},
        {"id": "o3", "description": "Do not push", "source_ref": "source-1"},
        {"id": "o4", "description": "Do not merge", "source_ref": "source-1"},
    ]
    invalid_steps = [{
        "step_id": "inspect", "capability": "research", "effect": "read",
        "systems": [], "task": "Inspect the repository",
        "success_criterion": "Repository evidence is collected",
        "expected_findings": ["evidence"], "depends_on": [], "covers": ["o1"],
        "dependency_policy": "satisfied",
    }]
    repaired_steps = [{
        **invalid_steps[0],
        "success_criterion": "Repository evidence is collected without publication",
        "covers": ["o1", "o2", "o3", "o4"],
    }]
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"obligations": obligations})},
        {"content": json.dumps({"steps": invalid_steps})},
        {"content": json.dumps({"steps": repaired_steps})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Inspect the repository. Do not publish, push, or merge.")

    assert plan.steps[0].covers == ["o1", "o2", "o3", "o4"]
    repair_prompt = llm.calls[2]["messages"][0]["content"]
    assert "uncovered obligation" in repair_prompt
    assert "constraints, prohibitions and approval boundaries" in repair_prompt


@pytest.mark.asyncio
async def test_mesh_planner_repairs_a_cycle_introduced_by_first_step_repair():
    obligations = [
        {"id": "o1", "description": "Inspect", "source_ref": "source-1"},
        {"id": "o2", "description": "Do not publish", "source_ref": "source-1"},
    ]
    invalid_steps = [{
        "step_id": "inspect", "capability": "research", "effect": "read",
        "systems": [], "task": "Inspect", "success_criterion": "Inspected",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
        "dependency_policy": "satisfied",
    }]
    cyclic_repair = [
        {**invalid_steps[0], "depends_on": ["guard"]},
        {
            "step_id": "guard", "capability": "research", "effect": "read",
            "systems": [], "task": "Verify no publication",
            "success_criterion": "No publication occurred", "expected_findings": [],
            "depends_on": ["inspect"], "covers": ["o2"],
            "dependency_policy": "satisfied",
        },
    ]
    valid_repair = [
        invalid_steps[0],
        {**cyclic_repair[1], "depends_on": ["inspect"]},
    ]
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"obligations": obligations})},
        {"content": json.dumps({"steps": invalid_steps})},
        {"content": json.dumps({"steps": cyclic_repair})},
        {"content": json.dumps({"steps": valid_repair})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Inspect. Do not publish.")

    assert [step.step_id for step in plan.steps] == ["inspect", "guard"]
    assert "dependency cycle" in llm.calls[3]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_mesh_planner_rejects_unknown_obligation_source_reference():
    llm = MockLLMClient(responses=responses(obligations=[{
        "id": "o1", "description": "Invented requirement", "source_ref": "source-missing",
    }]))
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    with pytest.raises(MeshPlanError, match="source_ref"):
        await planner.plan("Find evidence")


@pytest.mark.asyncio
async def test_mesh_planner_hydrates_source_quote_from_compiler_owned_reference():
    valid = responses()
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"obligations": [{
            "id": "o1",
            "description": "Run the requested deep reliability scan",
            "source_ref": "source-1",
        }]})},
        valid[1],
        valid[2],
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Run a deep reliability scan of https://example.com/repo.")

    assert plan.obligations[0].source_quote == (
        "Run a deep reliability scan of https://example.com/repo."
    )
    obligation_prompt = llm.calls[0]["messages"][0]["content"]
    assert '"id": "source-1"' in obligation_prompt
    assert "source_ref" in obligation_prompt
    assert "source_quote" not in obligation_prompt


@pytest.mark.asyncio
async def test_the_audit_reads_obligations_as_the_model_was_asked_to_write_them():
    # Shown source_quote while told the ledger uses source_ref, the auditor
    # rejected correct plans for a field it was never asked to produce.
    llm = MockLLMClient(responses=responses())
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    audit_prompt = llm.calls[2]["messages"][0]["content"]
    ledger = json.loads(audit_prompt.split("OBLIGATIONS:\n", 1)[1].split("\n", 1)[0])
    assert ledger == [{"id": "o1", "kind": "outcome", "description": "Find evidence", "source_ref": "source-1"}]
    assert plan.obligations[0].to_dict()["source_quote"] == "Find evidence"


def test_a_template_quote_is_referenced_by_the_source_block_holding_it():
    goal = "Book a table.\nNo peanuts anywhere.\nNo peanuts anywhere."
    obligations = MeshPlanner._parse_obligations(
        {"obligations": [
            {"id": "o1", "description": "Book", "source_quote": "a table"},
            {"id": "o2", "description": "Whole goal", "source_quote": goal},
            {"id": "o3", "description": "Avoid peanuts", "source_quote": "No peanuts"},
        ]},
        goal,
    )
    assert obligations[0].ledger_entry()["source_ref"] == "source-1"
    assert obligations[1].ledger_entry()["source_ref"] == "source-all"
    # Held by two lines, the quote is shown rather than guessed between them.
    assert obligations[2].ledger_entry()["source_quote"] == "No peanuts"


@pytest.mark.asyncio
async def test_mesh_planner_preserves_selected_multiline_source_block_exactly():
    goal = "Run the reliability scan.\n  Do not publish changes."
    valid = responses(steps=[{
        "step_id": "respect_boundary",
        "capability": "research",
        "effect": "read",
        "systems": [],
        "task": "Inspect without publishing",
        "success_criterion": "No publication occurs",
        "expected_findings": [],
        "depends_on": [],
        "covers": ["approval"],
    }])
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"obligations": [{
            "id": "approval",
            "kind": "external_effect_prohibition",
            "description": "Do not publish changes",
            "source_ref": "source-2",
        }]})},
        valid[1],
        valid[2],
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan(goal)

    assert plan.obligations[0].source_quote == "  Do not publish changes."
    assert plan.obligations[0].kind == "external_effect_prohibition"
    prompt = llm.calls[0]["messages"][0]["content"]
    assert "external_effect_prohibition" in prompt
    assert '"id": "source-2", "text": "  Do not publish changes."' in prompt
    assert '"id": "source-all"' in prompt


@pytest.mark.asyncio
async def test_mesh_planner_requires_source_reference_from_model_output():
    invalid_quote = {"content": json.dumps({"obligations": [{
        "id": "o1",
        "description": "Find evidence",
        "source_quote": "Find evidence",
    }]})}
    valid = responses()
    llm = MockLLMClient(responses=[invalid_quote, valid[0], valid[1], valid[2]])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.obligations[0].source_quote == "Find evidence"
    assert "has no source_ref" in llm.calls[1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_mesh_planner_repairs_invalid_source_reference_before_dag_compilation():
    invalid = {
        "content": json.dumps({"obligations": [{
            "id": "o1", "description": "Find evidence",
            "source_ref": "source-missing",
        }]})
    }
    repaired = {
        "content": json.dumps({"obligations": [{
            "id": "o1", "description": "Find evidence",
            "source_ref": "source-1",
        }]})
    }
    valid = responses()
    llm = MockLLMClient(responses=[invalid, repaired, valid[1], valid[2]])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.obligations[0].source_quote == "Find evidence"
    repair_prompt = llm.calls[1]["messages"][0]["content"]
    assert "source-missing" in repair_prompt
    assert "unknown source_ref" in repair_prompt
    assert '"id": "source-1"' in repair_prompt
    assert "Do not add, remove, merge or split obligations" in repair_prompt


@pytest.mark.asyncio
async def test_mesh_planner_rejects_a_dag_when_independent_audit_finds_an_omission():
    llm = MockLLMClient(responses=responses(audit={
        "complete": False,
        "missing": [{"description": "Preserve approval boundary", "source_ref": "source-1"}],
    }))
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    with pytest.raises(MeshPlanError, match="coverage audit"):
        await planner.plan("Find evidence")


@pytest.mark.asyncio
async def test_mesh_planner_reports_an_unfinished_completion_by_its_stop_reason():
    obligations, _, _ = responses()
    exhausted = {
        "content": "",
        "finish_reason": "length",
        "model": "reasoning-model",
        "tokens": {"input": 3327, "output": 4000, "total": 7327},
        "provider_metadata": {"usage": {
            "completion_tokens_details": {"reasoning_tokens": 4000},
        }},
    }
    llm = MockLLMClient(responses=[obligations, exhausted])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    with pytest.raises(MeshPlanError) as error:
        await planner.plan("Find evidence")

    message = str(error.value)
    assert "finish_reason=length" in message
    assert "reasoning_tokens=4000" in message
    assert "answer_chars=0" in message
    assert "not valid JSON" not in message


@pytest.mark.asyncio
async def test_mesh_planner_repairs_one_failed_coverage_audit_before_publication():
    initial_steps = responses()[1]
    audit_failure = {
        "content": json.dumps({
            "complete": False,
            "missing": [{
                "description": "The evidence path is incomplete",
                "source_quote": "Find evidence",
            }],
        }),
    }
    repaired_steps = responses(steps=[{
        "step_id": "research",
        "capability": "research",
        "effect": "read",
        "systems": [],
        "task": "Find and cite the requested evidence",
        "success_criterion": "The requested evidence is cited",
        "expected_findings": ["cited evidence"],
        "depends_on": [],
        "covers": ["o1"],
    }])[1]
    llm = MockLLMClient(responses=[
        responses()[0], initial_steps, audit_failure, repaired_steps,
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.steps[0].task == "Find and cite the requested evidence"
    assert len(llm.calls) == 5
    repair_prompt = llm.calls[3]["messages"][0]["content"]
    assert "The evidence path is incomplete" in repair_prompt
    assert "Find evidence" in repair_prompt


@pytest.mark.asyncio
async def test_mesh_planner_applies_typed_audit_dependency_correction():
    initial_steps = responses(steps=[
        {
            "step_id": "candidate", "capability": "research", "effect": "read",
            "systems": [], "task": "Find candidate evidence",
            "success_criterion": "Candidate evidence returned",
            "expected_findings": ["candidate evidence"], "depends_on": [],
            "covers": ["o1"],
        },
        {
            "step_id": "ranking", "capability": "research", "effect": "read",
            "systems": [], "task": "Rank candidate evidence",
            "success_criterion": "Evidence-backed ranking returned",
            "expected_findings": ["ranking"], "depends_on": [], "covers": [],
        },
    ])[1]
    audit_failure = {
        "content": json.dumps({
            "complete": False,
            "missing": [{
                "description": "Ranking needs the original candidate evidence",
                "source_ref": "source-1",
            }],
            "corrections": [{
                "operation": "add_dependencies",
                "step_id": "ranking",
                "producer_step_ids": ["candidate"],
            }],
        }),
    }
    audit_success = {
        "content": json.dumps({"complete": True, "missing": []}),
    }
    llm = MockLLMClient(responses=[
        responses()[0], initial_steps, audit_failure, audit_success,
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.steps[1].depends_on == ["candidate"]
    assert len(llm.calls) == 4


@pytest.mark.asyncio
async def test_mesh_planner_repair_can_return_typed_dependency_correction():
    initial_steps = responses(steps=[
        {
            "step_id": "mapping", "capability": "research", "effect": "read",
            "systems": [], "task": "Map the repository",
            "success_criterion": "Repository map returned",
            "expected_findings": ["repository map"], "depends_on": [],
            "covers": [],
        },
        {
            "step_id": "candidate", "capability": "research", "effect": "read",
            "systems": [], "task": "Find candidate evidence",
            "success_criterion": "Candidate evidence returned",
            "expected_findings": ["candidate evidence"], "depends_on": ["mapping"],
            "covers": ["o1"],
        },
        {
            "step_id": "repair", "capability": "research", "effect": "propose",
            "systems": [], "task": "Repair the reproduced defect",
            "success_criterion": "Repair returned",
            "expected_findings": ["repair"], "depends_on": ["candidate"],
            "covers": [],
        },
    ])[1]
    audit_failure = {
        "content": json.dumps({
            "complete": False,
            "missing": [{
                "description": "Repair also needs the repository map",
                "source_ref": "source-1",
            }],
        }),
    }
    typed_repair = {
        "content": json.dumps({
            "corrections": [{
                "operation": "add_dependencies",
                "step_id": "repair",
                "producer_step_ids": ["mapping"],
            }],
        }),
    }
    audit_success = {
        "content": json.dumps({"complete": True, "missing": []}),
    }
    llm = MockLLMClient(responses=[
        responses()[0], initial_steps, audit_failure, typed_repair, audit_success,
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.steps[2].depends_on == ["candidate", "mapping"]
    repair_prompt = llm.calls[3]["messages"][0]["content"]
    assert "return only `corrections`" in repair_prompt


@pytest.mark.parametrize(
    ("correction", "error"),
    [
        (
            {
                "operation": "add_dependencies",
                "step_id": "ranking",
                "producer_step_ids": ["missing"],
            },
            "invalid producer 'missing'",
        ),
        (
            {
                "operation": "add_dependencies",
                "step_id": "candidate",
                "producer_step_ids": ["ranking"],
            },
            "dependency cycle",
        ),
    ],
)
def test_mesh_planner_rejects_invalid_typed_audit_correction(correction, error):
    plan = MeshPlan(
        goal="Find evidence",
        obligations=[GoalObligation("o1", "Find evidence", "Find evidence")],
        steps=[
            MeshPlannedStep(
                step_id="candidate", capability="research", effect="read",
                systems=[], task="Find candidate evidence",
                success_criterion="Candidate evidence returned",
                depends_on=[], covers=["o1"],
            ),
            MeshPlannedStep(
                step_id="ranking", capability="research", effect="read",
                systems=[], task="Rank candidate evidence",
                success_criterion="Evidence-backed ranking returned",
                depends_on=["candidate"], covers=[],
            ),
        ],
    )

    with pytest.raises(MeshPlanError, match=error):
        MeshPlanner._apply_audit_corrections(plan, {"corrections": [correction]})


@pytest.mark.asyncio
async def test_mesh_planner_can_converge_on_second_bounded_audit_repair():
    valid = responses()
    missing = {
        "content": json.dumps({
            "complete": False,
            "missing": [{
                "description": "Provider identifier is unresolved",
                "source_quote": "Find evidence",
            }],
        }),
    }
    repaired_once = responses(steps=[{
        "step_id": "research", "capability": "research", "effect": "read",
        "systems": [], "task": "Find evidence", "success_criterion": "Found",
        "expected_findings": ["evidence"], "depends_on": [], "covers": ["o1"],
    }])[1]
    repaired_twice = responses(steps=[{
        "step_id": "research", "capability": "research", "effect": "read",
        "systems": [], "task": "Resolve and return the source identifier",
        "success_criterion": "Concrete source identifier returned",
        "expected_findings": ["source identifier"], "depends_on": [], "covers": ["o1"],
    }])[1]
    llm = MockLLMClient(responses=[
        valid[0], valid[1], missing, repaired_once, missing, repaired_twice,
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.steps[0].task == "Resolve and return the source identifier"
    assert len(llm.calls) == 7


@pytest.mark.asyncio
async def test_mesh_amendment_repairs_reused_completed_ids_to_a_delta():
    obligations = [{
        "id": "o1", "description": "Verify evidence", "source_quote": "Verify evidence",
    }]
    completed_response = {
        "id": "final_response", "capability": "briefing", "effect": "final_response",
        "systems": [], "task": "Report the first outcome", "success_criterion": "Reported",
        "expected_findings": [], "depends_on": ["verify"], "covers": [],
        "status": "completed", "output": {"result_summary": "First response"},
        "claim_id": "responder:claim", "completed_by": "responder",
    }
    verify = {
        "id": "verify", "capability": "verification", "effect": "read",
        "systems": [], "task": "Verify evidence", "success_criterion": "Verified",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
        "status": "completed", "output": {"interpretation": {"decision": "hold"}},
    }
    rejected = [
        {key: value for key, value in verify.items() if key not in {"status", "output"}},
        {
            **{key: value for key, value in completed_response.items()
               if key not in {"status", "output", "claim_id", "completed_by"}},
            "depends_on": ["verify", "verify_content"],
        },
        {
            "id": "verify_content", "capability": "verification", "effect": "read",
            "systems": [], "task": "Verify content", "success_criterion": "Verified",
            "expected_findings": [], "depends_on": ["verify"], "covers": ["o1"],
        },
    ]
    repaired = [rejected[-1]]
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": rejected})},
        {"content": json.dumps({"steps": repaired})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={
            "verification": {"description": "Verify", "effects": ["read"], "systems": []},
            "briefing": {
                "description": "Report", "effects": ["final_response"], "systems": [],
            },
        },
        response_capability="briefing",
    )

    plan = await planner.amend(
        "Verify evidence", obligations=obligations,
        current_steps=[verify, completed_response], reason="Content remains unverified",
        revision=1,
    )

    assert [step.step_id for step in plan.steps] == [
        "verify_content", "final_response_2",
    ]
    assert "CURRENT STEP DEFINITIONS" in llm.calls[1]["messages"][0]["content"]
    assert "already exists" in llm.calls[1]["messages"][0]["content"]
    assert "claim_id" not in llm.calls[1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_mesh_amendment_repairs_unknown_capability_before_audit():
    obligations = [{
        "id": "o1", "description": "Verify evidence", "source_quote": "Verify evidence",
    }]
    valid_step = {
        "id": "verify", "capability": "verification", "effect": "read",
        "systems": [], "task": "Verify evidence", "success_criterion": "Verified",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [{
            **valid_step, "capability": "invented_reconciliation",
        }]})},
        {"content": json.dumps({"steps": [valid_step]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={
            "verification": {"description": "Verify", "effects": ["read"], "systems": []},
        },
    )

    plan = await planner.amend(
        "Verify evidence", obligations=obligations, current_steps=[],
        reason="A new verification path is available", revision=1,
    )

    assert plan.steps[0].capability == "verification"
    repair_prompt = llm.calls[1]["messages"][0]["content"]
    assert "unknown capability" in repair_prompt
    assert "invented_reconciliation" in repair_prompt


@pytest.mark.asyncio
async def test_mesh_amendment_repair_receives_authoritative_step_invariants():
    obligations = [{
        "id": "o1", "description": "Verify evidence", "source_quote": "Verify evidence",
    }]
    valid_step = {
        "id": "verify", "capability": "verification", "effect": "read",
        "systems": [], "task": "Verify evidence", "success_criterion": "Verified",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
        "dependency_policy": "terminal_evidence",
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [{
            **valid_step, "dependency_policy": "all_must_succeed",
        }]})},
        {"content": json.dumps({"steps": [valid_step]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={
            "verification": {"description": "Verify", "effects": ["read"], "systems": []},
        },
    )

    await planner.amend(
        "Verify evidence", obligations=obligations, current_steps=[],
        reason="A new verification path is available", revision=1,
    )

    amendment_prompt = llm.calls[0]["messages"][0]["content"]
    repair_prompt = llm.calls[1]["messages"][0]["content"]
    for prompt in (amendment_prompt, repair_prompt):
        assert "dependency_policy must be exactly `satisfied` or `terminal_evidence`" in prompt
        assert "cover every UNRESOLVED OBLIGATION ID" in prompt


def test_amendment_audit_distinguishes_attempt_completion_from_effect_execution():
    plan = MeshPlan(
        goal="Draft an invitation",
        obligations=[GoalObligation("o1", "Draft invitation", "Draft an invitation")],
        steps=[MeshPlannedStep(
            step_id="draft_retry", capability="email", effect="write",
            systems=["gmail"], task="Create the draft", success_criterion="Draft exists",
            depends_on=["draft_first"], covers=["o1"],
        )],
        revision=2,
    )
    prompt = MeshPlanner._amendment_audit_prompt(
        plan,
        current_steps=[{
            "id": "draft_first", "capability": "email", "effect": "write",
            "systems": ["gmail"], "task": "Create the draft",
            "success_criterion": "Draft exists", "expected_findings": [],
            "depends_on": [], "covers": ["o1"], "status": "completed",
            "semantic_decision": "reject",
            "output": {"output": {"status": "blocked", "execution_state": "not_executed"}},
        }],
        reason="The first attempt did not execute",
    )

    assert '"execution_state": "not_executed"' in prompt
    assert "attempt ended; it does not prove its provider" in prompt
    assert "must not repeat an already\nexecuted provider outcome" in prompt
    assert "may advance only the blocked obligations named" in prompt


def test_amendment_audit_allows_corrective_work_after_rejected_evidence_attempts():
    plan = MeshPlan(
        goal="Repair and verify",
        obligations=[GoalObligation("o1", "Repair defect", "Repair defect")],
        steps=[MeshPlannedStep(
            step_id="repair_followup", capability="repair", effect="propose",
            systems=[], task="Complete caller migration",
            success_criterion="Patch compiles", depends_on=["repair_first"],
            covers=["o1"], dependency_policy="terminal_evidence",
        )],
        revision=2,
    )
    prompt = MeshPlanner._amendment_audit_prompt(
        plan,
        current_steps=[{
            "id": "repair_first", "capability": "repair", "effect": "propose",
            "systems": [], "task": "Repair constructor",
            "success_criterion": "Patch compiles", "expected_findings": [],
            "depends_on": [], "covers": ["o1"], "status": "completed",
            "semantic_decision": "reject",
            "output": {"output": {"status": "applied"}},
        }],
        reason="The applied patch did not update callers.",
    )

    assert "semantically rejected read or propose attempts" in prompt
    assert "distinct corrective successors" in prompt
    assert "no new write, notify or destructive step repeats" in prompt


@pytest.mark.asyncio
async def test_reconciliation_can_only_settle_an_existing_gap_as_blocked():
    planner = MeshPlanner(
        MockLLMClient(responses=[{"content": json.dumps({
            "decision": "settle_blocked", "reason": "A human-only fact is missing.",
        })}]),
        capabilities={"verification": "Verify evidence"},
    )
    decision = await planner.reconciliation_decision(
        "Verify evidence", obligations=[], current_steps=[], revision=1,
    )
    assert decision["decision"] == "settle_blocked"

    ambiguous = MeshPlanner(
        MockLLMClient(responses=[{"content": json.dumps({
            "decision": "settle", "reason": "Everything is satisfied.",
        })}]),
        capabilities={"verification": "Verify evidence"},
    )
    with pytest.raises(MeshPlanError, match="settle_blocked"):
        await ambiguous.reconciliation_decision(
            "Verify evidence", obligations=[], current_steps=[], revision=1,
        )


@pytest.mark.asyncio
async def test_mesh_amendment_uses_second_repair_after_invalid_first_repair():
    obligations = [{
        "id": "o1", "description": "Verify evidence", "source_quote": "Verify evidence",
    }]
    valid_step = {
        "id": "verify", "capability": "verification", "effect": "read",
        "systems": [], "task": "Verify evidence", "success_criterion": "Verified",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [valid_step]})},
        {"content": json.dumps({"complete": False, "missing": ["Needs repair"]})},
        {"content": json.dumps({"steps": [{**valid_step, "effect": "invented"}]})},
        {"content": json.dumps({"steps": [valid_step]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={
            "verification": {"description": "Verify", "effects": ["read"], "systems": []},
        },
    )

    plan = await planner.amend(
        "Verify evidence", obligations=obligations, current_steps=[],
        reason="A new verification path is available", revision=1,
    )

    assert plan.steps[0].effect == "read"
    assert "Repair draft failed validation" in llm.calls[3]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_mesh_amendment_returns_only_new_work():
    obligations = [{
        "id": "o1", "description": "Verify evidence", "source_quote": "Verify evidence",
    }]
    completed = {
        "id": "verify_first", "capability": "verification", "effect": "read",
        "systems": [], "task": "First verification", "success_criterion": "Attempted",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
        "status": "completed", "output": {"interpretation": {"decision": "hold"}},
    }
    remediation = {
        "id": "verify_again", "capability": "verification", "effect": "read",
        "systems": [], "task": "Verify with the new capability",
        "success_criterion": "Verified", "expected_findings": [],
        "depends_on": ["verify_first"], "covers": ["o1"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [remediation]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={
            "verification": {"description": "Verify", "effects": ["read"], "systems": []},
        },
    )

    plan = await planner.amend(
        "Verify evidence", obligations=obligations, current_steps=[completed],
        reason="A new verification path is available", revision=1,
    )

    assert [step.step_id for step in plan.steps] == ["verify_again"]


def test_amendment_audit_and_repair_include_failed_terminal_evidence():
    obligations = [GoalObligation("o1", "Verify evidence", "Verify evidence")]
    failed = {
        "id": "verify_failed", "capability": "verification", "effect": "read",
        "systems": [], "task": "Verify evidence", "success_criterion": "Verified",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
        "status": "failed", "output": {"error": "selector was incomplete"},
    }
    remediation = MeshPlannedStep(
        step_id="verify_again", capability="verification", effect="read", systems=[],
        task="Verify from failed evidence", success_criterion="Verified",
        depends_on=["verify_failed"], covers=["o1"],
        dependency_policy="terminal_evidence",
    )
    plan = MeshPlan("Verify evidence", obligations, [remediation], revision=2)

    audit_prompt = MeshPlanner._amendment_audit_prompt(
        plan, current_steps=[failed], reason="Correct the failed verification",
    )
    repair_prompt = MeshPlanner._amendment_repair_prompt(
        plan, audit={"complete": False, "missing": ["repair"]},
        target_obligation_ids={"o1"},
        current_steps=[failed], reason="Correct the failed verification",
    )

    assert "verify_failed" in audit_prompt
    assert '"status": "failed"' in audit_prompt
    assert "TERMINAL ATTEMPT DEFINITIONS" in audit_prompt
    assert "verify_failed" in repair_prompt
    assert '"status": "failed"' in repair_prompt
    assert "TERMINAL STEP DEFINITIONS" in repair_prompt


@pytest.mark.asyncio
async def test_amendment_retries_authorized_purchases_but_never_adds_new_ones():
    obligations = [
        {"id": "o_need", "kind": "outcome", "description": "Work out what is needed", "source_quote": "Work out what we need"},
        {"id": "o_order", "kind": "outcome", "description": "Order it", "source_quote": "order it"},
    ]
    base = {"systems": [], "success_criterion": "Done", "expected_findings": []}
    current_steps = [
        {**base, "id": "restock", "capability": "restock", "effect": "propose", "task": "Plan",
         "depends_on": [], "covers": ["o_need"], "status": "completed"},
        {**base, "id": "order", "capability": "shop", "effect": "write", "systems": ["browser"],
         "task": "Order", "depends_on": ["restock"], "covers": ["o_order"], "status": "completed"},
    ]
    retry = {**base, "step_id": "order_again", "capability": "shop", "effect": "write",
             "systems": ["browser"], "task": "Retry the order", "depends_on": ["restock"],
             "covers": ["o_order"]}
    interim = {**base, "step_id": "interim_buy", "capability": "shop", "effect": "write",
               "systems": ["browser"], "task": "Buy essentials now", "depends_on": ["restock"],
               "covers": ["o_need"]}
    report = {**base, "step_id": "report_gap", "capability": "restock", "effect": "propose",
              "task": "Report the early run-outs", "depends_on": ["restock"], "covers": ["o_need"]}
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [retry, interim]})},
        {"content": json.dumps({"steps": [retry, report]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={
        "restock": {"description": "Plan", "effects": ["propose"], "systems": []},
        "shop": {"description": "Shop", "effects": ["read", "write"], "systems": ["browser"]},
    })

    plan = await planner.amend(
        "Work out what we need and order it", obligations=obligations,
        target_obligation_ids={"o_need", "o_order"}, current_steps=current_steps,
        reason="The order was not confirmed and supplies run out early", revision=1,
    )

    assert [step.step_id for step in plan.steps] == ["order_again", "report_gap"]
    repair_prompt = llm.calls[1]["messages"][-1]["content"]
    assert "interim_buy adds a write effect" in repair_prompt


@pytest.mark.asyncio
async def test_amendment_response_receives_the_artifacts_of_settled_obligations():
    """A list correction must not cut the final answer off from settled outreach."""
    obligations = [
        {"id": "o_list", "description": "Curate the list", "source_quote": "list"},
        {"id": "o_outreach", "description": "Write outreach as CSV", "source_quote": "CSV"},
    ]
    step = {
        "capability": "prospecting", "effect": "read", "systems": [],
        "success_criterion": "Done", "expected_findings": [],
    }
    current_steps = [
        {**step, "id": "step-1", "task": "Curate", "depends_on": [], "covers": ["o_list"],
         "status": "completed"},
        {**step, "id": "step-2", "task": "Outreach", "depends_on": ["step-1"],
         "covers": ["o_outreach"], "status": "completed"},
        {**step, "id": "final_response", "capability": "respond",
         "effect": "final_response", "task": "Answer", "depends_on": ["step-2"],
         "covers": [], "status": "completed"},
    ]
    correction = {
        **step, "id": "step-3", "task": "Correct the list", "depends_on": ["step-1"],
        "covers": ["o_list"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [correction]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={"prospecting": "Prospect", "respond": "Respond"},
        response_capability="respond",
    )

    plan = await planner.amend(
        "Curate a list and write outreach as CSV",
        obligations=obligations,
        target_obligation_ids={"o_list"},
        current_steps=current_steps,
        reason="One firm did not qualify",
        revision=1,
        obligation_projection={
            "o_list": {"state": "unresolved", "attempt_states": {"step-1": "unresolved"}},
            "o_outreach": {"state": "satisfied", "attempt_states": {"step-2": "satisfied"}},
        },
    )

    response = plan.steps[-1]
    assert response.effect == "final_response"
    assert response.step_id == "final_response_2"
    assert response.depends_on == ["step-3", "step-2"]


@pytest.mark.asyncio
async def test_amendment_response_uses_the_attempt_that_satisfied_the_obligation():
    """A later failed attempt on a settled obligation is not its producer."""
    obligations = [
        {"id": "o_list", "description": "Curate the list", "source_quote": "list"},
        {"id": "o_outreach", "description": "Write outreach as CSV", "source_quote": "CSV"},
    ]
    step = {
        "capability": "prospecting", "effect": "read", "systems": [],
        "success_criterion": "Done", "expected_findings": [],
    }
    current_steps = [
        {**step, "id": "step-1", "task": "Curate", "depends_on": [], "covers": ["o_list"],
         "status": "completed"},
        {**step, "id": "outreach-a", "task": "Outreach", "depends_on": ["step-1"],
         "covers": ["o_outreach"], "status": "completed"},
        {**step, "id": "outreach-b", "task": "Outreach again", "depends_on": ["step-1"],
         "covers": ["o_outreach"], "status": "failed"},
    ]
    correction = {
        **step, "id": "step-3", "task": "Correct the list", "depends_on": ["step-1"],
        "covers": ["o_list"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [correction]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={"prospecting": "Prospect", "respond": "Respond"},
        response_capability="respond",
    )

    plan = await planner.amend(
        "Curate a list and write outreach as CSV",
        obligations=obligations,
        target_obligation_ids={"o_list"},
        current_steps=current_steps,
        reason="One firm did not qualify",
        revision=1,
        obligation_projection={
            "o_list": {"state": "unresolved", "attempt_states": {"step-1": "unresolved"}},
            "o_outreach": {
                "state": "satisfied",
                "attempt_states": {"outreach-a": "satisfied", "outreach-b": "unresolved"},
            },
        },
    )

    assert plan.steps[-1].depends_on == ["step-3", "outreach-a"]


def _gtm_reverification_history():
    """Shape of live run gtm-live-73455c56 when its first revision was planned."""
    obligations = [
        {"id": f"obligation-{n}", "description": f"Need {n}", "source_quote": "account"}
        for n in range(1, 9)
    ]
    step = {
        "capability": "gtm", "effect": "read", "systems": [],
        "success_criterion": "Done", "expected_findings": [], "status": "completed",
    }
    current_steps = [
        {**step, "id": "step-1", "task": "Research", "depends_on": [],
         "covers": ["obligation-1", "obligation-2", "obligation-3", "obligation-4"]},
        {**step, "id": "step-2", "task": "Assess fit", "depends_on": ["step-1"],
         "covers": ["obligation-5"]},
        {**step, "id": "step-3", "effect": "propose", "task": "Draft email",
         "depends_on": ["step-1", "step-2"],
         "covers": ["obligation-6", "obligation-7", "obligation-8"]},
        {**step, "id": "final_response", "capability": "action_briefing",
         "effect": "final_response", "task": "Answer",
         "depends_on": ["step-3", "step-1", "step-2"], "covers": []},
    ]
    targets = {"obligation-1", "obligation-4", "obligation-5", "obligation-6", "obligation-7"}
    projection = {
        item["id"]: (
            {"state": "unresolved", "attempt_states": {"step-1": "unresolved"}}
            if item["id"] in targets else
            {"state": "satisfied", "attempt_states": {
                "step-3" if item["id"] == "obligation-8" else "step-1": "satisfied"
            }}
        )
        for item in obligations
    }

    def new(step_id, effect, covers, depends_on):
        return {
            "step_id": step_id, "capability": "gtm", "effect": effect, "systems": [],
            "task": f"{step_id} work", "success_criterion": "Done",
            "expected_findings": [], "depends_on": depends_on, "covers": covers,
        }

    delta = [
        new("step-4", "read", ["obligation-1", "obligation-4"], ["step-1"]),
        new("step-5", "read", ["obligation-5"], ["step-4", "step-2"]),
        new("step-6", "propose", ["obligation-6", "obligation-7"],
            ["step-4", "step-5", "step-3"]),
    ]
    return obligations, current_steps, targets, projection, delta


@pytest.mark.asyncio
async def test_amendment_response_depends_on_every_new_producer():
    """The answer reads all new evidence, not only the last new step's artifact."""
    obligations, current_steps, targets, projection, delta = (
        _gtm_reverification_history()
    )
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": delta})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={"gtm": "Go to market", "action_briefing": "Brief the user"},
        response_capability="action_briefing",
    )

    plan = await planner.amend(
        "Qualify one account and draft outreach",
        obligations=obligations,
        target_obligation_ids=targets,
        current_steps=current_steps,
        reason="Re-verify the decision-maker",
        revision=1,
        obligation_projection=projection,
    )

    response = plan.steps[-1]
    assert response.step_id == "final_response_2"
    assert response.depends_on == ["step-4", "step-5", "step-6", "step-1", "step-3"]


@pytest.mark.asyncio
async def test_amendment_repair_is_asked_to_cover_only_the_amendment_targets():
    obligations, current_steps, targets, projection, delta = (
        _gtm_reverification_history()
    )
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": delta})},
        {"content": json.dumps({"complete": False, "missing": ["Draft lacks a source"]})},
        {"content": json.dumps({"steps": delta})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(
        llm,
        capabilities={"gtm": "Go to market", "action_briefing": "Brief the user"},
        response_capability="action_briefing",
    )

    await planner.amend(
        "Qualify one account and draft outreach",
        obligations=obligations,
        target_obligation_ids=targets,
        current_steps=current_steps,
        reason="Re-verify the decision-maker",
        revision=1,
        obligation_projection=projection,
    )

    repair_prompt = llm.calls[2]["messages"][0]["content"]
    assert (
        "cover every UNRESOLVED OBLIGATION ID exactly through new work: "
        + json.dumps(sorted(targets))
    ) in repair_prompt
    assert '"obligation-2"' not in repair_prompt.split("INVARIANTS:", 1)[1]


@pytest.mark.asyncio
async def test_mesh_amendment_cannot_supersede_satisfied_obligations():
    obligations = [
        {"id": "satisfied", "description": "Keep verified evidence", "source_quote": "verified evidence"},
        {"id": "unresolved", "description": "Resolve missing evidence", "source_quote": "missing evidence"},
    ]
    overbroad = {
        "id": "restate", "capability": "verification", "effect": "read",
        "systems": [], "task": "Restate all evidence", "success_criterion": "Restated",
        "expected_findings": [], "depends_on": [], "covers": ["satisfied", "unresolved"],
    }
    targeted = {
        **overbroad, "id": "resolve", "task": "Resolve missing evidence",
        "covers": ["unresolved"],
    }
    llm = MockLLMClient(responses=[
        {"content": json.dumps({"steps": [overbroad]})},
        {"content": json.dumps({"steps": [targeted]})},
        {"content": json.dumps({"complete": True, "missing": []})},
    ])
    planner = MeshPlanner(llm, capabilities={"verification": "Verify evidence"})

    plan = await planner.amend(
        "Keep verified evidence and resolve missing evidence",
        obligations=obligations,
        target_obligation_ids={"unresolved"},
        current_steps=[],
        reason="Missing evidence remains unresolved",
        revision=1,
    )

    assert [step.covers for step in plan.steps] == [["unresolved"]]
    assert "outside the amendment target" in llm.calls[1]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_mesh_planner_treats_one_expected_finding_as_one_finding():
    llm = MockLLMClient(responses=responses(steps=[{
        "step_id": "research",
        "capability": "research",
        "effect": "read",
        "systems": [],
        "task": "Find evidence",
        "success_criterion": "Evidence found",
        "expected_findings": "one evidence summary",
        "depends_on": [],
        "covers": ["o1"],
    }]))
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.steps[0].expected_findings == ["one evidence summary"]


@pytest.mark.asyncio
async def test_mesh_planner_accepts_canonical_step_id_from_current_ledger():
    llm = MockLLMClient(responses=responses(steps=[{
        "id": "research", "capability": "research", "effect": "read",
        "systems": [], "task": "Find evidence", "success_criterion": "Found",
        "expected_findings": [], "depends_on": [], "covers": ["o1"],
    }]))
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    plan = await planner.plan("Find evidence")

    assert plan.steps[0].step_id == "research"


@pytest.mark.asyncio
async def test_mesh_planner_requires_an_explicit_valid_effect_for_every_step():
    missing_effect = responses(steps=[{
        "step_id": "research", "capability": "research", "task": "Find evidence",
        "success_criterion": "Found", "expected_findings": [], "depends_on": [],
        "covers": ["o1"],
    }])
    planner = MeshPlanner(
        MockLLMClient(responses=missing_effect),
        capabilities={"research": "Research evidence"},
    )
    with pytest.raises(MeshPlanError, match="valid effect"):
        await planner.plan("Find evidence")


@pytest.mark.asyncio
async def test_mesh_planner_rejects_effect_outside_capability_authority():
    planner = MeshPlanner(
        MockLLMClient(responses=responses(steps=[{
            "step_id": "research", "capability": "research", "effect": "write",
            "systems": ["public_web"],
            "task": "Create a record", "success_criterion": "Record created",
            "expected_findings": [], "depends_on": [], "covers": ["o1"],
        }])),
        capabilities={
            "research": {
                "description": "Read evidence",
                "effects": ["read"],
                "systems": ["public_web"],
            },
        },
    )

    with pytest.raises(MeshPlanError, match="does not authorize effect 'write'"):
        await planner.plan("Find evidence")


@pytest.mark.asyncio
async def test_mesh_planner_rejects_system_outside_capability_authority():
    planner = MeshPlanner(
        MockLLMClient(responses=responses(steps=[{
            "step_id": "research", "capability": "research", "effect": "read",
            "systems": ["slack"], "task": "Read Slack", "success_criterion": "Read",
            "expected_findings": [], "depends_on": [], "covers": ["o1"],
        }])),
        capabilities={
            "research": {
                "description": "Read public evidence",
                "effects": ["read"],
                "systems": ["public_web"],
            },
        },
    )

    with pytest.raises(MeshPlanError, match="does not authorize systems.*slack"):
        await planner.plan("Find evidence")


@pytest.mark.asyncio
@pytest.mark.parametrize("systems", [[], ["hubspot", "slack"]])
async def test_mesh_planner_requires_one_provider_for_mutating_outcomes(systems):
    planner = MeshPlanner(
        MockLLMClient(responses=responses(steps=[{
            "step_id": "manage_deal", "capability": "deal_management",
            "effect": "write", "systems": systems,
            "task": "Establish the lead's deal and current stage",
            "success_criterion": "A verified deal and stage exist",
            "expected_findings": ["deal identity", "deal stage"],
            "depends_on": [], "covers": ["o1"],
        }])),
        capabilities={
            "deal_management": {
                "description": "Establish CRM deal state",
                "effects": ["read", "write"],
                "systems": ["hubspot", "slack"],
            },
        },
    )

    with pytest.raises(MeshPlanError, match="exactly one system"):
        await planner.plan("Find evidence")

@pytest.mark.asyncio
async def test_the_audit_knows_proposing_is_how_shared_files_change():
    """A redo on a room's files was refused: the audit demanded a `write` nobody can do."""
    llm = MockLLMClient(responses=responses() + responses())
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    await planner.plan("Find evidence", {"source_snapshot": {"snapshot_id": "s1"}})
    await planner.plan("Find evidence", {})

    with_files = llm.calls[2]["messages"][0]["content"]
    without_files = llm.calls[5]["messages"][0]["content"]
    assert "Never require a `write` or a system to edit them" in with_files
    assert "including a redo of an earlier attempt" in with_files
    assert "Never require a `write` or a system to edit them" not in without_files


@pytest.mark.asyncio
async def test_the_planner_is_told_what_doing_work_for_a_person_means():
    """A bare acting_for became plan steps to "resolve the person's own account" before acting."""
    llm = MockLLMClient(responses=responses())
    planner = MeshPlanner(llm, capabilities={"research": "Research evidence"})

    await planner.plan("Find evidence", {"acting_for": "acme/dave", "room": {"id": "claims"}})

    prompts = " ".join(call["messages"][0]["content"] for call in llm.calls)
    assert '"acting_for"' not in prompts
    assert "acme/dave. Every step runs as this person" in prompts
    assert "No step finds, resolves or checks their account, identity or authority." in prompts
    audit = next(call["messages"][0]["content"] for call in llm.calls
                 if call["messages"][0]["content"].startswith("Audit"))
    assert "Never require a step to find, resolve or name that person's account" in audit


@pytest.mark.asyncio
async def test_a_plan_cut_off_by_the_output_allowance_says_how_to_raise_it():
    """A reasoning model can spend its whole allowance thinking and return no plan."""

    class Exhausted:
        async def generate(self, **_):
            return {"content": "", "finish_reason": "length", "model": "gpt-5.6-luna",
                    "tokens": {"output": 4000}}

    with pytest.raises(MeshPlanError) as error:
        await MeshPlanner(Exhausted(), capabilities={"research": "Find evidence"}).plan("Find evidence")
    assert "LLM_MODEL_OUTPUT_LIMITS" in str(error.value)
    assert '"gpt-5.6-luna": 32000' in str(error.value)
