"""
Mesh — Central orchestrator for the JarvisCore agent framework.

The Mesh manages agent lifecycle, enables peer-to-peer communication,
runs workflow orchestration, and adapts to available infrastructure
automatically.  You never specify a "mode" — the Mesh detects what is
reachable (Redis, SWIM) at start() time and activates the right features.

Capabilities (auto-detected, always accurate after start()):
  "workflow"          — WorkflowEngine ready  (always enabled)
  "run_loops"         — Agents with run() are running  (when present)
  "peer_local"        — PeerClient routing via in-process registry  (always)
  "peer_distributed"  — PeerClient routing via Redis pub/sub  (with Redis)
  "peer_swim"         — PeerClient routing via SWIM/ZMQ  (with P2P stack)
  "redis"             — RedisContextStore connected
  "blob"              — BlobStorage connected
  "auth"              — AuthenticationManager active
  "nexus"             — NexusLocalStore ready (when NEXUS_GATEWAY_URL set or NEXUS_ENABLED=true)
  "athena"            — AthenaClient connected (when ATHENA_URL set)
  "prometheus"        — Metrics server running

Usage:
    mesh = Mesh()                    # No mode — auto-detects everything
    mesh.add(ScraperAgent)
    mesh.add(AnalystAgent)           # Can have run() — will be started
    await mesh.start()               # Infrastructure probed, features enabled
    results = await mesh.workflow(   # Workflow engine always available
        "my-pipeline", [...]
    )
    await mesh.run_forever()         # Start run() loops for agents that have them
"""
from typing import AsyncIterator, List, Dict, Any, Optional, Set
import asyncio
import copy
import json
import logging
import time
import warnings
from contextlib import asynccontextmanager
from dataclasses import asdict
from uuid import uuid4

from .agent import Agent
from .envelope import attach_result_summary
from .pool import Pool, PoolState, holding
from jarviscore.orchestration.envelopes import (
    ExecutionBudget,
    neutral_context,
    terminal_step_status,
)
from jarviscore.orchestration.budget import is_provider_outage, workflow_budget_scope
from jarviscore.orchestration.step_context import in_step
from jarviscore.auth.spending import spending_scope
from jarviscore.auth.principal import act_for
from jarviscore.kernel.state import ToolReceiptError, hydrate_receipt_evidence

logger = logging.getLogger(__name__)



def provider_unavailable(result: Any) -> bool:
    """Whether a step stopped because every model provider was away (see ProviderUnavailable)."""
    if not isinstance(result, dict):
        return False
    meta = result.get("yield_metadata") or {}
    return "PROVIDER_UNAVAILABLE" in (result.get("typed_outcome"), meta.get("typed_outcome"))

class MeshMode:  # noqa: N801 (kept as deprecated shim — do not use in new code)
    """
    Deprecated shim — kept only for backward-compatibility imports.

    ``MeshMode`` no longer controls Mesh behaviour.  The Mesh auto-detects
    what infrastructure is available and activates features accordingly.
    Do not pass ``mode=`` when constructing ``Mesh()``.

    If you are importing ``MeshMode`` anywhere, switch to
    ``mesh.has_capability(cap)`` for runtime capability checks.
    """
    AUTONOMOUS  = "autonomous"
    DISTRIBUTED = "distributed"
    P2P         = "p2p"
    AUTO        = "auto"
    LOCAL       = "autonomous"
    MESH        = "auto"

    def __init__(self, value: str = "auto"):
        self.value = value

    def __eq__(self, other):
        if isinstance(other, MeshMode):
            return self.value == other.value
        return self.value == other

    def __hash__(self):
        return hash(self.value)

    def __repr__(self):
        return f"MeshMode({self.value!r})"


