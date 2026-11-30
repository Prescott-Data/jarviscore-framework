"""
JarvisCore Framework Configuration

Configuration can be provided via:
1. Environment variables / .env file (shared settings: LLM keys, Redis URL, storage)
2. Direct config dictionary passed to Mesh (always takes precedence)

Per-process P2P settings (bind_port, bind_host, seed_nodes) use the JARVISCORE_
prefix so they never collide with env vars read by the swim package at import time.
For multi-node deployments these should be set explicitly in each Mesh config dict
or as per-process env vars — not in a shared .env file.

    # Recommended: explicit per-process config dict
    mesh = Mesh(mode="distributed", config={
        'bind_host': '0.0.0.0',
        'bind_port': 7949,
        'seed_nodes': '127.0.0.1:7949',
    })

    # Alternative: per-process env vars (set at launch, not in .env)
    JARVISCORE_BIND_PORT=7949 python research_synthesizer.py
    JARVISCORE_BIND_PORT=7946 python research_node_1.py
"""
from typing import Dict, Optional
from pydantic import Field
from pydantic_settings import BaseSettings

from .paths import runtime_path


class Settings(BaseSettings):
    """
    Framework configuration with zero-config defaults.

    P2P bind settings use JARVISCORE_ prefixed env vars to avoid collisions
    with the swim package which reads BIND_PORT/BIND_HOST from the environment
    at import time. All other settings retain their standard names.
    """

    # === P2P Settings ===
    # Read from JARVISCORE_* env vars — never from bare BIND_PORT/BIND_HOST
    # which the swim package may populate from .env at import time.
    # For multi-node: always pass bind_port explicitly in Mesh config dict.
    node_name: str = Field("jarviscore-node", validation_alias="jarviscore_node_name")
    bind_host: str = Field("127.0.0.1",       validation_alias="jarviscore_bind_host")
    bind_port: int = Field(7946,              validation_alias="jarviscore_bind_port")
    seed_nodes: str = Field("",               validation_alias="jarviscore_seed_nodes")
    # Comma-separated "host:port,host:port"
    p2p_enabled: bool = True
    zmq_port_offset: int = 1000
    transport_type: str = "hybrid"  # udp, tcp, or hybrid

    # === Keepalive Settings ===
    keepalive_enabled: bool = True
    keepalive_interval: int = 90  # seconds
    keepalive_timeout: int = 10
    activity_suppress_window: int = 60

    # === Execution Settings ===
    max_retries: int = 3
    max_repair_attempts: int = 3
    execution_timeout: int = 300  # seconds

    # === Sandbox Settings ===
    sandbox_mode: str = "local"  # "local" or "remote"
    sandbox_service_url: Optional[str] = None  # URL for remote sandbox
    allow_unsafe_local_execution: bool = False

    # === Storage Settings ===
    # Runtime artifacts are consolidated under ./.jarviscore/
    log_directory: str = runtime_path("logs")

    # === LLM Configuration ===
    llm_timeout: float = 120.0
    # Connecting (TCP + TLS) gets its own short limit; the SDK retries a failed connect.
    llm_connect_timeout: float = 10.0
    # Seconds an idle provider connection is kept for the next call. The SDKs
    # default to 5 s, shorter than the tool work between agent turns, so most
    # calls paid a new TCP + TLS handshake (about 1 s to a distant region).
    llm_keepalive_seconds: float = 120.0
    # Open the primary provider's connection while an agent starts, so its
    # first call does not pay the handshake.
    llm_prewarm: bool = True
    # Sampling temperature for calls that name none. Unset by default: providers that take
    # sampling parameters are sent 0.7, and a Claude model is sent none (current ones refuse
    # them). Set it to send this value to every provider that takes one.
    llm_temperature: Optional[float] = None
    # Output cap when a caller passes none. Reasoning deployments bill hidden
    # reasoning against it, so a low cap returns empty or truncated completions.
    llm_default_max_tokens: int = 4000
    # Max concurrent LLM calls across the whole process (0 = unlimited).
    # Set to match your deployment's RPM ÷ expected_avg_call_seconds.
    # e.g. RPM=60, avg_latency=5s → 60/12 = 5 concurrent max.
    # Prevents thundering-herd 429s in multi-agent deployments.
    llm_max_concurrent: int = 0  # 0 = unlimited (backward-compatible default)
    # 429 retry backoff: max retries before giving up on a rate-limited provider.
    # Delay formula: min(base_delay * 2^attempt, 60s).
    llm_max_retries_429: int = 4
    llm_429_base_delay: float = 2.0
    # Provider governor: paces calls per deployment before they are sent.
    # Calls in flight start at llm_initial_concurrency and grow while the provider
    # keeps up; a 429 or near-empty rate-limit headers halve them. Known limits,
    # e.g. LLM_LIMITS='{"azure:gpt-5.2-chat": {"rpm": 3000, "tpm": 1000000}}',
    # are enforced in a 60 s window shared through Redis by every process.
    llm_governor_enabled: bool = True
    llm_limits: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    llm_initial_concurrency: int = 8
    llm_concurrency_ceiling: int = 256
    # Share of a deployment's calls in flight held back from bulk work.
    llm_bulk_reserve: float = 0.15
    # Output allowance for calls that do not pass max_tokens. Reasoning models
    # bill hidden reasoning against it; declare their ceilings below instead.
    llm_default_max_tokens: int = 4000
    # Declared completion-token ceiling per model or deployment name, e.g.
    # LLM_MODEL_OUTPUT_LIMITS='{"gpt-5.2-chat": 32000}' (it must leave room in the model's
    # context window, LLM_MODEL_CONTEXT_WINDOWS). Declared models get
    # their full ceiling, bounded by the remaining workflow budget.
    llm_model_output_limits: Dict[str, int] = Field(default_factory=dict)
    # Declared context window per model or deployment name, in tokens, e.g.
    # LLM_MODEL_CONTEXT_WINDOWS='{"gemini-2.5-pro": 1048576}'. An agent keeps everything
    # it has done in a step in view while it fits this; an undeclared model is given
    # llm_default_context_window.
    llm_model_context_windows: Dict[str, int] = Field(default_factory=dict)
    llm_default_context_window: int = 128_000
    # Declared reasoning level per model or deployment name ("low", "medium", "high"), e.g.
    # LLM_MODEL_REASONING_LEVELS='{"gemini-3-pro": "low"}'. It is sent with every call
    # to that model: as Gemini's thinking level on the Gemini and Vertex AI providers, and
    # as the standard reasoning effort on an OpenAI-style endpoint (Azure, or a gateway
    # that fronts other providers), and as Claude's effort. A call or role may name its own level
    # (generate(reasoning=...), kernel_role_profiles), which wins; only a model declared here takes
    # one. An undeclared model is sent none and decides for itself.
    llm_model_reasoning_levels: Dict[str, str] = Field(default_factory=dict)
    # The most a model may be asked of tool use, per model or deployment name: "auto" for
    # a model that refuses forced tool use (Claude Opus 5.5, Sonnet 5.5, Fable and Mythos
    # 5.1 and 5.2 answer a required tool choice with a 400), e.g.
    # LLM_MODEL_TOOL_CHOICE='{"claude-opus-5-5": "auto"}'. A required tool choice is then
    # sent as auto. An undeclared model is sent what the call asks for.
    llm_model_tool_choice: Dict[str, str] = Field(default_factory=dict)
    # Whether a model takes sampling parameters (temperature), per model or deployment name:
    # false for one that refuses them (Claude Opus 4.7 and later, the 5 family, Fable and
    # Mythos answer a temperature with a 400), e.g. LLM_MODEL_SAMPLING='{"claude-opus-5-5":
    # false}'. Such a model is sent no temperature, even when the call names one (the mesh
    # planner and the classifier ask for 0). An undeclared model is sent what the call asks.
    llm_model_sampling: Dict[str, bool] = Field(default_factory=dict)
    # Price per 1M tokens for models the built-in table lacks, or to override it, e.g.
    # LLM_PRICES='{"gpt-5.6-luna": {"input": 1.25, "output": 10.0, "cached": 0.125}}'.
    llm_prices: Dict[str, Dict[str, float]] = Field(default_factory=dict)

    # JarvisCore launch promotion. This is a revocable Prescott entitlement
    # token, never an upstream model-provider API key. The endpoint and model
    # alias are fixed module constants in jarviscore.promo, not configuration.
    promo_token: Optional[str] = Field(None, validation_alias="JARVISCORE_PROMO_TOKEN")
    promo_raw_artifact_dir: str = Field(
        runtime_path("traces", "promo_calls"),
        validation_alias="JARVISCORE_PROMO_RAW_ARTIFACT_DIR",
    )

    # Any decision model: 'module:callable' returning a DecisionClient.
    # When unset, TypeSafe Jev is used if TYPESAFE_API_KEY is configured.
    decision_client_factory: Optional[str] = Field(None, validation_alias="DECISION_CLIENT_FACTORY")

    # TypeSafe Jev decision model. Separate from generation providers because
    # System One returns typed judgments rather than text completions.
    typesafe_api_key: Optional[str] = Field(None, validation_alias="TYPESAFE_API_KEY")
    typesafe_model: str = Field("jev-latest", validation_alias="TYPESAFE_DEFAULT_MODEL")
    typesafe_base_url: Optional[str] = Field(None, validation_alias="TYPESAFE_BASE_URL")
    typesafe_timeout: float = Field(10.0, validation_alias="TYPESAFE_TIMEOUT")
    typesafe_input_cost_per_million_usd: float = Field(
        0.042,
        validation_alias="TYPESAFE_INPUT_COST_PER_MILLION_USD",
    )



    # Claude
    claude_api_key: Optional[str] = None
    claude_endpoint: Optional[str] = None
    claude_model: str = "claude-sonnet-4"
    # The model asked once more when a Claude model's safety classifier declines a request
    # (stop_reason "refusal"; benign work trips the classifiers too). Unset: the declined
    # turn is returned as it is, and recorded. e.g. CLAUDE_REFUSAL_FALLBACK_MODEL=claude-opus-4-8
    claude_refusal_fallback_model: Optional[str] = None
    anthropic_api_key: Optional[str] = None  # Alias for claude_api_key

    # Azure OpenAI
    azure_api_key: Optional[str] = None
    azure_openai_key: Optional[str] = None  # Alias
    azure_endpoint: Optional[str] = None
    azure_openai_endpoint: Optional[str] = None  # Alias
    azure_deployment: str = "gpt-4o"
    azure_api_version: str = "2024-10-21"
    # Off by default: content-filter hits should be visible failures unless
    # an application explicitly opts into provider-specific prompt repair.
    azure_content_filter_repair_enabled: bool = False

    # Gemini (API Key auth)
    gemini_api_key: Optional[str] = None
    gemini_model: str = "gemini-2.0-flash"
    gemini_temperature: float = 0.1
    gemini_timeout: float = 30.0

    # Vertex AI (GCP-native Gemini via Application Default Credentials)
    vertex_ai_enabled: bool = False
    vertex_ai_project: Optional[str] = None
    vertex_ai_location: str = "us-central1"
    vertex_ai_model: str = "gemini-2.5-flash"

    # vLLM
    llm_endpoint: Optional[str] = None
    vllm_endpoint: Optional[str] = None  # Alias
    llm_model: str = "default"

    # === Redis ===
    redis_url: Optional[str] = None  # redis://host:port/db (takes precedence)
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: Optional[str] = None
    redis_db: int = 0
    redis_context_ttl_days: int = 7
    redis_max_step_output_bytes: int = 10 * 1024 * 1024

    # === Blob Storage ===
    storage_backend: str = "local"  # "local", "azure", or "redis" (uses REDIS_URL)
    storage_base_path: str = runtime_path("blob_storage")
    storage_redis_max_blob_bytes: int = 32 * 1024 * 1024  # per file, with storage_backend="redis"
    azure_storage_connection_string: Optional[str] = None
    azure_storage_container: str = "jarviscore"

    # === Telemetry ===
    telemetry_enabled: bool = True
    telemetry_trace_dir: str = runtime_path("traces")
    prometheus_enabled: bool = False
    prometheus_port: int = 9090

    # === Kernel (internal to AutoAgent) ===
    kernel_max_turns: int = 30
    kernel_max_total_tokens: int = 80000
    kernel_thinking_budget: int = 56000
    kernel_action_budget: int = 24000
    kernel_wall_clock_ms: int = 180000
    kernel_router_provider: str = "llm"
    # Let the router answer a task that needs no role (no tools, data or effects)
    # in the same call, when it runs on the model the communicator would use.
    kernel_router_may_answer: bool = True

    # === Control and evidence ===
    # How provider calls are decided on before they leave: "off" (not decided or
    # recorded), "report" (decided and recorded, never refused) or "strict"
    # (refused before any I/O when policy says so).
    control_mode: str = "report"
    # Deployment rules (JSON or YAML) that refuse more, or lift a built-in refusal.
    control_policy_path: Optional[str] = None
    # Where the hash-linked journal of decisions and provider calls is written;
    # "off" writes none.
    journal_dir: Optional[str] = runtime_path("journal")
    # What each agent run keeps for replay beside the journal: "full" (model calls,
    # gate and tool results, content-addressed; the chain holds their digests),
    # "digests" (digests only: verifiable, not replayable) or "off".
    journal_capture: str = "full"
    # Days replay content is kept after its last use; older content is erased in the
    # background (the chain holds digests, so verify still passes). 0 keeps it all.
    journal_content_days: int = 30
    # Seconds an idle provider connection is kept for the next call (TLS reuse).
    nexus_keepalive_seconds: float = 120.0
    # Keys approval assertions are verified with: one key (key id "default"), or
    # a JSON map of key id to key for rotation. Hold the same on the backend that
    # signs them after its own sign-in (control.approvals.sign_assertion).
    approval_assertion_key: Optional[str] = None
    approval_assertion_keys: Dict[str, str] = {}
    typesafe_router_min_confidence: float = 0.5
    task_complexity_provider: str = "llm"
    typesafe_complexity_min_confidence: float = 0.5
    rag_decision_provider: str = "vector"
    rag_typesafe_max_concurrent: int = 4
    rag_typesafe_injection_max: float = 0.70
    rag_typesafe_contradicts_min: float = 0.70
    rag_typesafe_relevant_min: float = 0.45
    rag_typesafe_evidence_min: float = 0.55

    # === Workflow orchestration ===
    # Max seconds the coordinator waits for a step (local dependency gates and
    # remote-claimed steps). Override per workflow via mesh.workflow(timeout_per_step=...)
    # or per step via the step dict's "timeout" key (issue #137).
    workflow_step_timeout: float = 300.0

    # === LLM Model Routing ===
    # Azure OpenAI deployments for kernel subagent routing.
    #
    # Two-tier (default — always works):
    #   coding_model  → CoderSubAgent (code generation)
    #   task_model    → Researcher, Communicator, Browser
    #
    # Multi-tier (optional — pass complexity= in workflow task dicts):
    #   task_model_nano     → fast + cheap  (classify, summarise, route)
    #   task_model_standard → general tasks (default when complexity unset)
    #   task_model_heavy    → deep reasoning, long context, planning
    #
    # Example usage in workflow:
    #   {"agent": "researcher", "task": "...", "complexity": "heavy"}
    #
    # Falls back to task_model when a tier-specific setting is not configured.
    coding_model: str = "dromos-gpt-4.1"       # Heavy lifting: code gen (GPT-4.1)
    task_model: str = "gpt-4o"                 # General: research, communication
    task_model_nano: Optional[str] = None      # TASK_MODEL_NANO — fast/cheap tier
    task_model_standard: Optional[str] = None  # TASK_MODEL_STANDARD — default tier
    task_model_heavy: Optional[str] = None     # TASK_MODEL_HEAVY — deep reasoning
    # Legacy aliases (still work if set)
    claude_task_model: str = ""
    claude_coding_model: str = ""

    # === Mailbox ===
    mailbox_max_messages: int = 100
    mailbox_poll_interval: float = 0.5

    # === Function Registry ===
    registry_verified_threshold: int = 1
    registry_golden_threshold: int = 5
    registry_max_cache_size: int = 500

    # === Human-in-the-Loop ===
    hitl_enabled: bool = False
    hitl_max_confidence: float = 0.8
    hitl_min_risk_score: float = 0.7
    #: Who responds to escalations (comma-separated), e.g. "ops-oncall,finance-approver".
    hitl_targets: str = "reviewer"

    # === Auth / Nexus ===
    # Nexus is the ONLY auth path — there is no dev-mode bypass.
    # All credential types (OAuth, api_key, basic_auth) go through Nexus.
    # Set NEXUS_GATEWAY_URL to enable any connected-app functionality.
    nexus_gateway_url: Optional[str] = None  # NEXUS_GATEWAY_URL — required for connected apps
    nexus_gateway_api_key: Optional[str] = None  # NEXUS_GATEWAY_API_KEY — sent as X-API-Key; `jarviscore nexus init` writes it for the local stack
    nexus_return_url: str = "http://localhost:8000/oauth/callback"  # Broker redirects here after consent
    nexus_default_user_id: str = "jarviscore-agent"
    nexus_enabled: Optional[bool] = None  # NEXUS_ENABLED — explicit override; None = auto-detect from nexus_gateway_url
    auth_strategy_cache_ttl: int = 300   # Seconds before re-fetching strategy from Gateway
    auth_flow_timeout: int = 300         # Max seconds to wait for OAuth consent
    auth_poll_interval: float = 2.0      # Seconds between Gateway status polls
    auth_open_browser: bool = True       # Try to open system browser for OAuth flows

    # === Memory / Athena ===
    # Athena is the ONLY persistent memory path — STM, MTM, and LTM graph.
    # When ATHENA_URL is not set, JarvisCore falls back to Redis-only episodic +
    # Blob LTM (EpisodicLedger + LongTermMemory). Setting ATHENA_URL upgrades
    # all agents to full three-tier memory automatically.
    athena_url: Optional[str] = None           # ATHENA_URL — e.g. http://localhost:8080
    athena_tenant_id: str = "default"          # Namespace for multi-tenant Athena deployments
    athena_http_timeout: float = 10.0           # Seconds before Athena HTTP call times out
    athena_session_ttl_days: int = 30           # How long session_id is cached in Redis
    athena_api_key: Optional[str] = None         # Optional Athena X-API-Key credential
    athena_jwt_token: Optional[str] = None       # Optional Athena X-JWT-Token credential
    athena_outbox_max_events: int = 1000         # Queued writes before the oldest is dropped
    athena_write_max_attempts: int = 4           # Tries per write, only used when deduplicating
    athena_breaker_threshold: int = 3            # Consecutive failures before the breaker opens
    athena_breaker_cooldown_seconds: float = 30.0  # Wait before one probe call is let through
    # Only enable when the Athena deployment deduplicates on the idempotency key
    # JarvisCore attaches: without it, a retry stores the same event twice.
    athena_deduplicates_writes: bool = False


    # === Browser ===
    browser_enabled: bool = False
    browser_headless: bool = True
    browser_default_viewport: str = "1280x720"
    # Model for BrowserSubAgent. Must be a CUA (Computer Use Agent) model or
    # at minimum a multimodal model capable of processing screenshots.
    # Recommended:
    #   Gemini:     gemini-2.5-computer-use  (native CUA, built on Gemini 2.5 Pro)
    #   OpenAI:     gpt-5.4-mini             (native CUA, computer-use capable)
    #   Fallback:   any multimodal model (gpt-4o, gemini-2.5-flash) — vision required
    # Falls back to task_model_standard when not set (which may not be CUA-capable).
    browser_model: Optional[str] = None  # BROWSER_MODEL
    # Root for persistent browser profiles. Each tenant named by the mesh's
    # memory_scope_field keeps its own logins here across runs; unset = fresh
    # browser every run.
    browser_profile_dir: Optional[str] = None  # BROWSER_PROFILE_DIR
    # CDP endpoint of a browser the person already has open (shared browser).
    browser_control_url: Optional[str] = None  # BROWSER_CONTROL_URL
    # Locale and IANA timezone the browser presents; match them to the egress
    # proxy's region. Unset = the host's.
    browser_locale: Optional[str] = None  # BROWSER_LOCALE, e.g. en-GB
    browser_timezone: Optional[str] = None  # BROWSER_TIMEZONE, e.g. Europe/London

    # === Egress ===
    # The developer's own proxy for browser traffic and the pages the researcher
    # reads, e.g. http://user-session-{session}:pass@gw.provider.example:7000.
    # {session} becomes a stable id per tenant or workflow (sticky exit IP).
    egress_proxy_url: Optional[str] = None  # EGRESS_PROXY_URL
    # Comma-separated hosts that go direct (loopback always does), e.g. searxng,.internal
    egress_proxy_bypass: Optional[str] = None  # EGRESS_PROXY_BYPASS

    # === Search Providers ===
    # Gemini Grounded Search (primary): set GEMINI_API_KEY or GOOGLE_CLOUD_PROJECT
    gemini_api_key: Optional[str] = None
    gemini_grounding_api_key: Optional[str] = None
    gemini_grounding_model: str = "gemini-2.5-flash"
    google_cloud_project: Optional[str] = None
    google_cloud_location: str = "global"

    # Serper (secondary Google Search via serper.dev, optional)
    serper_api_key: Optional[str] = None


    # === Logging ===
    log_level: str = "INFO"

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False
        extra = "ignore"


def get_config_from_dict(config_dict: Optional[dict] = None) -> dict:
    """
    Get configuration from dictionary or environment.

    Args:
        config_dict: Optional configuration dictionary

    Returns:
        Configuration dictionary with defaults applied
    """
    # Load from environment first
    try:
        base_config = settings.model_dump()
    except Exception:
        # If pydantic fails, use manual defaults
        base_config = {}

    # Override with provided config
    if config_dict:
        base_config.update(config_dict)

    return base_config


# Global settings instance - loads from .env automatically
settings = Settings()