class Mesh:
    """
    Central orchestrator for JarvisCore agent framework.

    The Mesh manages agent lifecycle, coordinates execution, and provides
    three operational modes:

    1. **Autonomous Mode**: Execute multi-step workflows locally
       - User defines workflow steps with dependencies
       - Mesh routes tasks to capable agents
       - Handles crash recovery and checkpointing

    2. **Distributed Mode**: Run as P2P service (workflow-driven)
       - Agents join P2P network and announce capabilities
       - Receive and execute tasks from other nodes
       - Coordinate with remote agents for complex workflows

    3. **P2P Mode**: Direct agent-to-agent communication
       - Agents run their own execution loops via run() method
       - Agents communicate directly via self.peers client
       - No workflow engine - agents control their own flow

    Example (Autonomous):
        mesh = Mesh(mode="autonomous")
        mesh.add(ScraperAgent)
        mesh.add(ProcessorAgent)

        await mesh.start()
        results = await mesh.workflow("scrape-and-process", [
            {"agent": "scraper", "task": "Scrape example.com"},
            {"agent": "processor", "task": "Process data", "depends_on": [0]}
        ])

    Example (Distributed):
        mesh = Mesh(mode="distributed")
        mesh.add(APIAgent)
        mesh.add(DatabaseAgent)

        await mesh.start()
        await mesh.serve_forever()  # Run as workflow service

    Example (P2P):
        mesh = Mesh(mode="p2p")
        mesh.add(ScoutAgent)    # Has run() method
        mesh.add(AnalystAgent)  # Has run() method

        await mesh.start()
        await mesh.run_forever()  # Agents run their own loops
    """

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        **_legacy_kwargs,  # absorbs deprecated mode= kwarg without crashing
    ):
        """
        Initialize Mesh orchestrator.

        Args:
            config: Optional configuration dictionary:
                - redis_url:            Redis connection string (auto-detected from env)
                - p2p_enabled:          bool — enable SWIM/ZMQ peer transport
                - checkpoint_interval:  save checkpoints every N steps (default: 1)
                - max_parallel:         max parallel step execution (default: 5)

        The Mesh detects available infrastructure at ``start()`` time and
        activates features accordingly.  You do not need to specify a mode.
        Pass ``REDIS_URL`` in the environment and the Mesh will use Redis
        automatically in production.
        """
        if _legacy_kwargs.get("mode"):
            warnings.warn(
                "Mesh(mode=...) is deprecated and has no effect. "
                "The Mesh auto-detects infrastructure at start() time. "
                "Remove the mode= argument.",
                DeprecationWarning,
                stacklevel=2,
            )

        self.config: Dict[str, Any] = config or {}

        # Agent registries
        self.agents: List[Agent] = []
        self._agent_registry: Dict[str, List[Agent]] = {}  # role → agents
        self._agent_ids: Set[str] = set()
        self._capability_index: Dict[str, List[Agent]] = {}  # capability → agents

        # Infrastructure components — populated at start()
        self._p2p_coordinator = None
        self._workflow_engine = None
        self._auth_manager    = None
        self._redis_store     = None
        self._settings        = None
        self._blob_storage    = None
        self._nexus_store     = None   # NexusLocalStore — when nexus is configured
        self._athena_client   = None   # AthenaClient — when ATHENA_URL set
        self._decision_client = None   # JevDecisionClient — when TypeSafe is configured
        self._distributed_worker_tasks: List[asyncio.Task] = []
        self._distributed_step_tasks: Set[asyncio.Task] = set()
        self._pools: Dict[str, PoolState] = {}
        self._mesh_planner_task: Optional[asyncio.Task] = None
        self._scheduler_task: Optional[asyncio.Task] = None
        self._agent_run_tasks: List[asyncio.Task] = []

        # Capability set — populated at start() based on what's reachable
        # Inspect with mesh.has_capability(cap) or mesh.capabilities
        self._capabilities: Set[str] = set()

        # Deprecated mode shim — reflects detected capabilities after start()
        # Kept so code doing `mesh.mode.value` doesn't crash
        self.mode = MeshMode("auto")

        self._started = False
        # Background loops end on this, not on cancellation alone: agent code may absorb a cancel.
        self._stopping = False
        self._node_id = f"mesh-{uuid4().hex[:12]}"
        # A state change on this node wakes its loops at once; polling covers other nodes.
        self._activity = asyncio.Event()
        self._activity_generation = 0
        self._workflow_activity: Dict[str, asyncio.Event] = {}
        # Workflows this node's execute_goal calls are waiting on, by caller count.
        self._driving: Dict[str, int] = {}
        self._draining = False
        self._logger = logging.getLogger("jarviscore.mesh")
        self._logger.info("Mesh created — capabilities will be detected at start()")

    def add(
        self,
        agent_class_or_instance,
        agent_id: Optional[str] = None,
        pool: Optional[Pool] = None,
        **kwargs
    ) -> Agent:
        """
        Register an agent with the mesh.

        Args:
            agent_class_or_instance: Agent class to instantiate, or pre-instantiated
                agent (from wrap() function). Must inherit from Agent.
            agent_id: Optional unique identifier for the agent (ignored if instance)
            pool: Optional ``Pool`` letting the mesh run more instances of this
                agent while its work queues up. Needs the agent class, and suits
                agents that keep no per-instance state between steps.
            **kwargs: Additional arguments passed to agent constructor (ignored if instance)

        Returns:
            Agent instance

        Raises:
            ValueError: If agent with same role already registered
            TypeError: If agent doesn't inherit from Agent

        Example:
            mesh = Mesh()

            # Add a class (will be instantiated)
            scraper = mesh.add(ScraperAgent, agent_id="scraper-1")

            # Add a pre-instantiated agent (from wrap())
            wrapped = wrap(my_instance, role="processor", capabilities=["processing"])
            mesh.add(wrapped)
        """
        # Check if it's already an instance (from wrap() function)
        if isinstance(agent_class_or_instance, Agent):
            if pool is not None:
                raise TypeError(
                    "A pool creates members from the agent class; pass the class, "
                    "not an instance"
                )
            agent = agent_class_or_instance
        else:
            # It's a class - validate and instantiate
            agent_class = agent_class_or_instance
            if not issubclass(agent_class, Agent):
                raise TypeError(
                    f"{agent_class.__name__} must inherit from Agent base class"
                )
            agent = agent_class(agent_id=agent_id, **kwargs)

        # Check for duplicate agent_ids
        if agent.agent_id in self._agent_ids:
            raise ValueError(
                f"Agent with id '{agent.agent_id}' already registered. "
                f"Each agent must have a unique agent_id."
            )

        # If agent_id was NOT explicitly provided (auto-generated),
        # prevent duplicate roles to avoid accidents
        # For instances (from wrap()), check if it's a new role
        is_instance = isinstance(agent_class_or_instance, Agent)
        if not is_instance and agent_id is None and agent.role in self._agent_registry:
            raise ValueError(
                f"Agent with role '{agent.role}' already registered. "
                f"Use agent_id parameter to create multiple agents with same role."
            )

        # Link agent to mesh
        agent._mesh = self

        # Register agent
        self.agents.append(agent)
        self._agent_ids.add(agent.agent_id)

        # Register by role (allow multiple agents per role)
        if agent.role not in self._agent_registry:
            self._agent_registry[agent.role] = []
        self._agent_registry[agent.role].append(agent)

        # Index by capabilities
        for capability in agent.capabilities:
            if capability not in self._capability_index:
                self._capability_index[capability] = []
            self._capability_index[capability].append(agent)

        if pool is not None:
            member_class, member_id = agent_class_or_instance, agent.agent_id
            state = PoolState(
                spec=pool,
                factory=lambda: member_class(agent_id=member_id, **kwargs),
                base=agent,
            )
            state.grow = lambda state=state: self._grow_pool(state)
        else:
            state = PoolState(spec=Pool(min=1, max=1), factory=None, base=agent, declared=False)
        self._pools[agent.agent_id] = state

        self._logger.info(
            f"Registered agent: {agent.agent_id} "
            f"(role={agent.role}, capabilities={agent.capabilities})"
        )

        return agent

    async def start(self):
        """
        Initialize mesh and setup all registered agents.

        This method:
        1. Calls setup() on all registered agents
        2. Initializes P2P coordinator (distributed mode)
        3. Announces agent capabilities to network (distributed mode)
        4. Initializes workflow engine (autonomous mode)

        Raises:
            RuntimeError: If no agents registered or already started

        Example:
            mesh = Mesh()
            mesh.add(ScraperAgent)
            await mesh.start()  # Agents are now ready
        """
        if self._started:
            raise RuntimeError("Mesh already started. Call stop() first.")

        if not self.agents:
            raise RuntimeError("No agents registered. Use mesh.add() to register agents.")

        self._draining = False
        self._logger.info("Starting mesh — probing infrastructure...")

        # ── 1. Infrastructure detection ───────────────────────────────────────
        # Settings reads .env, but much of the runtime (search keys, browser
        # options) reads os.environ, so a key in .env reached only half of it:
        # SERPER_API_KEY in .env never turned on web search. Export .env so
        # both agree; anything already in the process environment wins.
        try:
            from dotenv import load_dotenv

            load_dotenv(".env", override=False)
        except Exception as exc:
            self._logger.debug("Could not export .env to the environment: %s", exc)
        from jarviscore.config.settings import Settings
        self._settings = Settings()
        self._redis_store = self._init_redis(self._settings)
        self._blob_storage = self._init_blob_storage(self._settings)

        # Nexus: always available (local encrypted store, zero dep)
        self._nexus_store = self._init_nexus()

        # Athena: optional, when ATHENA_URL is set
        self._athena_client = self._init_athena(self._settings)

        # TypeSafe: optional typed-decision model, separate from text generation
        self._decision_client = self._init_decision_client(self._settings)

        # AutoAgent constructs its Kernel during setup, so routing settings must
        # reach Mesh config before agent.setup() reads it.
        for knob in (
            "kernel_router_provider",
            "typesafe_router_min_confidence",
            "task_complexity_provider",
            "typesafe_complexity_min_confidence",
            "rag_decision_provider",
            "rag_typesafe_max_concurrent",
            "rag_typesafe_injection_max",
            "rag_typesafe_contradicts_min",
            "rag_typesafe_relevant_min",
            "rag_typesafe_evidence_min",
            "browser_headless",
            "browser_model",
            "browser_profile_dir",
            "browser_control_url",
            "browser_locale",
            "browser_timezone",
            "egress_proxy_url",
            "egress_proxy_bypass",
            "telemetry_trace_dir",
            "hitl_targets",
        ):
            if knob in self._settings.model_fields_set:
                self.config.setdefault(knob, getattr(self._settings, knob))

        if self._redis_store:
            self._capabilities.add("redis")
            self._capabilities.add("peer_distributed")
        if self._blob_storage:
            self._capabilities.add("blob")
        if self._nexus_store:
            self._capabilities.add("nexus")
        if self._athena_client:
            self._capabilities.add("athena")
        if self._decision_client:
            self._capabilities.add("decisions")
            from jarviscore.execution.decisions import JevDecisionClient

            if isinstance(self._decision_client, JevDecisionClient):
                self._capabilities.add("decisions_typesafe")

        # ── 2. Infrastructure injection into agents ───────────────────────────
        # Must happen before agent.setup() so agents can use stores during setup
        self._inject_infrastructure()

        # ── 3. Agent setup ────────────────────────────────────────────────────
        for agent in self.agents:
            try:
                await agent.setup()
                self._logger.info("Agent setup complete: %s", agent.agent_id)
            except Exception as exc:
                self._logger.error("Failed to setup agent %s: %s", agent.agent_id, exc)
                if self._decision_client is not None:
                    await self._decision_client.close()
                    self._decision_client = None
                raise

        # ── 4. P2P coordinator (when SWIM is configured) ──────────────────────
        # Merge Settings.p2p_enabled → config so P2P_ENABLED=true in .env works
        # without requiring the developer to pass config={"p2p_enabled": True} to Mesh().
        if self._settings and getattr(self._settings, "p2p_enabled", False):
            self.config.setdefault("p2p_enabled", True)

        # Merge explicitly-set Settings kernel/workflow knobs → config so env vars
        # (KERNEL_WALL_CLOCK_MS=..., WORKFLOW_STEP_TIMEOUT=...) actually take effect.
        # Config dict passed to Mesh() still wins over environment (issue #135).
        if self._settings:
            for knob in (
                "kernel_max_turns",
                "kernel_max_total_tokens",
                "kernel_thinking_budget",
                "kernel_action_budget",
                "kernel_wall_clock_ms",
                "workflow_step_timeout",
            ):
                if knob in self._settings.model_fields_set:
                    self.config.setdefault(knob, getattr(self._settings, knob))

        peers_injected = False
        if self.config.get("p2p_enabled", False):
            self._logger.info("Initializing P2P coordinator (SWIM)...")
            try:
                from jarviscore.p2p import P2PCoordinator
                from jarviscore.config import get_config_from_dict
                full_config = get_config_from_dict(self.config)
                self._p2p_coordinator = P2PCoordinator(self.agents, full_config)
                await self._p2p_coordinator.start()
                self._capabilities.add("peer_swim")
                self._logger.info("✓ P2P coordinator started")

                # The coordinator answers capability requests from here on, and
                # announcing can take a minute when known peers are unreachable.
                # Register PeerClients now, or a peer that already learned of an
                # agent has its request dropped for want of a client to deliver to.
                self._inject_peer_clients()
                peers_injected = True

                # Wait for SWIM to stabilise: if seed_nodes are configured,
                # poll until at least one peer is known (up to 5s); otherwise
                # a short 0.3s pause is enough for single-node scenarios.
                seed_nodes = self.config.get("seed_nodes", "")
                if seed_nodes:
                    deadline = asyncio.get_event_loop().time() + 5.0
                    while asyncio.get_event_loop().time() < deadline:
                        members = getattr(
                            getattr(self._p2p_coordinator, "swim_manager", None),
                            "alive_members", None,
                        )
                        if members:
                            break
                        await asyncio.sleep(0.2)
                else:
                    await asyncio.sleep(0.3)

                await self._p2p_coordinator.announce_capabilities()
                await self._p2p_coordinator.request_peer_capabilities()
                self._logger.info("✓ P2P capabilities announced and exchanged")
            except ModuleNotFoundError as exc:
                # P2P is on by default and its extra is optional: running
                # local-only without it is the documented behaviour, not a fault.
                self._p2p_coordinator = None
                self._logger.info(
                    "P2P dependencies are not installed (%s); running local-only. "
                    "Install jarviscore-framework[p2p] for multi-node meshes.", exc.name,
                )
            except Exception as exc:
                self._logger.warning("P2P coordinator init failed (continuing without): %s", exc)

        # ── 5. PeerClients — always injected, transport depends on capabilities
        # With P2P they already were, as the coordinator started; replacing them
        # would orphan any request already in flight.
        if not peers_injected:
            self._inject_peer_clients()
        self._capabilities.add("peer_local")
        self._logger.info(
            "✓ PeerClients injected (transports: %s)",
            ", ".join(c for c in self._capabilities if c.startswith("peer")),
        )

        # ── 6. Authentication ─────────────────────────────────────────────────
        # A vault without a manager can spend credentials but never obtain them:
        # the agent finds a provider one consent away and has nothing to run the
        # consent with. So the gateway being configured is enough to build it.
        gateway_url = getattr(self._settings, "nexus_gateway_url", None)
        if self.config.get("auth_mode") or gateway_url:
            try:
                from jarviscore.auth.manager import AuthenticationManager
                self._auth_manager = AuthenticationManager(self.config)
                self._capabilities.add("auth")
                self._logger.info(
                    "✓ AuthenticationManager started (mode=%s)",
                    self.config.get("auth_mode") or "gateway",
                )
            except Exception as exc:
                self._logger.warning("Auth manager init failed (continuing without): %s", exc)

        if self._auth_manager:
            injected = sum(
                1 for agent in self.agents
                if getattr(agent, "requires_auth", False)
                and not setattr(agent, "_auth_manager", self._auth_manager)  # type: ignore
            )
            if injected:
                self._logger.info("✓ AuthenticationManager injected into %d agent(s)", injected)

        # ── 7. Workflow engine — ALWAYS started (not mode-gated) ─────────────
        self._logger.info("Initializing workflow engine...")
        try:
            from jarviscore.orchestration import WorkflowEngine
            self._workflow_engine = WorkflowEngine(
                mesh=self,
                p2p_coordinator=self._p2p_coordinator,
                config=self.config,
                redis_store=self._redis_store,
            )
            await self._workflow_engine.start()
            self._capabilities.add("workflow")
            self._logger.info("✓ Workflow engine started")
        except Exception as exc:
            self._logger.warning("WorkflowEngine init failed (continuing without): %s", exc)

        # ── 8. Distributed worker — when Redis is available ───────────────────
        if "redis" in self._capabilities:
            if self._has_planning_llm():
                self._mesh_planner_task = asyncio.create_task(
                    self._run_mesh_planner_worker(),
                    name=f"mesh-planner-{self._node_id}",
                )
            self._distributed_worker_tasks = [
                asyncio.create_task(
                    self._run_pool(self._pools[agent.agent_id]),
                    name=f"distributed-worker-{agent.agent_id}",
                )
                for agent in self.agents
                if getattr(agent, "mesh_worker", True)
            ]
            self._scheduler_task = asyncio.create_task(
                self._run_scheduler(), name=f"mesh-scheduler-{self._node_id}"
            )
            self._logger.info(
                "✓ %d distributed worker(s) started (Redis-backed step claiming)",
                len(self._distributed_worker_tasks),
            )

        # ── 9. Prometheus metrics ─────────────────────────────────────────────
        if self._settings and self._settings.prometheus_enabled:
            try:
                from jarviscore.telemetry.metrics import start_prometheus_server
                start_prometheus_server(self._settings.prometheus_port)
                self._capabilities.add("prometheus")
                self._logger.info(
                    "✓ Prometheus metrics on port %d", self._settings.prometheus_port
                )
            except Exception as exc:
                self._logger.warning("Prometheus init failed: %s", exc)

        # ── 10. Update deprecated mode shim for any code that reads mesh.mode ─
        if "peer_swim" in self._capabilities:
            self.mode = MeshMode("p2p")
        elif "redis" in self._capabilities:
            self.mode = MeshMode("distributed")
        else:
            self.mode = MeshMode("autonomous")

        self._started = True
        self._stopping = False
        self._logger.info(
            "Mesh started: %d agent(s) | capabilities: %s",
            len(self.agents),
            ", ".join(sorted(self._capabilities)),
        )

    async def workflow(
        self,
        workflow_id: str,
        steps: List[Dict[str, Any]],
        timeout_per_step: Optional[float] = None,
        on_behalf_of: Any = None,
    ) -> List[Dict[str, Any]]:
        """
        Execute a multi-step workflow.

        Args:
            workflow_id: Unique workflow identifier (for crash recovery)
            steps: List of step specifications, each containing:
                - agent: Agent role or capability to execute step
                - task: Task description
                - depends_on: List of step indices this step depends on (optional)
                - params: Additional parameters (optional)
                - timeout: Max seconds to wait for this step (optional,
                  overrides timeout_per_step and WORKFLOW_STEP_TIMEOUT)
            timeout_per_step: Max seconds to wait for each step (optional;
                default comes from config/env WORKFLOW_STEP_TIMEOUT, else 300)

        Returns:
            List of step results in ORIGINAL STEP ORDER (index i corresponds
            to steps[i], regardless of execution/completion order). Every
            result dict carries a ``step_id`` key identifying its step.

        Raises:
            RuntimeError: If mesh not started or not in autonomous mode
            ValueError: If workflow specification is invalid

        Example:
            results = await mesh.workflow("data-pipeline", [
                {
                    "agent": "scraper",
                    "task": "Scrape example.com for product data"
                },
                {
                    "agent": "processor",
                    "task": "Clean and normalize product data",
                    "depends_on": [0]
                },
                {
                    "agent": "storage",
                    "task": "Save to database",
                    "depends_on": [1]
                }
            ])

        """
        if not self._started:
            raise RuntimeError("Mesh not started. Call await mesh.start() first.")

        if not self._workflow_engine:
            raise RuntimeError(
                "Workflow engine not available. This usually means WorkflowEngine "
                "failed to start — check startup logs for the root cause."
            )

        self._logger.info("Executing workflow: %s (%d steps)", workflow_id, len(steps))
        from jarviscore.core.envelope import caller_view

        from jarviscore.auth.principal import act_for

        # Steps run in this process, in tasks that inherit whom the work is for.
        with act_for(on_behalf_of):
            results = await self._workflow_engine.execute(
                workflow_id, steps, timeout_per_step=timeout_per_step
            )
        return [caller_view(item) for item in results] if isinstance(results, list) else results

    async def execute_goal(
        self,
        goal: str,
        *,
        workflow_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        plan_template: Optional[Dict[str, Any]] = None,
        on_behalf_of: Any = None,
    ) -> Dict[str, Any]:
        """Compile one source goal (or publish a validated template) and observe peer claims.

        ``on_behalf_of`` (an ``OnBehalfOf``, ``Person`` or person key) is whom every
        step works for and what they delegated; see ``submit_goal``.
        """
        identity = await self.submit_goal(
            goal, workflow_id=workflow_id, context=context, timeout=timeout,
            plan_template=plan_template, on_behalf_of=on_behalf_of,
        )
        self._driving[identity] = self._driving.get(identity, 0) + 1
        try:
            definition = self._redis_store.get_workflow_definition(identity)
            if definition is None:
                definition = await self._wait_for_workflow_definition(identity, timeout)
            if definition is None:
                planning = self._redis_store.get_workflow_planning_status(identity) or {}
                if planning.get("status") == "failed":
                    # A finished planning failure is the goal's outcome, not an interruption.
                    return {
                        "workflow_id": identity,
                        "status": "failed",
                        "failure_stage": "planning",
                        "error": planning.get("error") or "Mesh planning failed",
                        "obligation_status": "blocked",
                        "response_status": "failed",
                        "goal": goal,
                        "obligations": [],
                        "revision": 0,
                        "result_summary": "",
                        "steps": [],
                        "output": None,
                        "evidence": [],
                        "waiting": None,
                    }
                raise RuntimeError(f"Workflow {identity!r} was not published before timeout")
            return await self._wait_for_workflow_terminal(identity, definition, timeout)
        except asyncio.CancelledError:
            self._redis_store.cancel_workflow(
                identity, reason="Goal execution was cancelled by its caller"
            )
            raise
        finally:
            remaining = self._driving.get(identity, 1) - 1
            if remaining > 0:
                self._driving[identity] = remaining
            else:
                self._driving.pop(identity, None)

    def drain(self) -> None:
        """Stop taking new work while this node's own goals finish.

        After draining, this node starts no new goal and claims no step or
        capability need outside the workflows its execute_goal calls are still
        waiting on, so an application can await those calls before ``stop()``
        without picking up other nodes' work meanwhile.
        """
        self._draining = True
        self._wake_workers()

    def _takes_work_for(self, workflow_id: str) -> bool:
        return not self._draining or workflow_id in self._driving

    async def submit_goal(
        self,
        goal: str,
        *,
        workflow_id: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        plan_template: Optional[Dict[str, Any]] = None,
        on_behalf_of: Any = None,
    ) -> str:
        """Register a goal for the mesh planner and return without waiting.

        ``on_behalf_of`` is registered with the goal, so every step and peer on any
        node works for that person, with their credentials, within their mandate.

        A valid ``plan_template`` is published as the DAG without a planning
        call; an invalid one is recorded and the goal is planned instead. The
        same workflow id with the same goal and context is registered once, so
        a retried submission never starts the work twice.
        """
        if not self._started:
            raise RuntimeError("Mesh not started. Call await mesh.start() first.")
        if self._draining:
            raise RuntimeError("Mesh is draining and takes no new goals.")
        if self._redis_store is None:
            raise RuntimeError("Mesh goal execution requires Redis for a shared durable DAG.")
        source = (goal or "").strip()
        if not source:
            raise ValueError("A mesh goal cannot be empty.")
        context = _with_principal(context, on_behalf_of)
        identity = workflow_id or f"wf-{uuid4().hex[:12]}"
        public_context = neutral_context(context)
        public_context = await self._prepare_workspace_source(
            identity, public_context, goal=source
        )
        budget_options = dict(self.config.get("execution_budget") or {})
        if timeout is not None:
            budget_options.setdefault("max_seconds", timeout)
        budget = ExecutionBudget.from_record(budget_options)
        definition = self._redis_store.get_workflow_definition(identity)
        if definition is not None:
            existing_goal = self._redis_store.get_workflow_goal(identity)
            expected_goal = {
                "workflow_id": identity,
                "goal": source,
                "context": public_context,
                "budget": budget.to_record(),
            }
            legacy_published = (
                existing_goal is None
                and plan_template is None
                and definition.get("goal") == source
            )
            if not legacy_published and existing_goal != expected_goal:
                raise ValueError(
                    f"Workflow {identity!r} is already bound to another goal"
                )
        else:
            template_error = None
            if plan_template is not None:
                from jarviscore.planning.mesh_planner import MeshPlanError, MeshPlanner

                planner = MeshPlanner(
                    None,
                    capabilities=self._mesh_capability_catalog(),
                    response_capability=self.config.get("mesh_response_capability"),
                    planning_brief=self.config.get("mesh_planning_brief"),
                )
                try:
                    plan = planner.validate_template(source, plan_template)
                except MeshPlanError as error:
                    template_error = f"{type(error).__name__}: {error}"
                else:
                    self._redis_store.register_planned_workflow(
                        identity,
                        source,
                        context=public_context,
                        budget=budget.to_record(),
                        obligations=[item.to_dict() for item in plan.obligations],
                        steps=[step.to_dict() for step in plan.steps],
                        revision=plan.revision,
                    )
            if plan_template is None or template_error is not None:
                self._redis_store.register_workflow_goal(
                    identity, source, public_context, budget=budget.to_record()
                )
                if template_error is not None:
                    self._redis_store.append_ledger_entry(identity, {
                        "event": "plan_template_rejected",
                        "error": template_error,
                        "timestamp": time.time(),
                    })
            self._wake_workers(identity)
        return identity

    def _wake_workers(self, workflow_id: Optional[str] = None) -> None:
        """Wake every loop on this node waiting for workflow state, and that workflow's waiter."""
        self._activity_generation += 1
        event, self._activity = self._activity, asyncio.Event()
        event.set()
        if workflow_id is not None:
            waiter = self._workflow_activity.pop(workflow_id, None)
            if waiter is not None:
                waiter.set()

    def _workflow_mark(self, workflow_id: str) -> asyncio.Event:
        """The event set by this workflow's next state change on this node."""
        return self._workflow_activity.setdefault(workflow_id, asyncio.Event())

    async def _idle_for(self, seconds: float, mark: asyncio.Event) -> None:
        """Wait up to ``seconds`` for the workflow behind ``mark`` to change."""
        try:
            await asyncio.wait_for(mark.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _release_dependents(self, workflow_id: str, step_id: str) -> None:
        """Requeue steps blocked on ``step_id`` the moment it commits.

        Left to the next worker scan, a waiter woken by the commit can see every step
        terminal (done or blocked) and close the workflow before the dependents run.
        """
        for dependent_id in self._redis_store.get_all_step_ids(workflow_id):
            dependent = self._redis_store.get_step_definition(workflow_id, dependent_id) or {}
            if dependent.get("status") == "blocked" and step_id in (
                dependent.get("depends_on") or []
            ):
                self._redis_store.requeue_blocked_step(workflow_id, dependent_id)

    async def _idle(self, seconds: float, mark: int) -> None:
        """Wait up to ``seconds``, returning early once this node changes workflow state.

        ``mark`` is the generation read before the caller's scan, so a change made
        while it scanned is not slept through.
        """
        if self._activity_generation != mark:
            return
        try:
            await asyncio.wait_for(self._activity.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    @property
    def schedules(self):
        """The durable book of schedules and event triggers for this mesh."""
        if self._redis_store is None:
            raise RuntimeError("Schedules require Redis so they outlive this process.")
        from jarviscore.orchestration.schedules import ScheduleBook

        return ScheduleBook(self._redis_store._redis)

    def schedule_goal(
        self,
        goal: str,
        *,
        at: Optional[float] = None,
        every_seconds: Optional[float] = None,
        event: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        schedule_id: Optional[str] = None,
    ) -> str:
        """Start ``goal`` at a moment, on an interval, or whenever ``event`` is emitted."""
        return self.schedules.add(
            {"kind": "goal", "goal": goal, "context": dict(context or {})},
            at=at, every_seconds=every_seconds, event=event, schedule_id=schedule_id,
        )

    def schedule_wake(
        self,
        workflow_id: str,
        step_id: str,
        *,
        at: Optional[float] = None,
        event: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        schedule_id: Optional[str] = None,
    ) -> str:
        """Resume a waiting step at a moment or when ``event`` is emitted."""
        return self.schedules.add(
            {
                "kind": "wake",
                "workflow_id": workflow_id,
                "step_id": step_id,
                "context": dict(context or {}),
            },
            at=at, event=event, schedule_id=schedule_id,
        )

    def cancel_schedule(self, schedule_id: str) -> bool:
        return self.schedules.cancel(schedule_id)

    async def emit_event(
        self,
        event: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        event_id: Optional[str] = None,
    ) -> List[str]:
        """Fire every trigger listening for ``event``; returns the workflows touched.

        Give the event the id its source already has (a message id, a webhook
        delivery id) and a redelivered event starts nothing new.
        """
        identity = event_id or uuid4().hex
        touched = []
        for firing in self.schedules.for_event(event, identity, payload):
            workflow_id = await self._fire_schedule(firing)
            if workflow_id:
                touched.append(workflow_id)
        return touched

    async def _fire_schedule(self, firing) -> Optional[str]:
        context = {
            **firing.context,
            "schedule": {"schedule_id": firing.schedule_id, "occurrence": firing.occurrence},
        }
        try:
            if firing.action["kind"] == "wake":
                self._redis_store.resume_workflow_step(
                    firing.action["workflow_id"], firing.action["step_id"], context=context
                )
            else:
                await self.submit_goal(
                    firing.action["goal"], workflow_id=firing.workflow_id, context=context
                )
        except (KeyError, ValueError) as exc:
            # A step that already moved on, or a goal id already bound: the
            # occurrence has nothing left to do.
            self._logger.info(
                "Schedule %s occurrence %s did nothing: %s",
                firing.schedule_id, firing.occurrence, exc,
            )
            return None
        self._logger.info(
            "Schedule %s fired occurrence %s -> %s",
            firing.schedule_id, firing.occurrence, firing.workflow_id,
        )
        return firing.workflow_id

    async def _run_scheduler(self) -> None:
        interval = float(self.config.get("schedule_poll_seconds", 5.0))
        while not self._stopping:
            try:
                for firing in self.schedules.claim_due():
                    await self._fire_schedule(firing)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning("Scheduler pass failed: %s", exc)
            await asyncio.sleep(interval)

    async def _prepare_workspace_source(
        self,
        workflow_id: str,
        context: Dict[str, Any],
        *,
        goal: str = "",
    ) -> Dict[str, Any]:
        """Resolve an explicit source contract into a durable blob snapshot."""
        context = dict(context)
        context.pop("source_snapshot", None)
        context.pop("workspace_binding", None)
        nested_source = context.get("source_context")
        source_data = context.get("workspace_source")
        if source_data is None and isinstance(nested_source, dict):
            source_data = nested_source.get("workspace_source")
        if not isinstance(source_data, dict):
            if self.config.get("workspace_required"):
                source_data = await self._resolve_workspace_source(goal, context)
            else:
                return context
        if not isinstance(source_data, dict):
            raise RuntimeError("This Mesh requires workspace_source before planning")
        from jarviscore.execution.workspace import cleanup_stale_bindings
        cleanup_stale_bindings()
        if self._blob_storage is None:
            raise RuntimeError("workspace_source requires BlobStorage")
        from jarviscore.execution.sources import (
            GitHubRepositorySource,
            SnapshotLimits,
            capture_source,
        )
        from jarviscore.execution.workspace import BlobSnapshotStore, SourceRef
        from jarviscore.nexus.call_proxy import NexusCallProxy

        source = SourceRef(
            provider=str(source_data.get("provider") or ""),
            locator=str(source_data.get("locator") or ""),
            revision=str(source_data.get("revision") or ""),
        )
        adapters = dict(self.config.get("workspace_source_adapters") or {})
        adapter = adapters.get(source.provider)
        store = BlobSnapshotStore(self._blob_storage)
        if adapter is None and source.provider == "github":
            if self._auth_manager is None:
                raise RuntimeError("GitHub workspace source requires Nexus authentication")
            handle = await self._auth_manager.discover("github")
            if handle is None:
                raise RuntimeError("GitHub workspace source requires an active Nexus connection")
            proxy = NexusCallProxy(self._auth_manager)
            limits = SnapshotLimits(
                **dict(self.config.get("workspace_snapshot_limits") or {})
            )
            adapter = GitHubRepositorySource(
                proxy.make_nexus_call_fn(proxy, handle, {
                    "atom": "workspace.github_source", "effect": "read", "code_origin": "runtime",
                }),
                store,
                limits=limits,
            )
        if adapter is None:
            raise ValueError(f"No workspace source adapter for {source.provider!r}")
        snapshot = await capture_source(adapter, store, source)
        prepared = dict(context)
        prepared["workspace_source"] = {
            "provider": source.provider,
            "locator": source.locator,
            "revision": source.revision,
        }
        if isinstance(nested_source, dict) and "workspace_source" in nested_source:
            prepared["source_context"] = {
                **nested_source,
                "workspace_source": dict(prepared["workspace_source"]),
            }
        prepared["source_snapshot"] = {
            "snapshot_id": snapshot.snapshot_id,
            "provider": snapshot.source.provider,
            "locator": snapshot.source.locator,
            "requested_revision": snapshot.source.revision,
            "resolved_revision": snapshot.resolved_revision,
            "manifest_blob_path": snapshot.manifest_blob_path,
            "file_count": len(snapshot.entries),
            "total_bytes": sum(entry.size for entry in snapshot.entries),
            "allowed_commands": [
                str(command)
                for command in self.config.get("workspace_allowed_commands") or []
                if str(command)
            ],
            "storage_scope": (
                "shared"
                if (
                    getattr(self, "_storage_backend", None)
                    or getattr(self._settings, "storage_backend", "local")
                ) != "local"
                else "node"
            ),
            "materializer_node_id": self._node_id,
        }
        self._logger.info(
            "Prepared source snapshot for %s: provider=%s locator=%s revision=%s files=%d",
            workflow_id,
            snapshot.source.provider,
            snapshot.source.locator,
            snapshot.resolved_revision,
            len(snapshot.entries),
        )
        return prepared

    async def _resolve_workspace_source(
        self, goal: str, context: Dict[str, Any]
    ) -> Dict[str, str]:
        """Resolve explicit source identity from intent without granting authority."""
        from jarviscore.execution.sources import SourceContractError
        from jarviscore.execution.workspace import SourceRef

        adapters = dict(self.config.get("workspace_source_adapters") or {})
        catalog = {
            str(provider): dict(details) if isinstance(details, dict) else {}
            for provider, details in dict(
                self.config.get("workspace_source_catalog") or {}
            ).items()
            if str(provider)
        }
        for provider in adapters:
            catalog.setdefault(str(provider), {})
        if self.config.get("nexus_enabled") or self._auth_manager is not None:
            catalog.setdefault("github", {
                "description": (
                    "A GitHub repository. locator is owner/repository; revision is "
                    "an optional branch, tag, or commit."
                ),
            })
        if not catalog:
            raise SourceContractError(
                "This Mesh requires a workspace but has no trusted source adapters"
            )

        resolver = self.config.get("workspace_source_resolver")
        if resolver is not None:
            resolved = resolver(goal, dict(context))
            if hasattr(resolved, "__await__"):
                resolved = await resolved
        else:
            prompt = {
                "goal": str(goal or ""),
                "available_sources": [
                    {
                        "provider": provider,
                        "description": str(details.get("description") or provider),
                    }
                    for provider, details in sorted(catalog.items())
                ],
                "output_schema": {
                    "provider": "one available provider or empty string",
                    "locator": "explicit source locator or empty string",
                    "revision": "explicit revision or empty string",
                },
            }
            messages = [
                {
                    "role": "system",
                    "content": (
                        "Resolve only the source identity explicitly named in the goal. "
                        "Do not infer a repository, account, path, revision, credential, "
                        "or execution policy. Select only an available provider. Return "
                        "exactly one JSON object matching output_schema."
                    ),
                },
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ]
            llm = self._planning_llm()
            try:
                response = await llm.generate(
                    messages=messages,
                    response_format={"type": "json_object"},
                    temperature=0.0,
                    max_tokens=500,
                )
            except TypeError:
                response = await llm.generate(
                    messages=messages,
                    temperature=0.0,
                    max_tokens=500,
                )
            raw = response.get("content", "") if isinstance(response, dict) else response
            text = str(raw or "").strip()
            if text.startswith("```"):
                text = "\n".join(
                    line for line in text.splitlines()
                    if not line.strip().startswith("```")
                ).strip()
            try:
                resolved = json.loads(text)
            except (json.JSONDecodeError, TypeError) as exc:
                raise SourceContractError(
                    "Workspace source resolution did not return valid JSON"
                ) from exc

        if isinstance(resolved, SourceRef):
            resolved = asdict(resolved)
        if not isinstance(resolved, dict):
            raise SourceContractError(
                "Workspace source resolver must return SourceRef or a source object"
            )
        source = {
            "provider": str(resolved.get("provider") or "").strip(),
            "locator": str(resolved.get("locator") or "").strip(),
            "revision": str(resolved.get("revision") or "").strip(),
        }
        if source["provider"] not in catalog:
            raise SourceContractError(
                "Workspace source resolver selected an unavailable provider"
            )
        if not source["locator"]:
            raise SourceContractError(
                "The goal must explicitly identify a workspace source"
            )
        return source

    def _planning_llm(self):
        for agent in self.agents:
            llm = getattr(agent, "llm", None)
            if llm is not None:
                return llm
        raise RuntimeError(
            "No local planning model is available. Add a started AutoAgent or "
            "configure a node that can compile mesh goals."
        )

    def _has_planning_llm(self) -> bool:
        return any(getattr(agent, "llm", None) is not None for agent in self.agents)

    async def _run_mesh_planner_worker(self) -> None:
        interval = float(self.config.get("distributed_poll_interval", 2.0))
        lease_seconds = int(self.config.get("mesh_planning_lease_seconds", 300))
        from jarviscore.planning.mesh_planner import MeshPlanner

        while self._started and not self._stopping:
            mark = self._activity_generation
            try:
                for workflow_id in self._redis_store.get_pending_workflow_goals():
                    if self._redis_store.get_workflow_definition(workflow_id) is not None:
                        continue
                    waiting = self._redis_store.get_workflow_planning_status(workflow_id) or {}
                    if float(waiting.get("not_before") or 0) > time.time():
                        continue  # Waiting out a model provider outage.
                    if not self._redis_store.claim_workflow_planning(
                        workflow_id, self._node_id, lease_seconds
                    ):
                        continue
                    try:
                        self._redis_store.save_workflow_planning_status(
                            workflow_id, "planning", planner_id=self._node_id
                        )
                        source = self._redis_store.get_workflow_goal(workflow_id)
                        if source is None:
                            raise LookupError(
                                "The goal's source record expired before any node planned it"
                            )
                        planner = MeshPlanner(
                            self._planning_llm(),
                            capabilities=self._mesh_capability_catalog(),
                            response_capability=self.config.get(
                                "mesh_response_capability"
                            ),
                            planning_brief=self._planning_brief(source.get("context")),
                        )
                        # Planning is model use for the person the goal is for, too.
                        with act_for(self._acting_for(source), self._mandate(source), self._scopes(source)), spending_scope(self._redis_store), \
                                workflow_budget_scope(
                            self._redis_store,
                            workflow_id,
                            epoch_id=f"planning:{self._node_id}",
                        ):
                            plan = await planner.plan(
                                str(source.get("goal") or ""),
                                context=source.get("context") or {},
                            )
                        self._redis_store.append_ledger_entry(workflow_id, {
                            "event": "planner_calls", "purpose": "plan",
                            "calls": planner.calls,
                        })
                        self._redis_store.publish_workflow(
                            workflow_id,
                            goal=plan.goal,
                            context=source.get("context") or {},
                            budget=source.get("budget") or {},
                            obligations=[item.to_dict() for item in plan.obligations],
                            steps=[step.to_dict() for step in plan.steps],
                            revision=plan.revision,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if is_provider_outage(exc):
                            # Nothing is wrong with the goal: plan it when the provider is back.
                            prior = self._redis_store.get_workflow_planning_status(
                                workflow_id) or {}
                            outages = int(prior.get("provider_outages") or 0) + 1
                            self._redis_store.save_workflow_planning_status(
                                workflow_id,
                                "waiting_for_provider",
                                planner_id=self._node_id,
                                error=f"{type(exc).__name__}: {exc}",
                                not_before=time.time() + min(900.0, 60.0 * 2 ** (outages - 1)),
                                provider_outages=outages,
                            )
                        else:
                            self._redis_store.save_workflow_planning_status(
                                workflow_id,
                                "failed",
                                planner_id=self._node_id,
                                error=f"{type(exc).__name__}: {exc}",
                            )
                    finally:
                        self._redis_store.release_workflow_planning(
                            workflow_id, self._node_id
                        )
                        self._wake_workers(workflow_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning("[MeshPlanner] Planning attempt failed: %s", exc)
            await self._idle(interval, mark)

    def _planning_brief(self, context: Any) -> str:
        """The deployment's planning brief, and how this goal's source takes work back."""
        method = (context or {}).get("work_method") if isinstance(context, dict) else None
        return "\n\n".join(
            str(part).strip() for part in (self.config.get("mesh_planning_brief"), method)
            if part and str(part).strip()
        )

    def _mesh_capability_catalog(self) -> Dict[str, Any]:
        catalog: Dict[str, Any] = {}
        for agent in self.agents:
            if not getattr(agent, "mesh_worker", True):
                continue
            role_description = str(
                getattr(agent, "description", "") or agent.role
            )
            capability_descriptions = (
                getattr(agent, "capability_descriptions", {}) or {}
            )
            contracts = getattr(agent, "capability_contracts", {}) or {}
            for capability in agent.capabilities:
                description = str(
                    capability_descriptions.get(capability) or role_description
                )
                authority = contracts.get(capability)
                if isinstance(authority, dict):
                    catalog.setdefault(capability, {
                        "description": description,
                        "effects": list(authority.get("effects") or []),
                        "systems": list(authority.get("systems") or []),
                        "produces": str(authority.get("produces") or ""),
                        "artifact_types": list(authority.get("artifact_types") or []),
                        "requires_artifact_types": list(
                            authority.get("requires_artifact_types") or []
                        ),
                    })
                else:
                    catalog.setdefault(capability, description)
        coordinator = self._p2p_coordinator
        for info in getattr(coordinator, "_remote_agent_registry", {}).values():
            description = str(info.get("description") or info.get("role") or "Remote peer")
            contracts = info.get("capability_contracts") or {}
            for capability in info.get("capabilities") or []:
                authority = contracts.get(str(capability))
                if isinstance(authority, dict):
                    catalog.setdefault(str(capability), {
                        "description": description,
                        "effects": list(authority.get("effects") or []),
                        "systems": list(authority.get("systems") or []),
                        "produces": str(authority.get("produces") or ""),
                        "artifact_types": list(authority.get("artifact_types") or []),
                        "requires_artifact_types": list(
                            authority.get("requires_artifact_types") or []
                        ),
                    })
                else:
                    catalog.setdefault(str(capability), description)
        return catalog

    async def _wait_for_workflow_definition(
        self, workflow_id: str, timeout: Optional[float]
    ) -> Optional[Dict[str, Any]]:
        deadline = (
            asyncio.get_running_loop().time() + timeout
            if timeout is not None else None
        )
        interval = float(self.config.get("distributed_poll_interval", 2.0))
        while deadline is None or asyncio.get_running_loop().time() < deadline:
            mark = self._workflow_mark(workflow_id)
            planning = self._redis_store.get_workflow_planning_status(workflow_id)
            if planning and planning.get("status") == "failed":
                return None
            definition = self._redis_store.get_workflow_definition(workflow_id)
            if definition is not None:
                return definition
            await self._idle_for(interval, mark)
        return None

    async def _wait_for_workflow_terminal(
        self,
        workflow_id: str,
        definition: Dict[str, Any],
        timeout: Optional[float],
    ) -> Dict[str, Any]:
        deadline = (
            asyncio.get_running_loop().time() + timeout
            if timeout is not None else None
        )
        interval = float(self.config.get("distributed_poll_interval", 2.0))
        while deadline is None or asyncio.get_running_loop().time() < deadline:
            mark = self._workflow_mark(workflow_id)
            latest = self._redis_store.get_workflow_definition(workflow_id)
            if latest is not None:
                definition = latest
            step_ids = [str(step["id"]) for step in definition.get("steps", [])]
            records = [self._redis_store.get_step_definition(workflow_id, step_id) or {}
                       for step_id in step_ids]
            revision = int(definition.get("revision", 1))
            current_records = [
                record for record in records
                if int(record.get("plan_revision", 1)) == revision
            ] or records
            current_step_ids = {
                str(record.get("id")) for record in current_records if record.get("id")
            }
            current_statuses = [record.get("status") for record in current_records]
            terminal_statuses = {
                "completed", "failed", "waiting", "blocked", "cancelled",
                "superseded",
            }
            all_current_terminal = bool(current_statuses) and all(
                status in terminal_statuses for status in current_statuses
            )
            domain_records = [
                record for record in current_records
                if record.get("effect") != "final_response"
            ]
            domain_terminal = bool(domain_records) and all(
                record.get("status") in terminal_statuses for record in domain_records
            )
            if all_current_terminal or domain_terminal:
                steps = []
                dependency_ids = {
                    str(dependency)
                    for step in definition.get("steps", [])
                    for dependency in step.get("depends_on", [])
                }
                terminal_summaries = []
                for step_id, record in zip(step_ids, records, strict=True):
                    saved = self._redis_store.get_step_output(workflow_id, step_id)
                    envelope = saved.get("output") if saved else None
                    steps.append({**record, "output": envelope})
                    if (
                        step_id in current_step_ids
                        and step_id not in dependency_ids
                        and record.get("status") == "completed"
                        and isinstance(envelope, dict)
                        and isinstance(envelope.get("result_summary"), str)
                        and envelope["result_summary"].strip()
                    ):
                        terminal_summaries.append(envelope["result_summary"].strip())
                obligation_projection = self._redis_store.get_obligation_projection(
                    workflow_id
                )
                semantic_gaps = [
                    obligation for obligation in obligation_projection.values()
                    if obligation.get("state") == "unresolved"
                    and obligation.get("attempt_interpretations")
                ]
                settlement = self._redis_store.get_workflow_reconciliation_settlement(
                    workflow_id, revision
                )
                # A step waiting on the person has not failed to deliver: the
                # workflow is paused for their answer. Reconciling or replanning
                # now would supersede the very action they are being asked about.
                paused_for_person = "waiting" in current_statuses
                if (
                    not semantic_gaps and revision > 1 and settlement is None
                    and not paused_for_person
                ):
                    unresolved = sorted(
                        str(obligation_id)
                        for obligation_id, item in obligation_projection.items()
                        if item.get("state") != "satisfied"
                    )
                    settlement = {
                        "event": "semantic_reconciliation_settled",
                        "revision": revision,
                        "obligation_status": "blocked" if unresolved else "satisfied",
                        "reason": (
                            "The amended workflow left obligations "
                            f"{', '.join(unresolved)} unresolved."
                            if unresolved
                            else "The amended workflow satisfied the outstanding obligations."
                        ),
                    }
                    self._redis_store.save_workflow_reconciliation_settlement(
                        workflow_id, revision, settlement
                    )
                if (
                    semantic_gaps and settlement is None and not paused_for_person
                    and self._has_planning_llm()
                ):
                    max_revisions = max(
                        1, int(self.config.get("mesh_max_reconciliation_revisions", 3))
                    )
                    if revision < max_revisions:
                        from jarviscore.planning.mesh_planner import MeshPlanner

                        lease_seconds = int(self.config.get(
                            "mesh_planning_lease_seconds", 300
                        ))
                        if not self._redis_store.claim_workflow_reconciliation(
                            workflow_id, revision, self._node_id, lease_seconds
                        ):
                            await asyncio.sleep(interval)
                            continue
                        try:
                            settlement = (
                                self._redis_store.get_workflow_reconciliation_settlement(
                                    workflow_id, revision
                                )
                            )
                            if settlement is not None:
                                continue
                            planner = MeshPlanner(
                                self._planning_llm(),
                                capabilities=self._mesh_capability_catalog(),
                                response_capability=self.config.get(
                                    "mesh_response_capability"
                                ),
                                planning_brief=self._planning_brief(
                                    definition.get("context")
                                ),
                            )
                            with workflow_budget_scope(
                                self._redis_store,
                                workflow_id,
                                epoch_id=f"reconciliation:{revision}:{self._node_id}",
                            ):
                                decision = await planner.reconciliation_decision(
                                    str(definition.get("goal") or ""),
                                    obligations=semantic_gaps,
                                    current_steps=steps,
                                    revision=revision,
                                    reconciliation_history=(
                                        self._redis_store
                                        .get_workflow_reconciliation_history(workflow_id)
                                    ),
                                )
                            self._redis_store.append_ledger_entry(workflow_id, {
                                "event": "semantic_reconciliation_requested",
                                "revision": revision,
                                "decision": decision["decision"],
                                "reason": decision["reason"],
                                "target_obligation_ids": sorted(
                                    str(item.get("id") or "")
                                    for item in semantic_gaps
                                    if item.get("id")
                                ),
                                "planner_calls": planner.calls,
                            })
                            if decision["decision"] == "amend":
                                remaining = (
                                    None if deadline is None else max(
                                        0.0, deadline - asyncio.get_running_loop().time()
                                    )
                                )
                                try:
                                    return await self.replan_goal(
                                        workflow_id,
                                        reason=decision["reason"],
                                        context={
                                            "semantic_reconciliation": {
                                                "revision": revision,
                                                "obligations": semantic_gaps,
                                                "history": (
                                                    self._redis_store
                                                    .get_workflow_reconciliation_history(
                                                        workflow_id
                                                    )
                                                ),
                                            },
                                        },
                                        timeout=remaining,
                                    )
                                except Exception:
                                    planning = (
                                        self._redis_store.get_workflow_planning_status(
                                            workflow_id
                                        ) or {}
                                    )
                                    if planning.get("status") != "failed":
                                        raise
                                    # A finished planning failure settles this revision;
                                    # the work already done still answers the goal.
                                    decision = {
                                        **decision,
                                        "reason": (
                                            "The amendment could not be planned: "
                                            f"{planning.get('error') or 'planning failed'}"
                                        ),
                                    }
                            settlement = {
                                "event": "semantic_reconciliation_settled",
                                "revision": revision,
                                "obligation_status": "blocked",
                                "reason": decision["reason"],
                            }
                            self._redis_store.save_workflow_reconciliation_settlement(
                                workflow_id, revision, settlement
                            )
                        finally:
                            self._redis_store.release_workflow_reconciliation(
                                workflow_id, revision, self._node_id
                            )
                    else:
                        settlement = {
                            "event": "semantic_reconciliation_settled",
                            "revision": revision,
                            "obligation_status": "blocked",
                            "reason": "The bounded reconciliation revision limit was reached.",
                        }
                        self._redis_store.save_workflow_reconciliation_settlement(
                            workflow_id, revision, settlement
                        )
                if not all_current_terminal and not paused_for_person:
                    await self._idle_for(interval, mark)
                    continue
                overall = (
                    "cancelled" if "cancelled" in current_statuses
                    else "waiting" if "waiting" in current_statuses
                    else "failed" if "failed" in current_statuses
                    else "completed"
                )
                obligation_states = [
                    item.get("state") for item in obligation_projection.values()
                ]
                obligation_status = (
                    "satisfied"
                    if obligation_states and all(
                        state == "satisfied" for state in obligation_states
                    )
                    else "incomplete" if "pending" in obligation_states
                    else "blocked" if obligation_states
                    else "satisfied" if overall == "completed"
                    else "incomplete"
                )
                response_records = [
                    record for record in current_records
                    if record.get("effect") == "final_response"
                ]
                response_status = "not_required"
                if response_records:
                    response_state = str(response_records[-1].get("status") or "")
                    response_status = {
                        "completed": "completed",
                        "waiting": "waiting",
                    }.get(response_state, "waiting" if paused_for_person else "failed")
                if overall != "waiting":
                    self._redis_store.unregister_active_workflow(workflow_id)
                self._workflow_activity.pop(workflow_id, None)
                return self._goal_result({
                    "workflow_id": workflow_id,
                    "status": overall,
                    "obligation_status": obligation_status,
                    "response_status": response_status,
                    "goal": definition.get("goal", ""),
                    "obligations": definition.get("obligations", []),
                    "revision": definition.get("revision", 0),
                    "result_summary": (
                        terminal_summaries[0] if len(terminal_summaries) == 1 else ""
                    ),
                    "steps": steps,
                }, current_step_ids, dependency_ids)
            await self._idle_for(interval, mark)
        self._workflow_activity.pop(workflow_id, None)
        raise TimeoutError(f"Workflow {workflow_id!r} did not finish within {timeout}s")

    @staticmethod
    def _goal_result(result: Dict[str, Any], current: set, dependencies: set) -> Dict[str, Any]:
        """Add what a caller reads from a goal, as run_task and workflow return it.

        ``output`` is what the goal delivered: the completed final step of the
        current plan (its response step, or its only terminal step).
        ``evidence`` collects every current step's tool observations.
        ``waiting`` names the step paused for a person, with why.
        """
        from jarviscore.core.envelope import caller_view

        steps = [step for step in result["steps"] if str(step.get("id")) in current]
        evidence: List[Dict[str, Any]] = []
        seen: set = set()
        for step in steps:
            for item in caller_view(step.get("output") or {}).get("evidence") or []:
                marker = item.get("tool_receipt_id") or id(item)
                if marker not in seen:
                    seen.add(marker)
                    evidence.append({**item, "step_id": step.get("id")})
        delivered = [
            step for step in steps
            if step.get("status") == "completed" and str(step.get("id")) not in dependencies
            and isinstance(step.get("output"), dict)
        ]
        final = next((step for step in delivered if step.get("effect") == "final_response"), None)
        if final is None and len(delivered) == 1:
            final = delivered[0]
        envelope = caller_view(final["output"]) if final else {}
        output = envelope.get("output", envelope.get("payload")) if isinstance(envelope, dict) else None
        if final and not result.get("result_summary") and isinstance(envelope, dict):
            result["result_summary"] = str(envelope.get("result_summary") or "")
        waiting = next((step for step in steps if step.get("status") == "waiting"), None)
        if result.get("status") == "failed" and not result.get("error"):
            # Why it failed, in the failing step's own words, not only in steps.
            stopped = next((step for step in steps if step.get("status") == "failed"), None) \
                or next((step for step in steps if step.get("status") == "blocked"), None)
            saved = (stopped or {}).get("output") or {}
            reason = saved.get("error") or saved.get("result_summary") or (stopped or {}).get("error")
            if reason:
                result["error"] = str(reason)
        result.update({
            "output": output,
            "evidence": evidence,
            "waiting": {
                "step_id": waiting.get("id"),
                "reason": str((waiting.get("output") or {}).get("result_summary")
                              or (waiting.get("output") or {}).get("error") or ""),
                "metadata": (waiting.get("output") or {}).get("yield_metadata") or {},
            } if waiting else None,
        })
        return result

    def cancel_goal(self, workflow_id: str, *, reason: str = "Goal cancelled") -> bool:
        """Durably cancel shared work so no peer can claim or commit it later."""
        if self._redis_store is None:
            raise RuntimeError("Redis-backed Mesh is required to cancel a goal.")
        return self._redis_store.cancel_workflow(workflow_id, reason=reason)

    async def resume_goal(
        self,
        workflow_id: str,
        step_id: str,
        *,
        context: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Resume one waiting DAG step and continue the existing workflow."""
        if not self._started or self._redis_store is None:
            raise RuntimeError("A started Redis-backed Mesh is required to resume a goal.")
        definition = self._redis_store.get_workflow_definition(workflow_id)
        if definition is None:
            raise KeyError(f"Workflow {workflow_id!r} was not found")
        self._redis_store.resume_workflow_step(workflow_id, step_id, context=context)
        return await self._wait_for_workflow_terminal(workflow_id, definition, timeout)

    async def resolve_hitl(
        self,
        workflow_id: str,
        action_id: str,
        *,
        decision: str,
        resolved_by: str = "",
        note: str = "",
        approver=None,
        assertion: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record a person's decision on a waiting action and continue its step.

        Who decided comes from ``assertion`` (an approval assertion signed by your
        backend over this exact action, see ``control.approvals.sign_assertion``),
        else from ``approver`` (a ``control.approvals.Approver`` your code built),
        else from ``resolved_by`` (recorded as unauthenticated). When the deployment
        requires roles, a different person from the requester, or a verified
        approver, an approval that does not meet it raises ``ApprovalRefused``.
        The first decision stands; a later one raises ``ValueError``.
        """
        from jarviscore.contracts.hitl import (
            APPROVED_DECISIONS,
            REJECTED_DECISIONS,
            normalize_hitl_decision,
        )
        from jarviscore.kernel import approval

        if not self._started or self._redis_store is None:
            raise RuntimeError("A started Redis-backed Mesh is required to resolve HITL.")
        normalized = normalize_hitl_decision(decision)
        if normalized not in APPROVED_DECISIONS | REJECTED_DECISIONS:
            raise ValueError("A waiting action is resolved by approving or declining it.")
        step_id = self._redis_store.get_hitl_action_step(workflow_id, action_id)
        if step_id is None:
            raise KeyError(f"Workflow {workflow_id!r} has no action {action_id!r} awaiting a decision")
        approval.record_decision(
            self._redis_store, workflow_id, step_id, action_id, normalized.value,
            resolved_by=resolved_by, note=note, approver=approver, assertion=assertion,
        )
        return await self.resume_goal(workflow_id, step_id, timeout=timeout)

    async def reconcile_hitl(
        self,
        workflow_id: str,
        action_id: str,
        *,
        performed: bool,
        outcome: Optional[Dict[str, Any]] = None,
        resolved_by: str = "",
        note: str = "",
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Settle an approved action whose outcome is unknown (its run stopped while carrying it out).

        Check the provider, then say whether it happened: ``performed=True`` records
        ``outcome`` and the action never runs again; ``performed=False`` lets it run.
        """
        from jarviscore.kernel import approval

        if not self._started or self._redis_store is None:
            raise RuntimeError("A started Redis-backed Mesh is required to reconcile HITL.")
        step_id = self._redis_store.get_hitl_action_step(workflow_id, action_id)
        if step_id is None:
            raise KeyError(f"Workflow {workflow_id!r} has no action {action_id!r}")
        approval.reconcile(
            self._redis_store, workflow_id, step_id, action_id,
            performed=performed, outcome=outcome, resolved_by=resolved_by, note=note,
        )
        return await self.resume_goal(workflow_id, step_id, timeout=timeout)

    async def replan_goal(
        self,
        workflow_id: str,
        *,
        reason: str,
        context: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Resume unfinished current work, or amend a terminal revision."""
        if not self._started or self._redis_store is None:
            raise RuntimeError("A started Redis-backed Mesh is required to replan a goal.")
        definition = self._redis_store.get_workflow_definition(workflow_id)
        if definition is None:
            raise KeyError(f"Workflow {workflow_id!r} was not found")
        revision = int(definition.get("revision", 0))
        current_steps = [
            self._redis_store.get_step_definition(workflow_id, str(step["id"])) or step
            for step in definition.get("steps", [])
            if int(step.get("plan_revision", 1)) == revision
        ]
        resumable = any(
            step.get("status") == "in_progress"
            or (
                step.get("status") in {"pending", "blocked"}
                and not self._redis_store.get_dependency_blockers(
                    workflow_id, str(step.get("id") or "")
                )
                and self._redis_store.are_dependencies_met(
                    workflow_id, str(step.get("id") or "")
                )
            )
            for step in current_steps
        )
        if resumable:
            self._redis_store.register_active_workflow(workflow_id)
            return await self._wait_for_workflow_terminal(
                workflow_id, definition, timeout
            )
        lease_seconds = int(self.config.get("mesh_planning_lease_seconds", 300))
        if not self._redis_store.claim_workflow_planning(
            workflow_id, self._node_id, lease_seconds
        ):
            raise RuntimeError(f"Workflow {workflow_id!r} is already being replanned")

        from jarviscore.planning.mesh_planner import MeshPlanner

        try:
            self._redis_store.save_workflow_planning_status(
                workflow_id, "planning", planner_id=self._node_id
            )
            current_steps = []
            for step in definition.get("steps", []):
                step_id = str(step["id"])
                live = self._redis_store.get_step_definition(workflow_id, step_id) or step
                saved = self._redis_store.get_step_output(workflow_id, step_id)
                current_steps.append({
                    **live,
                    "output": saved.get("output") if saved else None,
                })
            planner = MeshPlanner(
                self._planning_llm(),
                capabilities=self._mesh_capability_catalog(),
                response_capability=self.config.get("mesh_response_capability"),
                planning_brief=self._planning_brief(definition.get("context")),
            )
            with workflow_budget_scope(
                self._redis_store,
                workflow_id,
                epoch_id=f"replan:{revision + 1}:{self._node_id}",
            ):
                projection = self._redis_store.get_obligation_projection(workflow_id)
                target_obligation_ids = {
                    str(obligation_id)
                    for obligation_id, obligation in projection.items()
                    if obligation.get("state") != "satisfied"
                }
                plan = await planner.amend(
                    str(definition.get("goal") or ""),
                    obligations=definition.get("obligations", []),
                    target_obligation_ids=target_obligation_ids,
                    current_steps=current_steps,
                    reason=reason,
                    revision=revision,
                    context={
                        key: value
                        for key, value in (context or {}).items()
                        if not str(key).startswith("_")
                    },
                    obligation_projection=projection,
                )
            self._redis_store.append_ledger_entry(workflow_id, {
                "event": "planner_calls", "purpose": "amend", "calls": planner.calls,
            })
            self._redis_store.amend_workflow(
                workflow_id,
                expected_revision=revision,
                obligations=[item.to_dict() for item in plan.obligations],
                steps=[step.to_dict() for step in plan.steps],
                reason=reason,
            )
            self._redis_store.save_workflow_planning_status(
                workflow_id, "published", planner_id=self._node_id
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._redis_store.save_workflow_planning_status(
                workflow_id,
                "failed",
                planner_id=self._node_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            self._redis_store.release_workflow_planning(workflow_id, self._node_id)
            self._wake_workers(workflow_id)

        amended = self._redis_store.get_workflow_definition(workflow_id)
        return await self._wait_for_workflow_terminal(workflow_id, amended, timeout)

    async def fanout(
        self,
        fanout_id: str,
        *,
        agent: str,
        items: Any,
        task: Any,
        context: Any = None,
        concurrency: int = 5,
        budget: Optional[int] = None,
        on_error: str = "collect",
        timeout: Optional[float] = None,
    ):
        """
        Dynamic fan-out: run one task template over N runtime items with
        bounded concurrency, and aggregate the results explicitly.

        Where workflow() executes a DAG declared upfront, fanout() handles
        the map-shape agent systems hit constantly — scan results, file
        lists, symbol boards — where N is data, not authorship (issue #52).

        Args:
            fanout_id:   Unique id; namespaces every item's step identity so
                         concurrent items cannot cross-contaminate.
            agent:       Role or capability that executes each item.
            items:       Iterable of items — the dynamic N. Order defines
                         result order.
            task:        Task string, or callable ``item -> str``.
            context:     Static dict, or callable ``item -> dict``.
            concurrency: Max items in flight (default 5). Always bounded. Each
                         item also holds one instance of the agent while it
                         runs, so an agent registered without a ``Pool`` runs
                         one item at a time; ``Pool(max=N)`` lets N run at once.
            budget:      Optional cap on items attempted; the remainder is
                         reported in ``result.skipped``, never dropped silently.
            on_error:    "collect" (default) — failures land in ``result.failed``
                         and the rest continue; "fail_fast" — first failure
                         cancels pending items.
            timeout:     Optional per-item timeout in seconds.

        Returns:
            FanoutResult with ``.results`` (item order, each stamped with
            ``item`` and ``step_id``), ``.succeeded``/``.failed`` views,
            ``.skipped``, and explicit reduce helpers ``.aggregate(fn)`` /
            ``.summarize(llm, prompt)``.

        Example:
            result = await mesh.fanout(
                "board-scan",
                agent="analyst",
                items=symbols,
                task=lambda s: f"Deep-read {s} and return a thesis JSON.",
                context=lambda s: {"symbol": s},
                concurrency=5,
                budget=20,
            )
            theses = [r["output"] for r in result.succeeded]
        """
        if not self._started:
            raise RuntimeError("Mesh not started. Call await mesh.start() first.")

        from jarviscore.orchestration.fanout import run_fanout

        self._logger.info("Executing fanout: %s (agent=%s)", fanout_id, agent)
        return await run_fanout(
            fanout_id=fanout_id,
            lease_agent=self._lease_agent,
            agent=agent,
            items=items,
            task=task,
            context=context,
            concurrency=concurrency,
            budget=budget,
            on_error=on_error,
            timeout=timeout,
        )

    async def serve_forever(self):
        """
        Run mesh as a service (distributed mode only).

        Keeps the mesh running indefinitely, processing incoming tasks from
        the P2P network. Handles:
        - Task routing to capable agents
        - Heartbeat/keepalive with P2P network
        - Graceful shutdown on interrupt

        Raises:
            RuntimeError: If mesh not started or not in distributed mode

        Example:
            mesh = Mesh(mode="distributed")
            mesh.add(APIAgent)
            await mesh.start()
            await mesh.serve_forever()  # Blocks until interrupted

        DAY 1: Basic keep-alive loop
        DAY 2: Full P2P integration with task routing
        """
        if not self._started:
            raise RuntimeError("Mesh not started. Call await mesh.start() first.")

        if self.mode != MeshMode.DISTRIBUTED:
            raise RuntimeError(
                f"serve_forever() only available in distributed mode. "
                f"Current mode: {self.mode.value}"
            )

        self._logger.info("Serving requests in distributed mode...")
        self._logger.info("Press Ctrl+C to stop")

        # Run P2P service
        try:
            if self._p2p_coordinator:
                await self._p2p_coordinator.serve()
            else:
                # Fallback if P2P not initialized
                import asyncio
                await asyncio.Event().wait()
        except KeyboardInterrupt:
            self._logger.info("Shutting down...")
            await self.stop()

    async def stop(self):
        """
        Stop mesh and cleanup resources.

        This method:
        1. Requests shutdown for all agents (p2p mode)
        2. Calls teardown() on all agents
        3. Disconnects from P2P network
        4. Saves state and checkpoints
        5. Closes all connections

        Example:
            await mesh.stop()
        """
        if not self._started:
            return

        self._logger.info("Stopping mesh...")
        self._draining = True
        self._stopping = True
        self._wake_workers()

        # Request shutdown for all agents (for p2p mode loops)
        for agent in self.agents:
            agent.request_shutdown()

        await asyncio.gather(*(
            agent.peers.close()
            for agent in self.agents
            if getattr(agent, "peers", None) is not None
        ), return_exceptions=True)

        # Unregister peer clients
        if self._p2p_coordinator:
            for agent in self.agents:
                self._p2p_coordinator.unregister_peer_client(agent.agent_id)

        # Teardown agents
        for agent in self.agents:
            try:
                await agent.teardown()
                self._logger.info(f"Agent teardown complete: {agent.agent_id}")
            except Exception as e:
                self._logger.error(f"Error during agent teardown {agent.agent_id}: {e}")

        # Cleanup P2P coordinator
        if self._p2p_coordinator:
            await self._p2p_coordinator.stop()
            self._logger.info("✓ P2P coordinator stopped")

        # Cleanup workflow engine
        if self._workflow_engine:
            await self._workflow_engine.stop()
            self._logger.info("✓ Workflow engine stopped")

        # Phase 7D: Cleanup auth manager
        if self._auth_manager:
            try:
                await self._auth_manager.close()
            except Exception:
                pass
            self._auth_manager = None
            self._logger.info("✓ AuthenticationManager stopped")

        # Cancel distributed workers and any steps they still own.
        lifecycle_tasks = [*self._distributed_worker_tasks, *self._distributed_step_tasks]
        if self._mesh_planner_task is not None:
            lifecycle_tasks.append(self._mesh_planner_task)
        if self._scheduler_task is not None:
            lifecycle_tasks.append(self._scheduler_task)
        for task in lifecycle_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(
            *lifecycle_tasks,
            return_exceptions=True,
        )
        self._distributed_worker_tasks.clear()
        self._distributed_step_tasks.clear()
        for state in self._pools.values():
            for member in [m for m in state.members if m is not state.base]:
                await self._retire_pool_member(state, member)
        self._mesh_planner_task = None
        self._scheduler_task = None

        if self._decision_client is not None:
            try:
                await self._decision_client.close()
            except Exception as exc:
                self._logger.warning(
                    "TypeSafe decision client shutdown failed (%s)",
                    type(exc).__name__,
                )
            self._decision_client = None

        # Phase 9: Clear infrastructure references
        self._blob_storage = None
        self._settings = None

        self._started = False
        self._logger.info("Mesh stopped successfully")

    # ─────────────────────────────────────────────────────────────────
    # ─────────────────────────────────────────────────────────────────
    # Distributed worker (autonomous step claiming across nodes)
    # ─────────────────────────────────────────────────────────────────

    def _ready_steps(self, agent_id: str, capabilities: set[str]):
        """Pending steps this agent may claim now, recovering expired claims on the way.

        Reads every active graph in one round trip and filters in memory: this runs
        on every wake of every worker, so per-step reads would multiply with load.
        """
        now = time.time()
        for workflow_id, steps in self._redis_store.get_active_workflow_graphs().items():
            if not self._takes_work_for(workflow_id):
                continue
            accessible = None
            for step_id, step_def in steps.items():
                requirement = (
                    step_def.get("capability")
                    or step_def.get("agent")
                    or step_def.get("role")
                )
                if requirement not in capabilities:
                    continue
                status = step_def.get("status")
                if status == "in_progress":
                    if float(step_def.get("claim_expires_at") or 0) > now:
                        continue
                    if not self._redis_store.recover_expired_step_claim(workflow_id, step_id):
                        continue
                    step_def = self._redis_store.get_step_definition(workflow_id, step_id)
                elif status == "blocked":
                    self._redis_store.requeue_blocked_step(workflow_id, step_id)
                    step_def = self._redis_store.get_step_definition(workflow_id, step_id)
                if not step_def or step_def.get("status") != "pending":
                    continue
                resume_agent_id = step_def.get("resume_agent_id")
                if resume_agent_id and resume_agent_id != agent_id:
                    continue
                if accessible is None:
                    accessible = self._node_can_access_workspace(workflow_id)
                if not accessible:
                    break
                blockers = self._redis_store.get_dependency_blockers(
                    workflow_id, step_id
                )
                if blockers:
                    self._redis_store.block_step(
                        workflow_id, step_id, blockers
                    )
                    continue
                if not self._redis_store.are_dependencies_met(workflow_id, step_id):
                    continue
                yield workflow_id, step_id, step_def

    async def _run_pool(self, state: PoolState) -> None:
        """Dispatch an agent's capability needs and ready steps to free members.

        One dispatcher scans per agent: members do not each poll Redis. A member
        is taken only when one is idle or the pool may grow, so the dispatcher never
        waits on work in flight; each piece of work runs as its own task.
        """
        base = state.base
        capabilities = {base.role, *getattr(base, "capabilities", [])}
        lease_seconds = int(self.config.get("distributed_claim_lease_seconds", 60))
        poll = float(self.config.get("distributed_poll_interval", 2.0))
        self._logger.info(
            "[Pool] %s online | min=%d max=%d | capabilities: %s",
            base.agent_id, state.spec.min, state.spec.max, sorted(capabilities),
        )
        while self._started and not self._stopping:
            mark = self._activity_generation
            try:
                while len(state.members) < state.spec.min:
                    state.release(await self._grow_pool(state))
                needs = await asyncio.to_thread(
                    lambda: list(self._open_capability_needs())
                )
                for workflow_id, need in needs:
                    member = await state.try_acquire()
                    if member is None:
                        break
                    claim_id = f"{member.agent_id}:{uuid4().hex}"
                    if not self._redis_store.claim_capability_need(
                        workflow_id, str(need.get("id") or ""), claim_id, capabilities,
                        lease_seconds=lease_seconds,
                    ):
                        state.release(member)
                        continue
                    self._start_pool_work(
                        state, member, f"need '{need.get('id')}'",
                        self._run_capability_need(
                            member, workflow_id, need, claim_id, lease_seconds
                        ),
                    )
                ready = await asyncio.to_thread(
                    lambda: list(self._ready_steps(base.agent_id, capabilities))
                )
                for workflow_id, step_id, step_def in ready:
                    member = await state.try_acquire()
                    if member is None:
                        break
                    claim_id = f"{member.agent_id}:{uuid4().hex}"
                    if not self._redis_store.claim_step(
                        workflow_id, step_id, claim_id, lease_seconds=lease_seconds,
                        role=member.role,
                    ):
                        state.release(member)
                        continue
                    state.steps_started += 1
                    self._logger.info(
                        "[Pool] Claimed '%s' in '%s' → %s (%d/%d busy)",
                        step_id, workflow_id, member.agent_id, state.busy, len(state.members),
                    )
                    self._start_pool_work(
                        state, member, f"step '{step_id}'",
                        self._execute_distributed_step(
                            member, workflow_id, step_id, step_def,
                            claim_id=claim_id, lease_seconds=lease_seconds,
                        ),
                    )
                for member in state.retirable():
                    await self._retire_pool_member(state, member)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning("[Pool] %s dispatch error: %s", base.agent_id, exc)
            await self._idle(poll, mark)

    def _start_pool_work(
        self, state: PoolState, member: Any, label: str, work: Any,
    ) -> None:
        """Run claimed work on ``member`` as its own task and hand the member back after."""

        async def run() -> None:
            from jarviscore.execution.governor import lane_scope

            try:
                with lane_scope(state.spec.lane), holding(member):
                    await work
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger.warning(
                    "[Pool] %s %s failed outside its result: %s",
                    member.agent_id, label, exc,
                )
            finally:
                state.release(member)
                self._wake_workers()

        task = asyncio.create_task(run(), name=f"pool-{label}")
        self._distributed_step_tasks.add(task)
        task.add_done_callback(self._distributed_step_tasks.discard)

    async def _grow_pool(self, state: PoolState) -> Any:
        """Create, wire and set up one more member sharing the pooled agent's identity."""
        member = state.factory()
        member._mesh = self
        self._inject_infrastructure([member])
        self._inject_peer_clients([member], register=False)
        if self._auth_manager and getattr(member, "requires_auth", False):
            member._auth_manager = self._auth_manager
        await member.setup()
        state.members.append(member)
        self._logger.info(
            "[Pool] %s grew to %d member(s)", state.base.agent_id, len(state.members)
        )
        return member

    async def _retire_pool_member(self, state: PoolState, member: Any) -> None:
        if member in state.idle:
            state.idle.remove(member)
        if member in state.members:
            state.members.remove(member)
        state.last_active.pop(id(member), None)
        try:
            member.request_shutdown()
            peers = getattr(member, "peers", None)
            if peers is not None:
                await peers.close()
            await member.teardown()
        except Exception as exc:
            self._logger.warning("[Pool] member teardown failed: %s", exc)
        self._logger.info(
            "[Pool] %s shrank to %d member(s)", state.base.agent_id, len(state.members)
        )

    def _open_capability_needs(self):
        """Open capability needs in workflows this node takes work for."""
        for workflow_id in self._redis_store.get_workflows_with_capability_needs():
            if not self._takes_work_for(workflow_id):
                continue
            if self._redis_store.is_workflow_cancelled(workflow_id):
                continue
            for need in self._redis_store.get_open_capability_needs(workflow_id):
                need_id = str(need.get("id") or "")
                if need.get("status") == "claimed":
                    self._redis_store.recover_expired_capability_need(
                        workflow_id, need_id
                    )
                    need = self._redis_store.get_capability_need(
                        workflow_id, need_id
                    ) or need
                if need.get("status") == "open":
                    yield workflow_id, need

    async def _run_capability_need(
        self,
        agent: Agent,
        workflow_id: str,
        need: dict,
        claim_id: str,
        lease_seconds: int,
    ) -> None:
        """Answer one claimed capability need and record the result on its mandate."""
        need_id = str(need.get("id") or "")
        workflow = self._redis_store.get_workflow_definition(workflow_id) or {}
        context = {
            **neutral_context(workflow.get("context") or {}),
            **dict(need.get("context") or {}),
        }
        context.setdefault("objective", workflow.get("goal", ""))
        lineage = [
            str(agent_id)
            for agent_id in context.get("peer_request_lineage", [])
            if agent_id
        ]
        requester_id = str(need.get("requester_agent_id") or "")
        for agent_id in (requester_id, agent.agent_id):
            if agent_id and agent_id not in lineage:
                lineage.append(agent_id)
        context.update({
            "workflow_id": workflow_id,
            "step_id": f"need:{need_id}",
            "execution_epoch_id": claim_id,
            "execution_budget": ExecutionBudget.from_record(
                workflow.get("budget")
            ).to_record(),
            "peer_requester_agent_id": need.get("requester_agent_id"),
            "peer_requester_step_id": need.get("requester_step_id"),
            "peer_request_lineage": lineage,
            "workspace_dependency_step_id": need.get("requester_step_id"),
        })
        heartbeat = asyncio.create_task(
            self._renew_capability_need_claim(
                workflow_id, need_id, claim_id, lease_seconds
            ),
            name=f"capability-need-heartbeat-{need_id}",
        )
        try:
            try:
                with act_for(self._acting_for(workflow), self._mandate(workflow), self._scopes(workflow)), spending_scope(self._redis_store), \
                        workflow_budget_scope(
                    self._redis_store,
                    workflow_id,
                    epoch_id=f"capability:{claim_id}",
                ):
                    capability_task = {
                        "id": f"need:{need_id}",
                        "context": context,
                    }
                    async with self._bound_step_workspace(
                        agent, capability_task
                    ):
                        result = await agent.execute_capability_request(
                            str(need.get("capability") or ""),
                            str(need.get("question") or ""),
                            context,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = {
                    "status": "failure",
                    "error": f"{type(exc).__name__}: {exc}",
                }
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        self._redis_store.fulfill_capability_need(
            workflow_id, need_id, claim_id, result
        )

    async def _renew_capability_need_claim(
        self,
        workflow_id: str,
        need_id: str,
        claim_id: str,
        lease_seconds: int,
    ) -> None:
        interval = max(0.1, lease_seconds / 3)
        while True:
            await asyncio.sleep(interval)
            if not self._redis_store.renew_capability_need_claim(
                workflow_id, need_id, claim_id, lease_seconds
            ):
                return

    async def _execute_distributed_step(
        self,
        agent: Any,
        workflow_id: str,
        step_id: str,
        step_def: dict,
        *,
        claim_id: Optional[str] = None,
        lease_seconds: int = 60,
    ) -> None:
        """Execute a claimed distributed step and persist the result to Redis."""
        claim_id = claim_id or f"{agent.agent_id}:{uuid4().hex}"
        if self._redis_store.get_step_status(workflow_id, step_id) == "pending":
            if not self._redis_store.claim_step(
                workflow_id, step_id, claim_id, lease_seconds=lease_seconds, role=agent.role,
            ):
                return
        workflow = self._redis_store.get_workflow_definition(workflow_id) or {}
        resume_context = step_def.get("resume_context") or {}
        workflow_context = neutral_context(workflow.get("context") or {})
        execution_budget = ExecutionBudget.from_record(
            workflow.get("budget")
        ).to_record()
        systems = [str(value) for value in step_def.get("systems", []) if str(value)]
        effect = str(step_def.get("effect") or "read")
        previous_step_results = self._redis_store.get_dependency_outputs(
            workflow_id, step_id
        )
        direct_dependency_results = previous_step_results
        workflow_evidence = None
        if effect == "final_response":
            workflow_evidence = self._redis_store.get_workflow_evidence(
                workflow_id, exclude_step_id=step_id
            )
            previous_step_results = workflow_evidence.artifacts
        task = {
            "id": step_id,
            "agent": agent.role,
            "task": step_def.get("task", ""),
            "context": {
                **workflow_context,
                **resume_context,
                "execution_budget": execution_budget,
                "objective": workflow.get("goal", ""),
                "workflow_plan": workflow,
                "previous_step_results": previous_step_results,
                "previous_step_interpretations": (
                    workflow_evidence.interpretations
                    if workflow_evidence is not None
                    else self._redis_store.get_dependency_interpretations(
                        workflow_id, step_id
                    )
                ),
                "workflow_id": workflow_id,
                "step_id": step_id,
                "execution_epoch_id": claim_id,
                "execution_epoch": int(step_def.get("execution_epochs") or 1),
                "capability": str(
                    step_def.get("capability")
                    or step_def.get("agent")
                    or step_def.get("role")
                    or ""
                ),
                "effect": effect,
                "systems": systems,
                **({
                    "workflow_evidence": workflow_evidence.to_record(
                        include_artifacts=False
                    ),
                    "workflow_step_states": workflow_evidence.states,
                } if workflow_evidence is not None else {}),
                **({"system": systems[0]} if len(systems) == 1 else {}),
                **({"_resume": True} if step_def.get("resume_agent_id") else {}),
            },
        }
        lease_lost = asyncio.Event()

        async def owned_work():
            with act_for(self._acting_for(workflow), self._mandate(workflow), self._scopes(workflow)), spending_scope(self._redis_store), \
                    in_step(workflow_id, step_id), workflow_budget_scope(
                self._redis_store,
                workflow_id,
                epoch_id=f"step:{claim_id}",
            ):
                authorization = None
                if effect != "final_response":
                    authorization = await agent.authorize_dependencies(
                        str(task["task"]),
                        task["context"]["previous_step_results"],
                        task["context"]["previous_step_interpretations"],
                    )
                    task["context"]["dependency_authorization"] = {
                        "decision": authorization.decision,
                        "reason": authorization.reason,
                    }
                if (
                    authorization is not None
                    and authorization.decision == "block"
                    and getattr(agent, "llm", None) is None
                ):
                    result = {
                        "status": "blocked",
                        "error": authorization.reason,
                        "dependency_authorization": task["context"][
                            "dependency_authorization"
                        ],
                    }
                else:
                    async def execute_bound_task():
                        if (
                            effect == "final_response"
                            and getattr(agent, "final_response_passthrough", False)
                            and len(step_def.get("depends_on", [])) == 1
                            and len(direct_dependency_results) == 1
                        ):
                            dependency_id, artifact = next(iter(direct_dependency_results.items()))
                            saved = (
                                self._redis_store.get_step_output(workflow_id, dependency_id) or {}
                            )
                            producer = saved.get("output")
                            reply = (
                                producer.get("result_summary")
                                if isinstance(producer, dict)
                                else None
                            )
                            return attach_result_summary(
                                {
                                    "status": "success",
                                    "output": copy.deepcopy(artifact),
                                    "result_summary": reply,
                                }
                            )
                        async with self._bound_step_workspace(agent, task) as binding:
                            bound_result = await agent.execute_task(task)
                            if isinstance(bound_result, dict):
                                receipt_evidence = bound_result.pop(
                                    "_tool_receipts", []
                                )
                                bound_result.pop("workspace_delta", None)
                                if bound_result.get("status") == "success":
                                    try:
                                        bound_result["output"] = hydrate_receipt_evidence(
                                            bound_result.get("output"),
                                            receipt_evidence=receipt_evidence,
                                            previous_step_results=task["context"].get(
                                                "previous_step_results"
                                            ),
                                            workflow_id=workflow_id,
                                        )
                                    except ToolReceiptError as exc:
                                        bound_result.update({
                                            "status": "failure",
                                            "output": None,
                                            "error": (
                                                "Final output failed authoritative "
                                                f"receipt validation: {exc}"
                                            ),
                                        })
                            bound_status = (
                                bound_result.get("status")
                                if isinstance(bound_result, dict)
                                else None
                            )
                            if (
                                binding is not None
                                and isinstance(bound_result, dict)
                                and bound_status in {"success", "epoch_exhausted"}
                            ):
                                from jarviscore.execution.workspace import DELTA_IGNORED_NAMES

                                delta = await binding.export_delta(
                                    f"workflows/{workflow_id}/workspace_deltas/{step_id}",
                                    ignored_names=tuple(
                                        self.config.get(
                                            "workspace_delta_ignored_names"
                                        )
                                        or DELTA_IGNORED_NAMES
                                    ),
                                )
                                if delta.added or delta.modified or delta.deleted:
                                    bound_result["workspace_delta"] = asdict(delta)
                                if bound_status == "epoch_exhausted":
                                    return bound_result
                                final_receipts = []
                                delta_entries = {
                                    entry.path: entry
                                    for entry in (*delta.added, *delta.modified)
                                }
                                for evidence in receipt_evidence:
                                    if not isinstance(evidence, dict) or "path" not in evidence:
                                        final_receipts.append(evidence)
                                        continue
                                    entry = delta_entries.get(str(evidence.get("path") or ""))
                                    if entry is None:
                                        logger.warning(
                                            "Step %s wrote %s, but it is not among the files the "
                                            "step changed (an ignored folder, deleted again, or "
                                            "left as it was); its record is dropped",
                                            step_id, evidence.get("path"),
                                        )
                                        continue
                                    if (
                                        str(evidence.get("sha256") or "")
                                        != entry.sha256
                                        or int(evidence.get("bytes") or -1)
                                        != entry.size
                                        or bool(evidence.get("executable", False))
                                        != entry.executable
                                    ):
                                        continue
                                    final_receipts.append(evidence)
                                try:
                                    bound_result["output"] = hydrate_receipt_evidence(
                                        bound_result.get("output"),
                                        receipt_evidence=final_receipts,
                                        previous_step_results=task["context"].get(
                                            "previous_step_results"
                                        ),
                                        workflow_id=workflow_id,
                                    )
                                except ToolReceiptError as exc:
                                    bound_result.update({
                                        "status": "failure",
                                        "output": None,
                                        "error": (
                                            "Final workspace state failed authoritative "
                                            f"receipt validation: {exc}"
                                        ),
                                    })
                                    return bound_result
                            return bound_result

                    lock = getattr(agent, "_peer_execution_lock", None)
                    if lock is None:
                        result = await execute_bound_task()
                    else:
                        async with lock:
                            result = await execute_bound_task()
            return result

        work = asyncio.create_task(owned_work(), name=f"step-work-{step_id}")
        heartbeat = asyncio.create_task(
            self._renew_distributed_claim(
                workflow_id, step_id, claim_id, lease_seconds, lease_lost, work
            ),
            name=f"claim-heartbeat-{step_id}",
        )
        try:
            try:
                result = await work
            except asyncio.CancelledError:
                if self._stopping or not lease_lost.is_set():
                    raise
                self._logger.warning(
                    "[DistributedWorker] '%s' in '%s' stopped: %s no longer holds its claim",
                    step_id, workflow_id, agent.agent_id,
                )
                return
            except Exception as exc:
                self._logger.error(
                    f"[DistributedWorker] '{step_id}' in '{workflow_id}' failed: {exc}"
                )
                result = {
                    "status": "failure",
                    "error": f"{type(exc).__name__}: {exc}",
                }
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)

        s = result.get("status", "?") if isinstance(result, dict) else "done"
        if s == "epoch_exhausted" and provider_unavailable(result):
            # The model provider was away: resume from the checkpoint after a wait that
            # grows per outage, without spending the step's epoch limit.
            if self._redis_store.postpone_claimed_step(
                workflow_id, step_id, claim_id, resume_agent_id=agent.agent_id,
            ):
                self._logger.warning(
                    "[DistributedWorker] '%s' in '%s' waits for the model provider",
                    step_id, workflow_id,
                )
            return
        if s == "epoch_exhausted":
            step_state = self._redis_store.get_step_definition(workflow_id, step_id) or {}
            execution_epochs = int(step_state.get("execution_epochs") or 1)
            max_epochs = ExecutionBudget.from_record(
                workflow.get("budget")
            ).max_epochs_per_step
            if execution_epochs >= max_epochs:
                exhausted = {
                    "status": "failure",
                    "error": (
                        f"Step exhausted {execution_epochs} execution epochs without "
                        "reaching a terminal result"
                    ),
                    "typed_outcome": "EXECUTION_EPOCH_LIMIT_REACHED",
                    **({"progress": result["progress"]} if result.get("progress") else {}),
                    "last_epoch": result,
                }
                self._redis_store.finish_claimed_step(
                    workflow_id,
                    step_id,
                    claim_id,
                    exhausted,
                    status="failed",
                )
                self._wake_workers(workflow_id)
                return
            continued = self._redis_store.continue_claimed_step(
                workflow_id,
                step_id,
                claim_id,
                resume_agent_id=agent.agent_id,
                continuation_workspace_delta=result.get("workspace_delta"),
            )
            if not continued:
                self._logger.warning(
                    "[DistributedWorker] Could not continue exhausted epoch for "
                    "'%s' in '%s'",
                    step_id,
                    workflow_id,
                )
            return
        from jarviscore.control.effects import Effect, EffectDenied, content_digest, mediated

        try:
            # Delivering the step's result to the steps and caller after it is an effect.
            with mediated(
                Effect("output", "deliver", target=str(step_id), agent=agent.agent_id,
                       attributes={"status": str(s), **content_digest(result)}),
                workflow_id=workflow_id, step_id=step_id,
            ):
                pass
        except EffectDenied as exc:
            result = {"status": "failure", "error": f"Result not delivered: {exc}",
                      "semantic_error": "POLICY_REFUSED"}
            s = "failure"
        terminal = terminal_step_status(s)
        committed = self._redis_store.finish_claimed_step(
            workflow_id,
            step_id,
            claim_id,
            result,
            status=terminal,
        )
        if committed:
            self._release_dependents(workflow_id, step_id)
        self._wake_workers(workflow_id)
        if not committed:
            self._logger.warning(
                "[DistributedWorker] Rejected stale result for '%s' in '%s' from %s",
                step_id,
                workflow_id,
                agent.agent_id,
            )
            return
        artifact = result.get("output") if isinstance(result, dict) else None
        interpretation = result.get("interpretation") or {} if isinstance(result, dict) else {}
        kernel = getattr(agent, "_kernel", None)
        # A step with no semantic interpretation is accepted on completion, as its obligations are.
        if (
            s == "success" and interpretation.get("verdict", "satisfied") == "satisfied"
            and isinstance(artifact, dict)
            and (artifact.get("browser_state") or artifact.get("browser_calls"))
            and kernel is not None
        ):
            await kernel.retain_browser_procedure(
                artifact, task["context"], agent.agent_id, accepted=True,
            )
        self._logger.info(
            "[DistributedWorker] '%s' in '%s' terminal (agent=%s, status=%s)",
            step_id,
            workflow_id,
            agent.agent_id,
            s,
        )

    @staticmethod
    def _workspace_delta_manifest(
        step_result: Any, *, workflow_id: str, step_id: str
    ) -> Optional[str]:
        if not isinstance(step_result, dict):
            return None
        result = step_result.get("output")
        if not isinstance(result, dict):
            return None
        delta = result.get("workspace_delta")
        if not isinstance(delta, dict):
            return None
        manifest_path = delta.get("manifest_blob_path")
        if not isinstance(manifest_path, str) or not manifest_path:
            return None
        expected_prefix = (
            f"workflows/{workflow_id}/workspace_deltas/{step_id}/manifests/"
        )
        filename = manifest_path.removeprefix(expected_prefix)
        if (
            not manifest_path.startswith(expected_prefix)
            or not filename.endswith(".json")
            or "/" in filename
            or "\\" in filename
        ):
            raise ValueError(
                "Workspace delta manifest does not belong to its workflow step"
            )
        return manifest_path

    @staticmethod
    def _maximal_workspace_dependency_ids(
        dependency_ids: list[str], workflow_plan: Dict[str, Any]
    ) -> list[str]:
        """Drop ancestor branches already contained in a cumulative descendant delta."""
        steps = {
            str(step.get("id") or step.get("step_id") or ""): step
            for step in workflow_plan.get("steps", [])
            if isinstance(step, dict)
        }
        ancestors: Dict[str, Set[str]] = {}

        def collect(step_id: str, visiting: Optional[Set[str]] = None) -> Set[str]:
            if step_id in ancestors:
                return ancestors[step_id]
            if step_id not in steps or step_id in (visiting or set()):
                return set()
            active = set(visiting or set()) | {step_id}
            result: Set[str] = set()
            for dependency_id in steps[step_id].get("depends_on", []):
                dependency_id = str(dependency_id)
                result.add(dependency_id)
                result.update(collect(dependency_id, active))
            ancestors[step_id] = result
            return result

        direct = [str(step_id) for step_id in dependency_ids]
        shadowed = {
            ancestor_id
            for descendant_id in direct
            for ancestor_id in collect(descendant_id)
            if ancestor_id in direct
        }
        return [step_id for step_id in direct if step_id not in shadowed]

    @staticmethod
    def _acting_for(workflow: Dict[str, Any]) -> Optional[str]:
        """The person a workflow's steps act for, as registered with its goal.

        Read only from the workflow definition, which trusted application code
        registered: never from peer or capability-need context, which agents
        write and could use to borrow someone else's accounts.
        """
        value = (workflow.get("context") or {}).get("acting_for")
        return str(value) if value else None

    @staticmethod
    def _mandate(workflow: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """What the person delegated for this workflow (control.mandate), as registered
        with its goal by trusted application code; never from what agents write."""
        value = (workflow.get("context") or {}).get("mandate")
        return value if value is not None else None

    @staticmethod
    def _scopes(workflow: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """What the person may do in their organisation (control.scopes), as registered with
        the work by trusted application code; never from what agents write."""
        value = (workflow.get("context") or {}).get("scopes")
        return value if value is not None else None

    def _node_can_access_workspace(self, workflow_id: str) -> bool:
        workflow = self._redis_store.get_workflow_definition(workflow_id) or {}
        snapshot = (workflow.get("context") or {}).get("source_snapshot")
        if not isinstance(snapshot, dict) or snapshot.get("storage_scope") != "node":
            return True
        if snapshot.get("materializer_node_id") == self._node_id:
            return True
        manifest_path = str(snapshot.get("manifest_blob_path") or "")
        has_local_path = getattr(self._blob_storage, "has_local_path", None)
        return bool(
            manifest_path
            and callable(has_local_path)
            and has_local_path(manifest_path)
        )

    @asynccontextmanager
    async def _bound_step_workspace(self, agent: Any, task: Dict[str, Any]):
        snapshot_data = task.get("context", {}).get("source_snapshot")
        sandbox = getattr(agent, "sandbox", None)
        if (
            task.get("context", {}).get("effect") == "final_response"
            or not isinstance(snapshot_data, dict)
            or self._blob_storage is None
            or sandbox is None
        ):
            yield None
            return
        from jarviscore.execution.workspace import BlobSnapshotStore, SandboxBinding

        store = BlobSnapshotStore(self._blob_storage)
        snapshot = await store.load(str(snapshot_data["manifest_blob_path"]))
        async with SandboxBinding(store, snapshot) as binding:
            workflow_plan = task["context"].get("workflow_plan") or {}
            step_id = str(task["context"].get("step_id") or "")
            dependency_step_id = str(
                task["context"].get("workspace_dependency_step_id") or step_id
            )
            step = next(
                (
                    candidate for candidate in workflow_plan.get("steps", [])
                    if str(candidate.get("id")) == dependency_step_id
                ),
                {},
            )
            dependency_ids = self._maximal_workspace_dependency_ids(
                [str(value) for value in step.get("depends_on", [])],
                workflow_plan,
            )
            dependency_results = {
                dependency_id: self._redis_store.get_step_output(
                    str(task["context"].get("workflow_id") or ""),
                    str(dependency_id),
                )
                for dependency_id in dependency_ids
            }
            manifest_paths = [
                manifest_path
                for dependency_id, dependency_result in dependency_results.items()
                if (
                    manifest_path := self._workspace_delta_manifest(
                        dependency_result,
                        workflow_id=str(
                            task["context"].get("workflow_id") or ""
                        ),
                        step_id=dependency_id,
                    )
                )
            ]
            deltas = [
                await store.load_delta(manifest_path)
                for manifest_path in manifest_paths
            ]
            await binding.apply_deltas(deltas)
            get_step_definition = getattr(
                self._redis_store, "get_step_definition", None
            )
            current_step = (
                get_step_definition(
                    str(task["context"].get("workflow_id") or ""),
                    step_id,
                )
                if callable(get_step_definition)
                else {}
            ) or {}
            continuation_delta = current_step.get("continuation_workspace_delta")
            if isinstance(continuation_delta, dict):
                manifest_path = str(
                    continuation_delta.get("manifest_blob_path") or ""
                )
                if manifest_path:
                    await binding.apply_delta(await store.load_delta(manifest_path))
            # Running a command is the authority of the node that runs it: its own
            # workspace_allowed_commands, when set, rather than what the asking
            # node allowed. Without its own, the asking node's still applies.
            node_commands = self.config.get("workspace_allowed_commands")
            allowed_commands = (
                {str(command) for command in node_commands if str(command)}
                if node_commands is not None
                else set(snapshot_data.get("allowed_commands") or ())
            )
            bound_sandbox = sandbox.for_workspace(
                binding.workspace,
                allowed_commands=allowed_commands,
                bash_timeout=int(
                    self.config.get("workspace_command_timeout_seconds", 120)
                ),
                command_environment=dict(
                    self.config.get("workspace_command_environment") or {}
                ),
            )
            kernel = getattr(agent, "_kernel", None)
            original_kernel_sandbox = getattr(kernel, "sandbox", None)
            cached = []
            if kernel is not None:
                kernel.sandbox = bound_sandbox
                for subagent in getattr(kernel, "_subagent_cache", {}).values():
                    if getattr(subagent, "role", None) == "coder":
                        cached.append((subagent, subagent.sandbox))
                        subagent.sandbox = bound_sandbox
            agent.sandbox = bound_sandbox
            task["context"]["workspace_binding"] = {
                "path": str(binding.workspace),
                "snapshot_id": snapshot.snapshot_id,
                "resolved_revision": snapshot.resolved_revision,
                "mode": "copy_on_write",
            }
            try:
                yield binding
            finally:
                task["context"].pop("workspace_binding", None)
                agent.sandbox = sandbox
                if kernel is not None:
                    kernel.sandbox = original_kernel_sandbox
                for subagent, original in cached:
                    subagent.sandbox = original

    async def _renew_distributed_claim(
        self,
        workflow_id: str,
        step_id: str,
        claim_id: str,
        lease_seconds: int,
        lease_lost: Optional[asyncio.Event] = None,
        work: Optional[asyncio.Task] = None,
    ) -> None:
        """Keep the claim alive; once it cannot be renewed, stop the work holding it.

        Another member may already have claimed the step, and fencing would refuse
        this work's result anyway, so continuing only spends tokens and tool calls.
        """
        interval = max(0.1, lease_seconds / 3)
        renewed = time.monotonic()
        while True:
            await asyncio.sleep(interval)
            try:
                held = self._redis_store.renew_step_claim(
                    workflow_id, step_id, claim_id, lease_seconds
                )
            except Exception as exc:
                # The store did not answer, so the claim may still be ours: try again next
                # beat, and give the work up only once the lease has run out unrenewed.
                held = time.monotonic() - renewed < lease_seconds
                self._logger.warning(
                    "Claim renewal for %s/%s failed: %s", workflow_id, step_id, exc
                )
            else:
                if held:
                    renewed = time.monotonic()
            if not held:
                if lease_lost is not None:
                    lease_lost.set()
                if work is not None and not work.done():
                    work.cancel()
                return

    # Phase 9: Infrastructure helpers
    # ─────────────────────────────────────────────────────────────────

    def _init_redis(self, settings):
        """
        Init RedisContextStore. Config dict (runtime) overrides Settings (env vars).
        Returns None gracefully when no URL configured or connection fails.
        """
        url = (
            self.config.get("redis_store_url")
            or self.config.get("redis_url")
            or getattr(settings, "redis_url", None)
        )
        if not url:
            return None
        try:
            from types import SimpleNamespace
            from jarviscore.storage.redis_store import RedisContextStore
            _s = SimpleNamespace(
                redis_url=url,
                redis_context_ttl_days=getattr(settings, "redis_context_ttl_days", 7),
            )
            store = RedisContextStore(settings=_s)
            if not store.enabled:
                self._logger.warning("Redis URL configured but connection failed — running without Redis")
                return None
            self._logger.info("✓ RedisContextStore connected")
            return store
        except Exception as exc:
            self._logger.warning(f"Redis store init failed (continuing without): {exc}")
            return None

    def _init_blob_storage(self, settings):
        """Init BlobStorage from settings. Always succeeds (local backend is default)."""
        try:
            from types import SimpleNamespace
            from jarviscore.storage import get_blob_storage

            backend = self.config.get("storage_backend") or getattr(
                settings, "storage_backend", "local")
            self._storage_backend = backend
            redis_url = (
                self.config.get("redis_store_url")
                or self.config.get("redis_url")
                or getattr(settings, "redis_url", None)
            )
            # The Mesh's own Redis, so STORAGE_BACKEND=redis follows a config-given URL.
            storage = get_blob_storage(SimpleNamespace(
                **{**vars(settings), "storage_backend": backend, "redis_url": redis_url}
            ) if hasattr(settings, "__dict__") else settings)
            self._logger.info(f"✓ BlobStorage initialized ({backend})")
            return storage
        except Exception as exc:
            self._logger.warning(f"BlobStorage init failed (continuing without): {exc}")
            return None

    def _init_nexus(self):
        """
        Init NexusLocalStore — the built-in credential vault.

        Optional: only initialised when nexus is explicitly configured.
        Detection order:
          1. config dict key ``nexus_enabled`` (runtime override)
          2. ``NEXUS_ENABLED`` env var / Settings.nexus_enabled
          3. Auto-detect: enabled when ``NEXUS_GATEWAY_URL`` is set

        Credentials are stored at ~/.jarviscore/nexus.enc, AES-256-GCM
        encrypted.  Agents access via self._nexus_store.build_auth_info()
        or through nexus_call() which the Kernel injects into the sandbox.
        """
        # 1. Explicit runtime config takes priority
        enabled = self.config.get("nexus_enabled")
        # 2. Fall back to settings field
        if enabled is None:
            enabled = getattr(self._settings, "nexus_enabled", None)
        # 3. Auto-detect from gateway URL presence
        if enabled is None:
            enabled = bool(getattr(self._settings, "nexus_gateway_url", None))

        if not enabled:
            self._logger.debug(
                "Nexus store not configured — skipping "
                "(set NEXUS_GATEWAY_URL or NEXUS_ENABLED=true to enable)"
            )
            return None

        try:
            from jarviscore.nexus.store import NexusLocalStore
            store = NexusLocalStore()
            registered = store.list()
            self._logger.info(
                "✓ Nexus credential store ready (%d provider%s registered)",
                len(registered), "s" if len(registered) != 1 else "",
            )
            return store
        except Exception as exc:
            self._logger.warning("Nexus store init failed (continuing without): %s", exc)
            return None

    def _init_athena(self, settings):
        """
        Init AthenaClient — optional remote memory OS.

        Returns None gracefully when ATHENA_URL is not set.
        When connected, agents get cross-session semantic memory via
        self._athena_client. UnifiedMemory uses this as its 4th tier.
        """
        try:
            from jarviscore.memory.athena_client import AthenaClient
            client = AthenaClient.from_env()
            if client:
                self._logger.info("✓ Athena memory client connected")
            return client
        except Exception as exc:
            self._logger.debug("Athena client init skipped: %s", exc)
            return None

    def _init_decision_client(self, settings):
        """Initialize the configured decision model, if any."""
        from jarviscore.execution.decisions import create_decision_client

        resolved = settings.model_dump()
        resolved.update(self.config)
        client = create_decision_client(resolved)
        if client is not None:
            self._logger.info("Decision model client ready: %s", type(client).__name__)
        return client

    def _resolve_auto_mode(self) -> "MeshMode":
        """
        Detect the best operational mode from the live environment.

        Called at start() time when mode="auto" (the default).  By then
        ``_redis_store`` has already been initialised, so we know exactly
        what infrastructure is reachable.

        Decision logic
        --------------
        1. Redis reachable AND p2p_enabled config flag set  →  ``p2p``
        2. Redis reachable                                  →  ``distributed``
        3. Nothing reachable                                →  ``autonomous``

        This means:
        - On your laptop with no Redis  →  autonomous  (just works)
        - On a dev/staging server with Redis  →  distributed  (prod-like)
        - On prod with Redis + p2p_enabled  →  p2p  (full mesh)

        You never have to think about it.  Set REDIS_URL in env and the
        mesh does the right thing.
        """
        has_redis = self._redis_store is not None
        wants_p2p = self.config.get("p2p_enabled", False)

        if has_redis and wants_p2p:
            return MeshMode.P2P
        if has_redis:
            return MeshMode.DISTRIBUTED
        return MeshMode.AUTONOMOUS

    def _inject_infrastructure(self, agents: Optional[List[Any]] = None):
        """
        Inject redis_store, blob_storage, mailbox, and HITLQueue into all agents.

        Called during start() before agent setup() so agents have full access
        to infrastructure stores and escalation channels during initialization.

        Every agent ends up with:
          agent._redis_store   — RedisContextStore (or None)
          agent._blob_storage  — BlobStorage (or None)
          agent.decisions      — JevDecisionClient (or None)
          agent.mailbox        — MailboxManager (always; in-memory when no Redis)
          agent.hitl           — HITLQueue (always, writes to .jarviscore/hitl_inbox/)
        """
        from jarviscore.mailbox import MailboxManager

        # Resolve hitl_inbox path from config or use package-relative default
        inbox_dir = self.config.get("hitl_inbox_dir", None)
        # Who responds to escalations: whichever people this deployment names.
        hitl_targets = self.config.get("hitl_targets") or None
        if isinstance(hitl_targets, str):
            hitl_targets = [t.strip() for t in hitl_targets.split(",") if t.strip()]

        # Import framework-native HITLQueue
        try:
            from jarviscore.hitl import HITLQueue as _HITLQueue
        except ImportError:
            _HITLQueue = None

        for agent in (self.agents if agents is None else agents):
            agent._redis_store   = self._redis_store
            agent._blob_storage  = self._blob_storage
            agent._nexus_store   = self._nexus_store    # always set (NexusLocalStore)
            agent._athena_client = self._athena_client  # set when ATHENA_URL configured
            agent.decisions      = self._decision_client

            # Mailbox: use Redis when available, local-only otherwise
            if self._redis_store:
                agent.mailbox = MailboxManager(agent.agent_id, self._redis_store)
            else:
                agent.mailbox = MailboxManager(agent.agent_id, None)

            # HITLQueue: always available; Redis-enhanced when connected
            if _HITLQueue is not None:
                agent.hitl = _HITLQueue(
                    agent_id=agent.agent_id,
                    inbox_dir=inbox_dir,
                    redis_store=self._redis_store,
                    targets=hitl_targets,
                )
            else:
                agent.hitl = None  # degraded — log once
                self._logger.warning(
                    "HITLQueue not available — install jarviscore[hitl] or ensure "
                    "services/hitl.py is on PYTHONPATH"
                )

        self._logger.info(
            "✓ Infrastructure injected into %d agent(s) "
            "(redis=%s, blob=%s, hitl=%s)",
            len(self.agents if agents is None else agents),
            "yes" if self._redis_store else "no",
            "yes" if self._blob_storage else "no",
            "yes" if _HITLQueue else "no",
        )

    def _inject_peer_clients(self, agents: Optional[List[Any]] = None, register: bool = True):
        """
        Inject PeerClient instances into all agents regardless of mesh mode.

        **P2P mode**: Full SWIM-backed ``PeerClient`` — uses the coordinator
        and ZMQ transport for cross-process agent communication.

        **AUTONOMOUS / DISTRIBUTED mode**: Local-only ``PeerClient``
        (``coordinator=None``) — ``ask_peer`` routes through the in-process
        ``_agent_registry`` so AutoAgents can delegate to co-registered
        agents (e.g., Sentinel delegating to Coder) without SWIM.

        This fixes an earlier limitation: ``ask_peer`` was P2P-only.
        ``AutoAgent`` (which always runs in autonomous mode)
        now gets a fully functional ``self.peers`` client.
        """
        try:
            from jarviscore.p2p import PeerClient
        except (ImportError, TypeError) as exc:
            # TypeError: Python 3.9 SWIM uses kw_only=True (3.10+ only).
            # ImportError: p2p deps not installed.
            # Fall back: load peer_client.py directly via importlib to bypass
            # the package __init__.py which chains to SWIM.
            self._logger.warning(
                "P2P PeerClient unavailable (%s: %s) — using local-only peer stubs",
                type(exc).__name__, exc,
            )
            import importlib.util as _ilu
            import pathlib as _pl
            _pc_path = _pl.Path(__file__).parent.parent / "p2p" / "peer_client.py"
            _spec = _ilu.spec_from_file_location("jarviscore.p2p.peer_client", str(_pc_path))
            _mod = _ilu.module_from_spec(_spec)

            # peer_client.py imports .messages — load that first the same way
            _msg_path = _pl.Path(__file__).parent.parent / "p2p" / "messages.py"
            _msg_spec = _ilu.spec_from_file_location("jarviscore.p2p.messages", str(_msg_path))
            _msg_mod = _ilu.module_from_spec(_msg_spec)
            import sys as _sys
            _sys.modules["jarviscore.p2p.messages"] = _msg_mod
            _msg_spec.loader.exec_module(_msg_mod)

            _sys.modules["jarviscore.p2p.peer_client"] = _mod
            _spec.loader.exec_module(_mod)
            PeerClient = _mod.PeerClient

        # Derive P2P from the live coordinator, not self.mode — the mode shim is
        # assigned later in start(), so it is still "auto" at injection time.
        is_p2p = self._p2p_coordinator is not None

        node_id = ""
        if is_p2p and self._p2p_coordinator and self._p2p_coordinator.swim_manager:
            addr = self._p2p_coordinator.swim_manager.bind_addr
            if addr:
                node_id = f"{addr[0]}:{addr[1]}"

        coordinator = self._p2p_coordinator if is_p2p else None

        for agent in (self.agents if agents is None else agents):
            peer_client = PeerClient(
                coordinator=coordinator,
                agent_id=agent.agent_id,
                agent_role=agent.role,
                agent_registry=self._agent_registry,
                node_id=node_id,
                redis_store=self._redis_store,
            )
            agent.peers = peer_client
            request_handler = getattr(agent, "_handle_peer_request", None)
            if callable(request_handler):
                pool = self._pools.get(agent.agent_id)
                if pool is not None and pool.base is agent:
                    request_handler = self._pooled_request_handler(pool)
                peer_client.set_request_handler(request_handler)
            notification_handler = getattr(agent, "_handle_peer_notify", None)
            if callable(notification_handler):
                peer_client.set_notification_handler(notification_handler)

            # Register with coordinator for remote message routing (P2P only).
            # Pool members share the registered agent's id; inbound routing stays with it.
            if register and is_p2p and self._p2p_coordinator:
                self._p2p_coordinator.register_peer_client(agent.agent_id, peer_client)

            self._logger.debug(
                "Injected PeerClient into agent: %s (local_only=%s)",
                agent.agent_id, not is_p2p,
            )

    def _pooled_request_handler(self, pool: PoolState):
        """Answer each peer request on an instance of the agent held for it alone."""

        async def handle(message):
            try:
                async with pool.lease() as member:
                    return await member._handle_peer_request(message)
            finally:
                self._wake_workers()

        return handle

    async def run_forever(self):
        """
        Start ``async def run()`` loops for every registered agent that has one,
        and block until all loops exit or the process is interrupted.

        Works in every mesh configuration — no mode required.
        Agents without a ``run()`` method are skipped (they are driven by
        ``mesh.workflow()`` instead).

        Combines cleanly with ``mesh.workflow()``: some agents can have run()
        loops for self-management while the workflow engine handles orchestrated
        multi-step tasks.

        Example::

            mesh = Mesh()
            mesh.add(Compass)      # Has run() — self-drives standups, planning
            mesh.add(Sentinel)     # Has run() — self-drives intel scans
            mesh.add(Quill)        # Has run() — processes mailbox tasks
            mesh.add(Coder)        # No run() — only called via workflow/delegate

            await mesh.start()
            await mesh.run_forever()   # blocks; Coder available via mesh.delegate()
        """
        if not self._started:
            raise RuntimeError("Mesh not started. Call await mesh.start() first.")

        self._logger.info("Starting agent run() loops...")

        agent_tasks: List[asyncio.Task] = []
        for agent in self.agents:
            if hasattr(agent, "run") and asyncio.iscoroutinefunction(agent.run):
                task = asyncio.create_task(
                    self._run_agent_loop(agent),
                    name=f"agent-loop-{agent.agent_id}",
                )
                self._agent_run_tasks.append(task)
                agent_tasks.append(task)
                self._logger.info("Started run() loop: %s", agent.agent_id)
            else:
                self._logger.debug(
                    "Agent %s has no run() — will be driven by workflow/delegate",
                    agent.agent_id,
                )

        if agent_tasks:
            self._capabilities.add("run_loops")
            self._logger.info(
                "Running %d agent loop(s). Press Ctrl+C to stop.", len(agent_tasks)
            )
        else:
            self._logger.info(
                "No agents have run() loops — mesh is workflow-only. "
                "Use mesh.workflow() or mesh.delegate() to drive agents."
            )
            return

        try:
            await asyncio.gather(*agent_tasks)
        except asyncio.CancelledError:
            self._logger.info("Agent loops cancelled")
        except KeyboardInterrupt:
            self._logger.info("Keyboard interrupt received")
        finally:
            for agent in self.agents:
                if hasattr(agent, "request_shutdown"):
                    agent.request_shutdown()
            for task in agent_tasks:
                if not task.done():
                    task.cancel()
            await self.stop()

            # Cancel any remaining tasks
            for task in agent_tasks:
                if not task.done():
                    task.cancel()

            await self.stop()

    async def _run_agent_loop(self, agent: Agent):
        """
        Run a single agent's loop with crash-restart supervision.

        If an agent's run() raises, this supervisor logs the error and
        restarts it with exponential backoff — the other agents in the
        mesh are unaffected.  Only asyncio.CancelledError (intentional
        mesh shutdown) propagates upward.

        This mirrors the _safe_run() pattern that exists in the agent
        layer (signal.py) but was never wired into mesh.run_forever().
        """
        backoff = 5
        max_backoff = 120
        while self._started and not self._stopping:
            try:
                await agent.run()
                self._logger.info(
                    f"Agent {agent.agent_id} run() returned normally — exiting supervisor"
                )
                break  # clean exit — agent chose to stop
            except asyncio.CancelledError:
                self._logger.debug(f"Agent {agent.agent_id} loop cancelled")
                raise
            except Exception as e:
                self._logger.error(
                    f"Agent {agent.agent_id} loop crashed "
                    f"({type(e).__name__}: {e}) — restarting in {backoff}s"
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)


    @asynccontextmanager
    async def _lease_agent(self, required: Optional[str]) -> AsyncIterator[Optional[Agent]]:
        """Hold an instance of an agent that can do ``required`` for the block.

        ``required`` is a role, else a capability. Among the registered agents that
        match, the one with the most free instances is used; the block waits for an
        instance when all are busy. Yields None when no agent matches.
        """
        candidates = (
            self._agent_registry.get(required)
            or self._capability_index.get(required)
            or []
        ) if required else []
        if not candidates:
            yield None
            return
        state = max((self._pools[agent.agent_id] for agent in candidates), key=PoolState.free)
        try:
            async with state.lease() as member:
                yield member
        finally:
            self._wake_workers()

    def get_agent(self, role: str) -> Optional[Agent]:
        """
        Get first agent by role.

        If multiple agents share the same role, returns the first registered agent.
        Use get_agents_by_capability() to query agents by capability tag.

        Args:
            role: Agent role identifier

        Returns:
            Agent instance or None if not found
        """
        agents = self._agent_registry.get(role, [])
        return agents[0] if agents else None

    def get_agents_by_capability(self, capability: str) -> List[Agent]:
        """
        Get all agents with a specific capability.

        Args:
            capability: Capability identifier

        Returns:
            List of agents with the capability (empty if none found)
        """
        return self._capability_index.get(capability, [])

    # ─────────────────────────────────────────────────────────────────
    # CAPABILITY INSPECTION
    # ─────────────────────────────────────────────────────────────────

    @property
    def capabilities(self) -> Set[str]:
        """
        Return the set of infrastructure capabilities available in this mesh.

        Populated at ``start()`` time based on what is reachable.
        Always accurate after the mesh has started.

        Common values:
            "workflow"          — WorkflowEngine ready
            "run_loops"         — Agent run() loops are active
            "peer_local"        — In-process PeerClient (always present)
            "peer_distributed"  — Redis-backed peer routing
            "peer_swim"         — SWIM/ZMQ cross-node routing
            "redis"             — Redis connected
            "blob"              — BlobStorage connected
            "auth"              — AuthenticationManager active
            "prometheus"        — Metrics server running
        """
        return frozenset(self._capabilities)

    def has_capability(self, cap: str) -> bool:
        """
        Check whether a specific infrastructure capability is active.

        Replaces the old ``mesh.mode == MeshMode.X`` pattern.

        Args:
            cap: Capability name (see ``mesh.capabilities`` for full list)

        Returns:
            True if the capability is active, False otherwise

        Example::

            if mesh.has_capability("redis"):
                # Use Redis-backed storage
            else:
                # Fall back to in-process
        """
        return cap in self._capabilities

    # ─────────────────────────────────────────────────────────────────
    # DELEGATION
    # ─────────────────────────────────────────────────────────────────

    async def delegate(
        self,
        to: str,
        task: str,
        context: Optional[Dict[str, Any]] = None,
        capability: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Delegate a task to another agent in the mesh by role or capability.

        This is the canonical inter-agent communication primitive.  Any agent
        whose generated code has access to ``mesh`` (injected by AutoAgent's
        sandbox namespace) can hand off work to a specialist agent and await
        a structured result — without knowing anything about the target's
        internal implementation.

        Resolution order:
            1. Exact role match  →  ``mesh.get_agent(to)``
            2. Capability match  →  ``mesh.get_agents_by_capability(capability or to)``
            3. ``ValueError`` if nothing found

        The task runs on an instance of the target held for it alone, from the
        target's pool; it waits for one if every instance is busy.

        Args:
            to:         Role name of the target agent (e.g. ``"coder"``).
            task:       Natural language task description passed to the agent.
            context:    Optional dict merged into the task payload under
                        ``"context"`` — use this to pass prior step outputs,
                        file paths, briefs, etc.
            capability: Fallback capability string if the role is not found.
                        Defaults to ``to`` when not specified.
            timeout:    Optional per-call timeout in seconds (currently advisory;
                        the target agent's own timeout governs actual execution).

        Returns:
            The raw dict returned by ``agent.execute_task()``.  Always contains
            at least ``{"status": "success"|"failure", ...}``.

        Raises:
            ValueError:  No agent with the given role or capability was found.
            RuntimeError: Target agent has no ``execute_task`` method.

        Example — from inside generated code or a service::

            result = await mesh.delegate(
                to="coder",
                task="Generate the Q2 investor deck as a branded PPTX",
                context={
                    "brief": team_brief,
                    "output_filename": "quarterly_report_q2.pptx",
                },
            )
            pptx_path = result["files_created"][0]

        Example — delegate to whichever agent has a specific capability::

            result = await mesh.delegate(
                to="any",
                capability="pdf_generation",
                task="Convert the attached HTML report to a branded PDF",
            )
        """
        # 1. Resolve the target: the role, else the capability, else ``to`` as a capability.
        required = to
        if to not in self._agent_registry and capability and capability in self._capability_index:
            required = capability

        payload: Dict[str, Any] = {"task": task}
        if context:
            payload["context"] = context

        # 2. Run on an instance of it held for this task alone.
        async with self._lease_agent(required) as agent:
            if agent is None:
                registered_roles = list(self._agent_registry.keys())
                raise ValueError(
                    f"mesh.delegate(): no agent found for role='{to}' "
                    f"or capability='{capability or to}'. "
                    f"Registered roles: {registered_roles}"
                )

            if not hasattr(agent, "execute_task"):
                raise RuntimeError(
                    f"mesh.delegate(): agent '{agent.agent_id}' (role={agent.role}) "
                    f"has no execute_task() method. It must inherit from AutoAgent."
                )

            self._logger.info(
                "mesh.delegate: %s → %s  task=%s",
                "caller", agent.agent_id, task[:80],
            )
            return await agent.execute_task(payload)

    async def run_task(
        self,
        agent: str = "",
        agent_role: str = "",
        task: str = "",
        context: Optional[Dict[str, Any]] = None,
        complexity: Optional[str] = None,
        on_behalf_of: Any = None,
    ) -> Dict[str, Any]:
        """
        Dispatch a single task to an agent by role.

        ``on_behalf_of`` (an ``OnBehalfOf``, ``Person`` or person key) is whom the
        task works for: their credentials, within their mandate, named on every record.

        This is the primary user-facing API for running a task on a specific
        agent.  It wraps ``delegate()`` with a friendlier signature and adds
        support for the ``complexity`` parameter (multi-tier model routing).

        Args:
            agent:      Agent role name (e.g. ``"researcher"``).
            agent_role: Alias for ``agent`` — used internally by WorkflowBuilder.
            task:       Natural language task description.
            context:    Optional dict merged into the task payload.
            complexity: Optional model tier hint: ``"nano"``, ``"standard"``,
                        or ``"heavy"``.  Passed through to the Kernel via
                        context so it selects the appropriate LLM model.

        Returns:
            The result dict from the agent's ``execute_task()`` — always
            contains at least ``{"status": "success"|"failure", ...}``.

        Example::

            result = await mesh.run_task(
                agent="analyst",
                task="Summarise the following paragraph in one sentence.",
                complexity="nano",
            )
        """
        role = agent or agent_role
        if not role:
            raise ValueError("run_task() requires 'agent' or 'agent_role'.")

        ctx = dict(context) if context else {}
        if complexity:
            ctx["complexity"] = complexity

        from jarviscore.core.envelope import caller_view

        from jarviscore.auth.principal import act_for

        with act_for(on_behalf_of):
            return caller_view(await self.delegate(to=role, task=task, context=ctx or None))

    # ─────────────────────────────────────────────────────────────────
    # YOUR USERS' ACCOUNTS
    # ─────────────────────────────────────────────────────────────────

    def _people_accounts(self):
        if self._auth_manager is None:
            raise RuntimeError(
                "No account can be connected: start the mesh with a Nexus gateway "
                "(NEXUS_GATEWAY_URL) or an auth_mode."
            )
        return self._auth_manager

    async def connect(
        self,
        provider: str,
        *,
        on_behalf_of: Any,
        return_url: Optional[str] = None,
        provider_scopes: Optional[List[str]] = None,
    ) -> Dict[str, str]:
        """Start connecting a person's ``provider`` account; returns ``auth_url`` to send them to.

        The person consents in their browser and lands on ``return_url``. From
        then on, work done ``on_behalf_of`` them finds the connection by itself.
        ``provider_scopes`` are the provider's OAuth scopes to ask for (default: the
        provider's registered ones), not your organisation's scopes. Returns
        ``{"auth_url": ..., "connection_id": ...}``. Raises ``RuntimeError`` when the
        mesh has no Nexus gateway (``NEXUS_GATEWAY_URL``) or ``auth_mode``.
        """
        from jarviscore.auth.principal import act_for, on_behalf_of as resolve

        principal = resolve(on_behalf_of)
        if principal is None:
            raise ValueError("connect() needs the person whose account this is")
        manager = self._people_accounts()
        with act_for(principal):
            connection_id, auth_url = await manager.begin_authentication(
                provider, scopes=provider_scopes, return_url=return_url,
            )
        return {"auth_url": auth_url, "connection_id": connection_id}

    async def connected(self, provider: str, *, on_behalf_of: Any) -> bool:
        """Whether the person has an active ``provider`` connection the agents can use."""
        from jarviscore.auth.principal import act_for, on_behalf_of as resolve

        principal = resolve(on_behalf_of)
        if principal is None:
            raise ValueError("connected() needs the person whose account this is")
        manager = self._people_accounts()
        with act_for(principal):
            return bool(await manager.discover(provider))

    # ─────────────────────────────────────────────────────────────────
    # DIAGNOSTICS
    # ─────────────────────────────────────────────────────────────────

    def get_diagnostics(self) -> Dict[str, Any]:
        """
        Get diagnostic information about the mesh and P2P connectivity.

        Useful for debugging P2P issues, monitoring mesh health,
        and understanding the current state of the distributed system.

        Returns:
            Dictionary containing:
            - local_node: This node's configuration and status
            - known_peers: List of discovered remote peers
            - local_agents: List of local agents with capabilities
            - connectivity_status: Overall health assessment
            - keepalive_status: Keepalive manager health (if P2P enabled)
            - swim_status: SWIM protocol status (if P2P enabled)
            - capability_map: Mapping of capabilities to agent IDs
            - llm_governor: Per-deployment calls in flight, waits and rate limits
            - pools: Members, busy members and limits of each elastic pool

        Example:
            diagnostics = mesh.get_diagnostics()
            print(f"Status: {diagnostics['connectivity_status']}")
            for peer in diagnostics['known_peers']:
                print(f"  {peer['role']} at {peer['node_id']}: {peer['status']}")
        """
        from jarviscore.execution import governor

        result = {
            "local_node": self._get_local_node_info(),
            "known_peers": self._get_peer_list(),
            "local_agents": self._get_local_agents_info(),
            "connectivity_status": self._assess_connectivity_status(),
            "llm_governor": governor.snapshot(),
            "pools": {
                agent_id: state.snapshot()
                for agent_id, state in self._pools.items() if state.declared
            },
        }

        # Add P2P-specific diagnostics if coordinator is available
        if self._p2p_coordinator:
            result["keepalive_status"] = self._get_keepalive_status()
            result["swim_status"] = self._get_swim_status()
            result["capability_map"] = self._get_capability_map()

        return result

    def _get_local_node_info(self) -> Dict[str, Any]:
        """Get local node information."""
        info = {
            "mode": self.mode.value,
            "started": self._started,
            "agent_count": len(self.agents)
        }

        if self._p2p_coordinator and self._p2p_coordinator.swim_manager:
            addr = self._p2p_coordinator.swim_manager.bind_addr
            if addr:
                info["bind_address"] = f"{addr[0]}:{addr[1]}"

        return info

    def _get_peer_list(self) -> List[Dict[str, Any]]:
        """Get list of known remote peers."""
        peers = []

        if self._p2p_coordinator:
            for agent in self._p2p_coordinator.list_remote_agents():
                peers.append({
                    "role": agent.get("role", "unknown"),
                    "agent_id": agent.get("agent_id", "unknown"),
                    "node_id": agent.get("node_id", "unknown"),
                    "capabilities": agent.get("capabilities", []),
                    "status": "connected"
                })

        return peers

    def _get_local_agents_info(self) -> List[Dict[str, Any]]:
        """Get information about local agents."""
        return [
            {
                "role": agent.role,
                "agent_id": agent.agent_id,
                "capabilities": list(agent.capabilities),
                "description": getattr(agent, 'description', ''),
                "has_peers": hasattr(agent, 'peers') and agent.peers is not None
            }
            for agent in self.agents
        ]

    def _assess_connectivity_status(self) -> str:
        """
        Assess overall connectivity status.

        Returns:
            "healthy" - P2P fully operational with peers
            "isolated" - No peers connected
            "degraded" - Some connectivity issues detected
            "not_started" - Mesh not yet started
            "local_only" - Not in distributed/p2p mode
        """
        if not self._started:
            return "not_started"

        if self.mode == MeshMode.AUTONOMOUS:
            return "local_only"

        if not self._p2p_coordinator:
            return "local_only"

        # Check SWIM health
        if self._p2p_coordinator.swim_manager:
            if not self._p2p_coordinator.swim_manager.is_healthy():
                return "degraded"

        # Check for connected peers
        remote_agents = self._p2p_coordinator.list_remote_agents()
        if not remote_agents:
            return "isolated"

        # Check keepalive health if available
        if hasattr(self._p2p_coordinator, 'keepalive_manager') and self._p2p_coordinator.keepalive_manager:
            health = self._p2p_coordinator.keepalive_manager.get_health_status()
            if health.get('circuit_state') == 'OPEN':
                return "degraded"

        return "healthy"

    def _get_keepalive_status(self) -> Optional[Dict[str, Any]]:
        """Get keepalive manager status."""
        if not self._p2p_coordinator:
            return None

        if hasattr(self._p2p_coordinator, 'keepalive_manager') and self._p2p_coordinator.keepalive_manager:
            return self._p2p_coordinator.keepalive_manager.get_health_status()

        return None

    def _get_swim_status(self) -> Optional[Dict[str, Any]]:
        """Get SWIM protocol status."""
        if not self._p2p_coordinator or not self._p2p_coordinator.swim_manager:
            return None

        return self._p2p_coordinator.swim_manager.get_status()

    def _get_capability_map(self) -> Dict[str, List[str]]:
        """Get the capability to agent_id mapping."""
        if not self._p2p_coordinator:
            return {}

        # Convert defaultdict to regular dict for serialization
        return dict(self._p2p_coordinator._capability_map)

    def __repr__(self) -> str:
        """String representation of mesh."""
        return (
            f"<Mesh mode={self.mode.value} "
            f"agents={len(self.agents)} "
            f"started={self._started}>"
        )


def _with_principal(context: Optional[Dict[str, Any]], value: Any) -> Optional[Dict[str, Any]]:
    """``context`` with whom the work is for, from ``on_behalf_of``: one source, never two."""
    from jarviscore.auth.principal import on_behalf_of

    principal = on_behalf_of(value)
    if principal is None:
        return context
    merged = dict(context or {})
    for key, value in (("acting_for", principal.person), ("mandate", principal.mandate),
                       ("scopes", principal.scopes)):
        if value is None:
            continue
        if key in merged and merged[key] != value:
            raise ValueError(f"context[{key!r}] and on_behalf_of disagree; pass whom the work is for once")
        merged[key] = value
    return merged
