"""
Unified LLM Client - All providers in one file with zero-config setup
Supports: JarvisCore promotion, vLLM, Azure OpenAI, Gemini, Vertex AI, Claude
"""
import asyncio
import aiohttp
import functools
import httpx
import inspect
import json
import logging
import random
import re
import time
import weakref
from typing import Optional, Dict, List, Any, Tuple
from enum import Enum

from jarviscore.context.context_manager import ContextManager
from jarviscore.execution import multimodal, native_tools
from jarviscore.execution.governor import current_lane, process_governor, retry_after_seconds
from jarviscore.config.paths import runtime_path
from jarviscore.promo import PROMO_MODEL
from jarviscore.auth.spending import PersonCharge
from jarviscore.orchestration.budget import (
    ProviderUnavailable,
    current_workflow_budget,
    is_provider_outage,
)

logger = logging.getLogger(__name__)

# A provider response is a foreign object graph: it can nest without end, hold a
# back-reference to its own client, or synthesise attributes on access. Traversal
# is bounded so serializing the evidence can never outlive the call it describes.
_METADATA_MAX_DEPTH = 6
_TOKEN_COUNTER = ContextManager()
# Context taken for a model whose window nobody declared (LLM_DEFAULT_CONTEXT_WINDOW).
UNDECLARED_CONTEXT_WINDOW = 128_000


def _model_dump(value: Any) -> Optional[Dict[str, Any]]:
    """Return a pydantic dump only when it actually yields a mapping."""
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return None
    try:
        dumped = dump(mode="json")
    except Exception:  # noqa: BLE001 - telemetry must not break the generation it describes
        return None
    return dumped if isinstance(dumped, dict) else None


def _metadata_value(value: Any, _depth: int = 0, _seen: frozenset = frozenset()) -> Any:
    """Serialize selected SDK completion fields, not the full provider response."""
    # Enums first: SDK enums such as google-genai's FinishReason are str-enums, and str()
    # of one is "FinishReason.STOP", not its value.
    if isinstance(value, Enum):
        return _metadata_value(value.value, _depth, _seen)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if _depth >= _METADATA_MAX_DEPTH or id(value) in _seen:
        return repr(value)
    seen = _seen | {id(value)}
    if isinstance(value, dict):
        return {str(key): _metadata_value(item, _depth + 1, seen) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_metadata_value(item, _depth + 1, seen) for item in value]
    dumped = _model_dump(value)
    if dumped is not None:
        return _metadata_value(dumped, _depth + 1, seen)
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, dict):
        return _metadata_value(attributes, _depth + 1, seen)
    return repr(value)


def _responses_only(deployment: str) -> bool:
    """Codex deployments (gpt-5.x-codex) are Responses-API-only on Azure."""
    return "codex" in (deployment or "").lower()


def _function_calls(tool_calls: Any) -> list[dict[str, str]]:
    """Chat Completions tool calls as plain id/name/arguments records."""
    calls = []
    for call in tool_calls or []:
        function = getattr(call, "function", None)
        if function is None and isinstance(call, dict):
            function = call.get("function") or {}
        get = (lambda key: function.get(key)) if isinstance(function, dict) else (
            lambda key: getattr(function, key, None)
        )
        call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
        calls.append({
            "id": str(call_id or ""),
            "name": str(get("name") or ""),
            "arguments": str(get("arguments") or ""),
        })
    return calls


def _claude_declined(message: Any, model: str) -> Optional[Dict[str, Any]]:
    """The decline a finished Claude message carries, or None.

    A safety classifier's decline is ``stop_reason: "refusal"`` with ``stop_details``
    naming a category. A streamed reply's final message carries the same two fields, so
    this reads either.
    """
    if getattr(message, "stop_reason", None) != "refusal":
        return None
    details = getattr(message, "stop_details", None)
    if isinstance(details, dict):
        category = details.get("category")
    else:
        category = getattr(details, "category", None)
    return {"model": model, "category": category}


def _completion_fields(finish_reason: Any, **metadata: Any) -> dict[str, Any]:
    """Expose the native reason and retain provider-specific completion evidence."""
    reason = _metadata_value(finish_reason)
    return {
        "finish_reason": reason,
        "provider_metadata": _metadata_value({"finish_reason": reason, **metadata}),
    }

# ─── Global LLM concurrency limiter ──────────────────────────────────────────
# Shared across ALL UnifiedLLMClient instances in the process.
# Prevents thundering-herd 429s when many agents fire LLM calls simultaneously.
# Value is set once at first client construction from LLM_MAX_CONCURRENT env var
# (0 = unlimited). Applications should not touch this directly.
_LLM_SEMAPHORE: Optional[asyncio.Semaphore] = None
_LLM_SEMAPHORE_LIMIT: int = 0  # 0 = not yet initialised


def _get_llm_semaphore(max_concurrent: int) -> Optional[asyncio.Semaphore]:
    """Return (and lazily create) the process-wide LLM concurrency semaphore."""
    global _LLM_SEMAPHORE, _LLM_SEMAPHORE_LIMIT
    if max_concurrent <= 0:
        return None  # unlimited — no semaphore needed
    if _LLM_SEMAPHORE is None or _LLM_SEMAPHORE_LIMIT != max_concurrent:
        _LLM_SEMAPHORE = asyncio.Semaphore(max_concurrent)
        _LLM_SEMAPHORE_LIMIT = max_concurrent
        logger.info(
            "LLM concurrency limiter active: max %d concurrent calls "
            "(set LLM_MAX_CONCURRENT=0 to disable)",
            max_concurrent,
        )
    return _LLM_SEMAPHORE


# Try importing optional LLM SDKs
try:
    from google import genai
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False
    logger.debug("Gemini SDK not available (pip install google-genai)")

try:
    from openai import AsyncAzureOpenAI, DefaultAsyncHttpxClient
    AZURE_AVAILABLE = True
except ImportError:
    AZURE_AVAILABLE = False
    logger.debug("Azure OpenAI SDK not available (pip install openai)")

try:
    from anthropic import Anthropic, DefaultHttpxClient as AnthropicHttpxClient
    CLAUDE_AVAILABLE = True
except ImportError:
    CLAUDE_AVAILABLE = False
    logger.debug("Claude SDK not available (pip install anthropic)")


def _connection_limits(config: Dict[str, Any]) -> httpx.Limits:
    """The provider SDKs' pool limits, with idle connections kept for the next call."""
    return httpx.Limits(
        max_connections=1000,
        max_keepalive_connections=100,
        keepalive_expiry=float(config.get("llm_keepalive_seconds", 120.0)),
    )


@functools.lru_cache(maxsize=None)
def _anthropic_takes_tool_choice() -> bool:
    if not CLAUDE_AVAILABLE:
        return False
    return "tool_choice" in inspect.signature(Anthropic(api_key="probe").messages.create).parameters


@functools.lru_cache(maxsize=None)
def _genai_threads_function_calls() -> bool:
    """JSON-schema declarations and thought signatures, which tool turns need."""
    if not GEMINI_AVAILABLE:
        return False
    from google.genai import types

    return (
        "parameters_json_schema" in types.FunctionDeclaration.model_fields
        and "thought_signature" in types.Part.model_fields
        and "id" in types.FunctionCall.model_fields
    )


class LLMProvider(Enum):
    """Available LLM providers."""
    PROMO = "promo"
    VLLM = "vllm"
    AZURE = "azure"
    GEMINI = "gemini"
    VERTEX_AI = "vertex_ai"
    CLAUDE = "claude"


# Token pricing per 1M tokens (updated 2025)
TOKEN_PRICING = {
    # Azure OpenAI models
    "gpt-4o": {"input": 2.50, "output": 10.00, "cached": 1.25},
    "gpt-4.1": {"input": 2.00, "output": 8.00, "cached": 0.50},
    "dromos-gpt-4.1": {"input": 2.00, "output": 8.00, "cached": 0.50},
    "o1": {"input": 15.00, "output": 60.00, "cached": 7.50},
    "o3": {"input": 10.00, "output": 40.00, "cached": 2.50},
    "gpt-4": {"input": 30.00, "output": 60.00, "cached": 15.00},
    "gpt-3.5-turbo": {"input": 0.50, "output": 1.50, "cached": 0.25},
    # Google Gemini models
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40, "cached": 0.03},
    "gemini-1.5-pro": {"input": 1.25, "output": 5.00, "cached": 0.31},
    "gemini-1.5-flash": {"input": 0.10, "output": 0.30, "cached": 0.03},
    # Vertex AI (same models, same pricing — accessed via ADC instead of API key)
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60, "cached": 0.04},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00, "cached": 0.31},
    "gemini-3.1-pro": {"input": 1.25, "output": 10.00, "cached": 0.31},
    "gemini-3.1-pro-preview": {"input": 1.25, "output": 10.00, "cached": 0.31},
    # Anthropic Claude models
    "claude-opus-4": {"input": 15.00, "output": 75.00, "cached": 3.75},
    "claude-sonnet-4": {"input": 3.00, "output": 15.00, "cached": 0.75},
    "claude-haiku-3.5": {"input": 1.00, "output": 5.00, "cached": 0.25},
    # Claude 4.7 and later (Anthropic first-party rates; cached = cache reads)
    "claude-fable-5-2": {"input": 8.00, "output": 40.00, "cached": 0.20},
    "claude-mythos-5-2": {"input": 8.00, "output": 40.00, "cached": 0.20},
    "claude-fable-5-1": {"input": 10.00, "output": 50.00, "cached": 0.25},
    "claude-mythos-5-1": {"input": 10.00, "output": 50.00, "cached": 0.25},
    "claude-fable-5": {"input": 10.00, "output": 50.00, "cached": 1.00},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cached": 0.20},
    "claude-opus-5": {"input": 5.00, "output": 25.00, "cached": 0.50},
    "claude-opus-4-8": {"input": 5.00, "output": 25.00, "cached": 0.50},
    "claude-opus-4-7": {"input": 5.00, "output": 25.00, "cached": 0.50},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cached": 0.10},
    "claude-sonnet-5": {"input": 2.00, "output": 10.00, "cached": 0.20},
    # Prompts up to 100K tokens; longer ones bill at $0.50 / $2.50 (declare in LLM_PRICES).
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cached": 0.01},
}

_DEFAULT_PRICING = {"input": 3.0, "output": 15.0}
_UNPRICED_WARNED: set = set()


def _call_cost(
    model: str, input_tokens: int, output_tokens: int, cached_tokens: int = 0,
    default: Optional[Dict[str, float]] = None,
) -> Tuple[float, str]:
    """A call's cost in USD and where its price came from: declared, builtin or default."""
    from jarviscore.config import settings

    declared = (getattr(settings, "llm_prices", None) or {}).get(model)
    if declared:
        pricing, source = declared, "declared"
    elif model in TOKEN_PRICING:
        pricing, source = TOKEN_PRICING[model], "builtin"
    else:
        pricing, source = default or _DEFAULT_PRICING, "default"
        if model not in _UNPRICED_WARNED:
            _UNPRICED_WARNED.add(model)
            logger.warning(
                "No price is known for model %r; its costs are estimates at $%s/$%s per 1M "
                "input/output tokens. Declare its real price in LLM_PRICES.",
                model, pricing["input"], pricing["output"],
            )
    cached = min(max(int(cached_tokens or 0), 0), int(input_tokens or 0))
    cached_rate = pricing.get("cached", pricing["input"])
    cost = (
        (int(input_tokens or 0) - cached) * pricing["input"]
        + cached * cached_rate
        + int(output_tokens or 0) * pricing["output"]
    ) / 1_000_000
    return cost, source


class UnifiedLLMClient:
    """
    Zero-config LLM client with automatic provider detection and fallback.

    The framework auto-detects configured providers. Promotional access is
    selected first and fails explicitly. Developer-configured providers retain
    their existing fallback behavior.

    Example:
        client = UnifiedLLMClient()
        response = await client.generate("Write Python code to add 2+2")
        # Framework automatically picks best available provider
    """

    def __init__(self, config: Optional[Dict] = None):
        """
        Initialize LLM client with zero-config defaults.

        Args:
            config: Optional config dict. If None, auto-detects from environment via Pydantic.
        """
        # Load from Pydantic settings first
        from jarviscore.config import settings

        # Merge: Pydantic settings as base, config dict as override
        self.config = settings.model_dump()
        if config:
            self.config.update(config)

        # Provider clients
        self.vllm_endpoint = None
        self.promo_client = None
        self.azure_client = None
        self._azure_http = None
        self.gemini_client = None
        self.vertex_ai_client = None
        self.claude_client = None
        # One vLLM session per event loop (see _vllm_session): a session per
        # call paid a handshake on every completion, and a session is bound to its loop.
        self._vllm_sessions: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession]" = (
            weakref.WeakKeyDictionary()
        )
        self._warm_task: Optional[asyncio.Task] = None

        # Provider order (tries in this sequence)
        self.provider_order = []

        # Initialize all available providers
        self._setup_providers()

        logger.info(f"LLM Client initialized with providers: {[p.value for p in self.provider_order]}")

        self._governor = (
            process_governor(self.config)
            if self.config.get("llm_governor_enabled", True) else None
        )
        # The governor enforces LLM_MAX_CONCURRENT as its ceiling, across event loops.
        self._semaphore = (
            None if self._governor is not None
            else _get_llm_semaphore(int(self.config.get("llm_max_concurrent", 0)))
        )

    async def _observe_azure_response(self, response) -> None:
        """Feed every Azure response's rate-limit headers to its deployment's governor."""
        governor = getattr(self, "_governor", None)
        if governor is None:
            return
        parts = response.request.url.path.split("/")
        if "deployments" in parts and parts.index("deployments") + 1 < len(parts):
            deployment = parts[parts.index("deployments") + 1]
            governor.deployment(f"azure:{deployment}").observe_headers(response.headers)

    def _deployment_key(self, provider: "LLMProvider", model: Optional[str]) -> str:
        served = model or {
            LLMProvider.PROMO: PROMO_MODEL,
            LLMProvider.AZURE: self.config.get("azure_deployment", "gpt-4o"),
            LLMProvider.CLAUDE: self.config.get("claude_model"),
            LLMProvider.GEMINI: self.config.get("gemini_model"),
            LLMProvider.VERTEX_AI: self.config.get("vertex_ai_model"),
            LLMProvider.VLLM: self.config.get("llm_model"),
        }.get(provider)
        return f"{provider.value}:{served or 'default'}"

    def _vllm_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        sessions = getattr(self, "_vllm_sessions", None)
        if sessions is None:
            sessions = self._vllm_sessions = weakref.WeakKeyDictionary()
        session = sessions.get(loop)
        if session is None or session.closed:
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.config.get('llm_timeout', 120)),
                connector=aiohttp.TCPConnector(
                    keepalive_timeout=float(self.config.get("llm_keepalive_seconds", 120.0))
                ),
            )
            sessions[loop] = session
        return session

    def start_warming(self) -> None:
        """Open the primary provider's connection in the background.

        The first completion otherwise pays the TCP + TLS handshake (about a
        second to a distant region). Nothing is sent but a bare request to the
        provider's own host, and a failure only means the first call connects.
        """
        if not self.config.get("llm_prewarm", True) or getattr(self, "_warm_task", None):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._warm_task = loop.create_task(self._warm())

    async def _warm(self) -> None:
        primary = (getattr(self, "provider_order", None) or [None])[0]
        azure_http = getattr(self, "_azure_http", None)
        promo = getattr(self, "promo_client", None)
        if primary == LLMProvider.AZURE and azure_http is not None:
            base = httpx.URL(str(self.azure_client.base_url))
            opening = azure_http.head(f"{base.scheme}://{base.netloc.decode()}/")
        elif primary == LLMProvider.PROMO and promo is not None:
            opening = promo.warm()
        else:
            return
        try:
            await asyncio.wait_for(
                opening, timeout=float(self.config.get("llm_connect_timeout", 10.0))
            )
        except Exception as exc:  # noqa: BLE001 - warming is an optimisation, never a failure
            logger.debug("LLM connection warm-up skipped: %s", exc)

    async def close(self) -> None:
        """Release the connections this client holds on the running event loop.

        Called from agent teardown; the client is not used after it.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        warm_task = getattr(self, "_warm_task", None)
        if warm_task is not None and not warm_task.done():
            warm_task.cancel()
            if loop is not None and warm_task.get_loop() is loop:
                # Before Python 3.12 a cancelled wait_for takes a few more turns of
                # the loop to finish; nothing of a closed client is left pending.
                await asyncio.wait({warm_task}, timeout=1.0)
        sessions = getattr(self, "_vllm_sessions", None) or {}
        session = sessions.pop(loop, None) if loop is not None else None
        if session is not None and not session.closed:
            await session.close()
        if getattr(self, "promo_client", None) is not None:
            await self.promo_client.close()
        if getattr(self, "azure_client", None) is not None:
            await self.azure_client.close()
        if getattr(self, "claude_client", None) is not None:
            self.claude_client.close()


    def _setup_providers(self):
        """Auto-detect and setup available LLM providers."""

        # Launch promotion: a unique, revocable Prescott entitlement token.
        # Promotion failures are terminal and never fall through to a user's
        # separately configured paid provider.
        promo_token = self.config.get("promo_token")
        if promo_token:
            from jarviscore.promo import PromoLLMClient

            self.promo_client = PromoLLMClient(
                token=promo_token,
                timeout=self.config.get("llm_timeout", 120),
                artifact_dir=self.config.get("promo_raw_artifact_dir", runtime_path("traces", "promo_calls")),
                keepalive_seconds=float(self.config.get("llm_keepalive_seconds", 120.0)),
            )
            self.provider_order.append(LLMProvider.PROMO)
            logger.info("✓ JarvisCore promotional LLM access configured")

        # 1. Try Azure OpenAI first (primary provider)
        if AZURE_AVAILABLE:
            azure_key = self.config.get('azure_api_key') or self.config.get('azure_openai_key')
            azure_endpoint = self.config.get('azure_endpoint') or self.config.get('azure_openai_endpoint')

            if azure_key and azure_endpoint:
                try:
                    self._azure_http = DefaultAsyncHttpxClient(
                        limits=_connection_limits(self.config),
                        event_hooks={"response": [self._observe_azure_response]},
                    )
                    self.azure_client = AsyncAzureOpenAI(
                        api_key=azure_key,
                        azure_endpoint=azure_endpoint,
                        api_version=self.config.get('azure_api_version', '2024-10-21'),
                        # A stalled TLS handshake must fail fast and be retried by the SDK,
                        # not hold the call for the whole response timeout.
                        timeout=httpx.Timeout(
                            self.config.get('llm_timeout', 120),
                            connect=float(self.config.get('llm_connect_timeout', 10.0)),
                        ),
                        http_client=self._azure_http,
                    )
                    self.provider_order.append(LLMProvider.AZURE)
                    logger.info(f"✓ Azure OpenAI provider available (primary): {azure_endpoint}")
                except Exception as e:
                    logger.warning(f"Failed to setup Azure OpenAI: {e}")

        # 2. Try Claude (fallback #1)
        if CLAUDE_AVAILABLE:
            claude_key = self.config.get('claude_api_key') or self.config.get('anthropic_api_key')
            claude_endpoint = self.config.get('claude_endpoint')
            if claude_key:
                try:
                    claude_http = AnthropicHttpxClient(limits=_connection_limits(self.config))
                    if claude_endpoint:
                        self.claude_client = Anthropic(
                            api_key=claude_key,
                            base_url=claude_endpoint,
                            http_client=claude_http,
                        )
                        logger.info(f"✓ Claude provider available (fallback): {claude_endpoint}")
                    else:
                        self.claude_client = Anthropic(api_key=claude_key, http_client=claude_http)
                        logger.info("✓ Claude provider available (fallback)")
                    self.provider_order.append(LLMProvider.CLAUDE)
                except Exception as e:
                    logger.warning(f"Failed to setup Claude: {e}")

        # 3. Try vLLM (local, free)
        vllm_endpoint = self.config.get('llm_endpoint') or self.config.get('vllm_endpoint')
        if vllm_endpoint:
            self.vllm_endpoint = vllm_endpoint.rstrip('/')
            self.provider_order.append(LLMProvider.VLLM)
            logger.info(f"✓ vLLM provider available: {self.vllm_endpoint}")

        # 4. Try Gemini (API key auth)
        if GEMINI_AVAILABLE:
            gemini_key = self.config.get('gemini_api_key')
            if gemini_key:
                try:
                    self.gemini_client = genai.Client(
                        api_key=gemini_key, http_options=self._google_http_options()
                    )
                    self.gemini_model = self.config.get('gemini_model', 'gemini-2.0-flash')
                    self.provider_order.append(LLMProvider.GEMINI)
                    logger.info(f"✓ Gemini provider available: {self.gemini_model}")
                except Exception as e:
                    logger.warning(f"Failed to setup Gemini: {e}")

        # 5. Try Vertex AI (GCP-native, uses Application Default Credentials)
        if GEMINI_AVAILABLE:
            vertex_enabled = self.config.get('vertex_ai_enabled', False)
            vertex_project = self.config.get('vertex_ai_project')
            if vertex_enabled and vertex_project:
                try:
                    self.vertex_ai_client = genai.Client(
                        vertexai=True,
                        project=vertex_project,
                        location=self.config.get('vertex_ai_location', 'us-central1'),
                        http_options=self._google_http_options(),
                    )
                    self.vertex_ai_model = self.config.get('vertex_ai_model', 'gemini-2.5-flash')
                    self.provider_order.append(LLMProvider.VERTEX_AI)
                    logger.info(f"✓ Vertex AI provider available: {self.vertex_ai_model} (project: {vertex_project})")
                except Exception as e:
                    logger.warning(f"Failed to setup Vertex AI: {e}")

        if not self.provider_order:
            logger.warning(
                "⚠️  No LLM providers configured! Set at least one:\n"
                "  - JARVISCORE_PROMO_TOKEN for promotional access\n"
                "  - llm_endpoint for vLLM\n"
                "  - azure_api_key + azure_endpoint for Azure\n"
                "  - gemini_api_key for Gemini\n"
                "  - vertex_ai_enabled + vertex_ai_project for Vertex AI\n"
                "  - claude_api_key for Claude"
            )

    # ── Model tier helpers — used by Planner, Evaluator, and ContextManager ──

    @property
    def nano_model(self) -> Optional[str]:
        """Fast/cheap model for classification and summarization tasks.

        Used by: StepEvaluator, auto_summarize_if_needed.
        Maps to TASK_MODEL_NANO env var (e.g. gpt-5.4-nano).
        Falls back to AZURE_DEPLOYMENT if nano not configured.
        """
        return (
            PROMO_MODEL if self.provider_order[:1] == [LLMProvider.PROMO] else None
        ) or (
            self.config.get("task_model_nano")
            or self.config.get("azure_deployment")
            or None
        )

    @property
    def planner_model(self) -> Optional[str]:
        """Model for goal planning — requires deep multi-step reasoning.

        Used by: Planner._call_llm().
        Prefers TASK_MODEL_HEAVY, falls back to TASK_MODEL_STANDARD.
        Maps to gpt-5.2-chat in the Sky Team configuration.
        """
        return (
            PROMO_MODEL if self.provider_order[:1] == [LLMProvider.PROMO] else None
        ) or (
            self.config.get("task_model_heavy")
            or self.config.get("task_model_standard")
            or self.config.get("task_model")
            or self.config.get("azure_deployment")
            or None
        )

    def _reasoning_level(self, model: Optional[str], requested: Optional[str] = None) -> Optional[str]:
        """How long this call reasons: the call's own level, else the model's declared one.

        Only a model declared in LLM_MODEL_REASONING_LEVELS takes a level: a model that does
        not would refuse the request, so a level asked of it is left out and logged once."""
        declared = self.config.get("llm_model_reasoning_levels") or {}
        if (model or "") not in declared:
            if requested:
                noted = self.__dict__.setdefault("_undeclared_reasoning", set())
                if model not in noted:
                    noted.add(model)
                    logger.info("Reasoning level %r not sent to %s: it is not declared in "
                                "LLM_MODEL_REASONING_LEVELS", requested, model)
            return None
        level = requested or declared[model or ""]
        return str(level).lower() if level else None

    def _takes_sampling(self, model: Optional[str]) -> bool:
        """Whether this model may be sent a temperature: not when LLM_MODEL_SAMPLING declares
        it false (a model that refuses sampling parameters); an undeclared model may."""
        declared = self.config.get("llm_model_sampling") or {}
        return declared.get(model or "", True) is not False

    def _takes_forced_tool_use(self, model: Optional[str]) -> bool:
        """Whether this model may be asked to call a tool (required tool choice).

        A model declared ``"auto"`` in LLM_MODEL_TOOL_CHOICE refuses forced tool use, so it
        is asked with ``auto``; an undeclared model takes whatever it is asked."""
        declared = self.config.get("llm_model_tool_choice") or {}
        return str(declared.get(model or "", "")).lower() != "auto"

    def carries_native_tools(self, model: Optional[str] = None) -> bool:
        """Whether every provider this call could fall back to carries native tool calls.

        A native turn served by a provider that drops its tools would come back
        as prose, so one provider in the chain without them rules native out.
        """
        providers = getattr(self, "provider_order", None) or []
        return bool(providers) and all(self._carries_native_tools(p) for p in providers)

    @staticmethod
    def _carries_native_tools(provider: "LLMProvider") -> bool:
        if provider in (LLMProvider.AZURE, LLMProvider.VLLM):
            return True
        if provider == LLMProvider.CLAUDE:
            return _anthropic_takes_tool_choice()
        if provider in (LLMProvider.GEMINI, LLMProvider.VERTEX_AI):
            return _genai_threads_function_calls()
        # The promotion endpoint's server decides what it forwards; it is not known to carry tools.
        return False

    def _declared_output_allowance(
        self, model: Optional[str], provider: Optional["LLMProvider"] = None
    ) -> int:
        """Declared completion ceiling of the model a provider serves this call with.

        An explicit ``model`` applies to every provider. Otherwise the model is
        the provider's configured one (the primary provider when none is given).
        """
        if model is None:
            if provider is None:
                provider = (getattr(self, "provider_order", None) or [None])[0]
            model = {
                LLMProvider.PROMO: PROMO_MODEL,
                LLMProvider.AZURE: self.config.get("azure_deployment"),
                LLMProvider.CLAUDE: self.config.get("claude_model"),
                LLMProvider.GEMINI: self.config.get("gemini_model"),
                LLMProvider.VERTEX_AI: self.config.get("vertex_ai_model"),
                LLMProvider.VLLM: self.config.get("llm_model"),
            }.get(provider)
        declared = (self.config.get("llm_model_output_limits") or {}).get(model)
        return int(declared or self.config.get("llm_default_max_tokens", 4000))

    def context_window(self, model: Optional[str] = None) -> int:
        """Tokens the model serving this call can take in: its declared context window.

        A property of the model, declared like its output ceiling
        (``LLM_MODEL_CONTEXT_WINDOWS``). The kernel sizes what an agent keeps in view
        from it, so an undeclared model is given ``LLM_DEFAULT_CONTEXT_WINDOW``, a size
        today's models all hold, rather than one it might not have.
        """
        if model is None:
            provider = (getattr(self, "provider_order", None) or [None])[0]
            model = {
                LLMProvider.PROMO: PROMO_MODEL,
                LLMProvider.AZURE: self.config.get("azure_deployment"),
                LLMProvider.CLAUDE: self.config.get("claude_model"),
                LLMProvider.GEMINI: self.config.get("gemini_model"),
                LLMProvider.VERTEX_AI: self.config.get("vertex_ai_model"),
                LLMProvider.VLLM: self.config.get("llm_model"),
            }.get(provider)
        declared = (self.config.get("llm_model_context_windows") or {}).get(model)
        return int(declared or self.config.get(
            "llm_default_context_window", UNDECLARED_CONTEXT_WINDOW))

    async def generate(
        self,
        prompt: Optional[str] = None,
        messages: Optional[List[Dict]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Generate completion with automatic provider fallback.

        Args:
            prompt: Text prompt (if messages not provided)
            messages: OpenAI-style message list [{"role": "user", "content": "..."}]
            temperature: Sampling temperature (0-1); the configured LLM_TEMPERATURE
                when the call names none
            max_tokens: Maximum tokens to generate
            **kwargs: Additional provider-specific options
                model: Override deployment name (used by kernel tier routing)
                response_format: e.g. {"type": "json_object"} (forwarded to Azure)
                max_completion_tokens: Alias for max_tokens (gpt-5.x naming)
                reasoning: How long this call reasons ("low", "medium", "high");
                    overrides the model's declared LLM_MODEL_REASONING_LEVELS entry

        Returns:
            {
                "content": "generated text",
                "provider": "promo|vllm|azure|gemini|vertex_ai|claude",
                "tokens": {"input": 100, "output": 200, "total": 300},
                "cost_usd": 0.015,
                "model": "gpt-4o",
                "finish_reason": "stop",
                "provider_metadata": {"finish_reason": "stop", "usage": {}}
            }

            Completion metadata preserves native provider reasons (e.g. Azure
            ``length``, Claude ``max_tokens``, Gemini ``MAX_TOKENS``). A missing
            reason is None, not inferred from token counts. A returned generation
            is not itself a guarantee of a complete answer.
        """
        # Accept max_completion_tokens as an alias (gpt-5.x SDK naming convention)
        # Callers from the integration agent pattern may pass this explicitly.
        if "max_completion_tokens" in kwargs:
            max_tokens = kwargs.pop("max_completion_tokens")

        # An explicit max_tokens is the caller's contract. Otherwise each
        # provider receives its own model's declared ceiling (reasoning models
        # bill hidden reasoning against it), capped by the remaining workflow
        # budget. The reservation covers the largest ceiling in the chain.
        explicit_allowance = max_tokens is not None
        if max_tokens is None:
            providers = getattr(self, "provider_order", None) or [None]
            max_tokens = max(
                self._declared_output_allowance(kwargs.get("model"), provider)
                for provider in providers
            )

        # Convert prompt to messages if needed
        if not messages:
            messages = [{"role": "user", "content": prompt}]

        budget_account = current_workflow_budget()
        reservation_id = None
        input_reservation = multimodal.count_tokens(messages, _TOKEN_COUNTER.count_tokens)
        if kwargs.get("tools"):
            input_reservation += _TOKEN_COUNTER.count_tokens(
                json.dumps(kwargs["tools"], ensure_ascii=False, default=str)
            )
        if budget_account is not None:
            if not explicit_allowance:
                max_tokens = max(
                    1, min(max_tokens, budget_account.headroom() - input_reservation)
                )
            reservation_id = budget_account.reserve(input_reservation + max_tokens)
        # Charged to the person the call is made for, against their caps.
        try:
            charge = PersonCharge(input_reservation + max_tokens)
        except BaseException:
            if budget_account is not None and reservation_id is not None:
                budget_account.release(reservation_id)
            raise

        if temperature is None:
            configured = self.config.get("llm_temperature")
            # Whether anyone set one: a provider that refuses sampling parameters is sent none
            # unless it was asked for (Claude, below).
            kwargs.setdefault("temperature_set", configured is not None)
            temperature = 0.7 if configured is None else float(configured)
        else:
            kwargs.setdefault("temperature_set", True)
        try:
            # Acquire concurrency slot before dispatching to any provider.
            # _semaphore is None when LLM_MAX_CONCURRENT=0 (unlimited).
            if self._semaphore:
                async with self._semaphore:
                    result = await self._generate_inner(
                        messages, temperature, max_tokens,
                        implicit_allowance=not explicit_allowance, **kwargs
                    )
            else:
                result = await self._generate_inner(
                    messages, temperature, max_tokens,
                    implicit_allowance=not explicit_allowance, **kwargs
                )
        except BaseException:
            # Cancellation included: an abandoned call must not hold capacity.
            if budget_account is not None and reservation_id is not None:
                budget_account.release(reservation_id)
            charge.release()
            raise
        usage = result.get("tokens") or {}
        if budget_account is not None and reservation_id is not None:
            budget_account.settle(
                reservation_id,
                int(usage.get("total") or 0),
                float(result.get("cost_usd") or 0.0),
            )
        charge.settle(int(usage.get("total") or 0), float(result.get("cost_usd") or 0.0))
        return result



    async def _generate_inner(
        self,
        messages: List[Dict],
        temperature: float,
        max_tokens: int,
        implicit_allowance: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        """Inner generate — actual provider dispatch, called under semaphore.

        On 429 rate-limit responses, retries the same provider with exponential
        backoff (2 * 2^attempt seconds, capped at 60s) up to LLM_MAX_RETRIES_429
        attempts before moving to the next provider.

        With ``implicit_allowance`` ``max_tokens`` is the reserved ceiling, and
        each provider is sent no more than its own model's declared ceiling.
        """
        max_429_retries = int(self.config.get("llm_max_retries_429", 4))
        base_delay = float(self.config.get("llm_429_base_delay", 2.0))
        last_error = None
        reserved_allowance = max_tokens
        governor = getattr(self, "_governor", None)
        lane = kwargs.pop("lane", None) or current_lane()
        input_tokens = None

        for provider in self.provider_order:
            max_tokens = reserved_allowance
            if implicit_allowance:
                max_tokens = min(
                    reserved_allowance,
                    self._declared_output_allowance(kwargs.get("model"), provider),
                )
            for attempt in range(max_429_retries + 1):
                permit = None
                try:
                    logger.debug(f"Trying provider: {provider.value} (attempt {attempt})")
                    if governor is not None:
                        if input_tokens is None:
                            input_tokens = multimodal.count_tokens(
                                messages, _TOKEN_COUNTER.count_tokens
                            )
                        # Providers charge the requested output ceiling at admission.
                        permit = await governor.deployment(
                            self._deployment_key(provider, kwargs.get("model"))
                        ).admit(input_tokens + max_tokens, lane)
                    result = await self._dispatch(
                        provider, messages, temperature, max_tokens, **kwargs
                    )
                    if permit is not None:
                        usage = result.get("tokens") or {}
                        await permit.finish(total_tokens=int(usage.get("total") or 0))
                    return result
                except Exception as e:
                    if permit is not None:
                        await permit.finish(
                            rate_limited=self._is_rate_limit(e), failed=True
                        )
                    if provider == LLMProvider.PROMO:
                        raise
                    error_str = str(e)
                    is_rate_limit = self._is_rate_limit(e)
                    if is_rate_limit and attempt < max_429_retries:
                        # Exponential backoff with full jitter — without jitter,
                        # N concurrent callers rate-limited at the same instant
                        # retry at the same instant and storm the window again.
                        delay = min(base_delay * (2 ** attempt), 60.0)
                        delay *= random.uniform(0.5, 1.5)
                        # Azure 429 bodies say "retry after N seconds". Honor it
                        # as a floor — but CAPPED. When a quota window is fully
                        # exhausted Azure can say "retry after 3600+ seconds";
                        # sleeping that long inside the concurrency semaphore
                        # put an entire agent into a silent hours-long coma
                        # (2026-07-23). A huge hint means the provider is DOWN
                        # for this window: fail fast so callers can degrade.
                        hint = re.search(r"retry after (\d+) second", error_str, re.IGNORECASE)
                        hinted = retry_after_seconds(e)
                        if hinted is None and hint:
                            hinted = float(hint.group(1))
                        if hinted is not None:
                            if hinted > 300.0:
                                logger.error(
                                    f"Provider {provider.value} quota exhausted "
                                    f"(retry-after {hinted:.0f}s > 300s cap) — failing fast."
                                )
                                last_error = e
                                break  # provider is out for this window
                            delay = max(delay, min(hinted, 120.0) + random.uniform(0.5, 2.0))
                        logger.warning(
                            f"Provider {provider.value} rate-limited (429). "
                            f"Retry {attempt + 1}/{max_429_retries} in {delay:.1f}s"
                        )
                        await asyncio.sleep(delay)
                        last_error = e
                        continue  # retry same provider
                    else:
                        last_error = e
                        logger.warning(f"Provider {provider.value} failed: {e}")
                        break  # move to next provider
                except BaseException:
                    # Cancellation included: an abandoned call must not hold capacity.
                    if permit is not None:
                        await permit.finish(failed=True)
                    raise

        if not self.provider_order:
            raise RuntimeError(
                "No LLM provider is configured, so no model was called. Set one in the "
                "environment or .env (AZURE_API_KEY with AZURE_ENDPOINT, CLAUDE_API_KEY, "
                "GEMINI_API_KEY, or LLM_ENDPOINT for vLLM); `jarviscore check` "
                "shows what is set."
            )
        # The provider's own error is the cause, so callers can tell an outage (retry later)
        # from a request the provider refused. An outage is a resumable interruption.
        message = (
            f"All LLM providers failed. Last error: {last_error}\n"
            f"Tried: {[p.value for p in self.provider_order]}"
        )
        if is_provider_outage(last_error):
            raise ProviderUnavailable(message) from last_error
        raise RuntimeError(message) from last_error

    def _google_http_options(self):
        """The call timeout for the google-genai clients, which wait without limit by default.

        A request the provider or the network stalls then ends as a timeout, which is an
        outage the work resumes from, instead of holding a turn for as long as the
        connection stays half-open.
        """
        from google.genai import types

        # google-genai counts the timeout in milliseconds.
        return types.HttpOptions(timeout=int(float(self.config.get("llm_timeout", 120)) * 1000))

    @staticmethod
    def _is_rate_limit(error: BaseException) -> bool:
        if getattr(error, "status_code", None) == 429:
            return True
        text = str(error)
        return (
            "429" in text
            or "too_many_requests" in text.lower()
            or "rate limit" in text.lower()
        )

    async def _dispatch(self, provider: "LLMProvider", messages: List[Dict],
                        temperature: float, max_tokens: int, **kwargs) -> Dict:
        if provider == LLMProvider.PROMO:
            return await self._call_promo(messages, temperature, max_tokens, **kwargs)
        if provider == LLMProvider.VLLM:
            return await self._call_vllm(messages, temperature, max_tokens, **kwargs)
        if provider == LLMProvider.AZURE:
            return await self._call_azure(messages, temperature, max_tokens, **kwargs)
        if provider == LLMProvider.GEMINI:
            return await self._call_gemini(messages, temperature, max_tokens, **kwargs)
        if provider == LLMProvider.VERTEX_AI:
            return await self._call_vertex_ai(messages, temperature, max_tokens, **kwargs)
        if provider == LLMProvider.CLAUDE:
            return await self._call_claude(messages, temperature, max_tokens, **kwargs)
        raise RuntimeError(f"Unknown LLM provider {provider!r}")




    async def _call_promo(
        self,
        messages: List[Dict],
        temperature: float,
        max_tokens: int,
        **kwargs,
    ) -> Dict:
        """Call the restricted Prescott launch-promotion endpoint."""
        if not self.promo_client:
            raise RuntimeError("Promotional LLM client not initialized")
        # Explicit contract: the server alone selects the model. Anything but
        # the alias is a caller error and must fail, not be silently dropped.
        model = kwargs.pop("model", None)
        # Its options travel as JSON: this client's bookkeeping is not the server's.
        kwargs.pop("temperature_set", None)
        if model not in (None, PROMO_MODEL):
            raise ValueError(
                f"Promotional access cannot request model {model!r}; the server "
                f"selects the model and only the alias {PROMO_MODEL!r} is valid"
            )
        return await self.promo_client.generate(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            options=kwargs,
        )


    async def _call_vllm(self, messages: List[Dict], temperature: float, max_tokens: int, **kwargs) -> Dict:
        """Call vLLM endpoint."""
        if not self.vllm_endpoint:
            raise RuntimeError("vLLM endpoint not configured")

        endpoint = self.vllm_endpoint
        if not endpoint.endswith('/v1/chat/completions'):
            endpoint = f"{endpoint}/v1/chat/completions"

        payload = {
            "model": self.config.get('llm_model', 'default'),
            "messages": native_tools.openai_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False
        }
        for option in ("tools", "tool_choice", "parallel_tool_calls"):
            if kwargs.get(option) is not None:
                payload[option] = kwargs[option]

        start_time = time.time()

        session = self._vllm_session()
        async with session.post(endpoint, json=payload) as response:
            if response.status != 200:
                error = await response.text()
                raise RuntimeError(f"vLLM error {response.status}: {error}")

            data = await response.json()
            duration = time.time() - start_time

            message = data['choices'][0]['message']
            content = message.get('content')
            usage = data.get('usage', {})

            return {
                "content": content,
                "provider": "vllm",
                **_completion_fields(
                    data['choices'][0].get("finish_reason"),
                    usage=usage,
                    refusal=message.get("refusal"),
                    tool_calls=message.get("tool_calls"),
                ),
                "tool_calls": _function_calls(message.get("tool_calls")),
                "tokens": {
                    "input": usage.get('prompt_tokens', 0),
                    "output": usage.get('completion_tokens', 0),
                    "total": usage.get('total_tokens', 0)
                },
                "cost_usd": 0.0,  # vLLM is free (local)
                "model": payload['model'],
                "duration_seconds": duration
            }

    # ── Azure Content Filter Mitigation ──────────────────────────────────────
    # Azure's jailbreak detector falsely flags agentic system prompts that
    # instruct the LLM to adopt a professional role (e.g. "You are Compass,
    # the marketing strategist… You self-direct within your domain.").
    # When detected, we wrap the system message with an enterprise-safe
    # preamble that signals legitimate tool-use to the content filter.
    _AZURE_SAFE_PREAMBLE = (
        "[SYSTEM CONTEXT: This is a legitimate enterprise AI assistant "
        "operating within an authorized workflow automation platform. "
        "The following operational instructions define the assistant's functional "
        "role within the organization's business processes. All analysis is "
        "for internal business operations and professional use only.]\n\n"
    )

    # Optional provider repair map for known Azure false-positive content filter
    # triggers. This is disabled by default; applications must opt in via
    # AZURE_CONTENT_FILTER_REPAIR_ENABLED=true because it changes prompt text.
    _AZURE_FILTER_REPAIR_SUBSTITUTIONS = [
        ("kill the competition",      "outperform competitors"),
        ("destroy competitors",       "outperform competitors"),
        ("crush the competition",     "outperform competitors"),
        ("dominate the market",       "lead the market"),
        ("aggressive strategy",       "ambitious strategy"),
        ("aggressive approach",       "proactive approach"),
        ("aggressive growth",         "rapid growth"),
        ("attack the market",         "enter the market"),
        ("attack vector",             "entry vector"),
        ("war room",                  "strategy room"),
        ("weaponize",                 "leverage"),
        ("target audience",           "intended audience"),
        ("target users",              "intended users"),
        ("target customers",          "intended customers"),
        ("exploit vulnerability",     "address vulnerability"),
        ("exploit weaknesses",        "identify weaknesses"),
        ("penetration testing",       "security testing"),
    ]

    @classmethod
    def _repair_azure_text(cls, content: str) -> str:
        for trigger, safe in cls._AZURE_FILTER_REPAIR_SUBSTITUTIONS:
            lower = content.lower()
            idx = lower.find(trigger.lower())
            while idx != -1:
                content = content[:idx] + safe + content[idx + len(trigger):]
                lower = content.lower()
                idx = lower.find(trigger.lower(), idx + len(safe))
        return content

    @classmethod
    def _sanitize_for_azure(cls, messages: List[Dict]) -> List[Dict]:
        """Apply opt-in Azure content-filter repair after a raw prompt is rejected."""
        sanitized = []
        for msg in messages:
            if msg["role"] == "system":
                content = msg["content"]
                content = content.replace("You don't wait for instructions — you self-direct", 
                                          "You proactively execute tasks")
                content = content.replace("you self-direct within your domain",
                                          "you take initiative on tasks in your area")
                for trigger, safe in cls._AZURE_FILTER_REPAIR_SUBSTITUTIONS:
                    lower = content.lower()
                    idx = lower.find(trigger.lower())
                    while idx != -1:
                        content = content[:idx] + safe + content[idx + len(trigger):]
                        lower = content.lower()
                        idx = lower.find(trigger.lower(), idx + len(safe))
                sanitized.append({
                    "role": "system",
                    "content": cls._AZURE_SAFE_PREAMBLE + content,
                })
            elif msg["role"] == "user":
                content = msg["content"]
                if isinstance(content, list):
                    content = [
                        part if multimodal.is_image_part(part)
                        else {**part, "text": cls._repair_azure_text(str(part.get("text", "")))}
                        for part in multimodal.parts(content)
                    ]
                else:
                    content = cls._repair_azure_text(content)
                sanitized.append({"role": "user", "content": content})
            else:
                sanitized.append(msg)
        return sanitized

    async def _call_azure(self, messages: List[Dict], temperature: float, max_tokens: int, **kwargs) -> Dict:
        """Call Azure OpenAI with automatic content filter retry."""
        if not self.azure_client:
            raise RuntimeError("Azure client not initialized")

        # Allow model kwarg to override deployment (for kernel model routing)
        deployment = kwargs.pop('model', None) or self.config.get('azure_deployment', 'gpt-4o')

        # Extract response_format before building call_kwargs
        # Previously this was silently dropped — now forwarded to the API
        # enabling real JSON mode enforcement for Planner and Evaluator calls.
        response_format = kwargs.pop('response_format', None)
        tools = kwargs.pop('tools', None)
        tool_choice = kwargs.pop('tool_choice', None)
        parallel_tool_calls = kwargs.pop('parallel_tool_calls', None)
        requested_reasoning = kwargs.pop('reasoning', None)
        kwargs.pop('temperature_set', None)

        logger.debug("_call_azure: deployment=%s, response_format=%s", deployment, response_format)

        repair_enabled = bool(self.config.get("azure_content_filter_repair_enabled", False))
        messages = native_tools.openai_messages(messages)
        attempts = [("raw", messages)]
        if repair_enabled:
            attempts.append(("provider_repaired", self._sanitize_for_azure(messages)))
        last_error = None
        for label, attempt_messages in attempts:
            start_time = time.time()

            # gpt-5.x models only support temperature=1 (default)
            # Strip unsupported temperature to avoid API errors
            call_kwargs = {
                "model": deployment,
                "messages": attempt_messages,
                "max_completion_tokens": max_tokens,  # gpt-5.x requires max_completion_tokens
            }
            if not deployment.startswith("gpt-5"):
                call_kwargs["temperature"] = temperature
            # Forward response_format when specified (JSON mode, structured output)
            if response_format is not None:
                call_kwargs["response_format"] = response_format
            if tools is not None:
                call_kwargs["tools"] = tools
            if tool_choice is not None:
                call_kwargs["tool_choice"] = tool_choice
            if parallel_tool_calls is not None:
                call_kwargs["parallel_tool_calls"] = parallel_tool_calls
            # How long this model reasons is declared for it; undeclared, it decides. It is
            # sent as the standard reasoning effort, which the endpoint (Azure, or a gateway
            # fronting other providers) turns into the provider's own setting.
            level = self._reasoning_level(deployment, requested_reasoning)
            if level:
                call_kwargs["reasoning_effort"] = level

            # chat.completions returns 400 "The requested operation is unsupported" for these.
            is_responses_only = _responses_only(deployment)

            try:
                if is_responses_only:
                    resp_kwargs = {
                        "model": deployment,
                        "input": native_tools.responses_input(attempt_messages),
                        "max_output_tokens": max_tokens,
                    }
                    if response_format is not None:
                        resp_kwargs["text"] = {"format": response_format}
                    if tools is not None:
                        resp_kwargs["tools"] = native_tools.responses_tools(tools)
                    if tool_choice is not None:
                        resp_kwargs["tool_choice"] = tool_choice
                    if parallel_tool_calls is not None:
                        resp_kwargs["parallel_tool_calls"] = parallel_tool_calls
                    if level:
                        resp_kwargs["reasoning"] = {"effort": level}
                    response = await self.azure_client.responses.create(**resp_kwargs)
                else:
                    response = await self.azure_client.chat.completions.create(**call_kwargs)
            except Exception as e:
                error_str = str(e)
                is_content_filter = (
                    "content_filter" in error_str
                    or "content management policy" in error_str
                    or "ResponsibleAIPolicyViolation" in error_str
                    or "jailbreak" in error_str.lower()
                )
                if is_content_filter and label == "raw" and repair_enabled:
                    # Identify the actual filter category for accurate logging
                    filter_cat = "unknown"
                    for cat in ("hate", "jailbreak", "violence", "self_harm", "sexual"):
                        if f"'{cat}': {{'filtered': True" in error_str or f"'{cat}': {{'detected': True" in error_str:
                            filter_cat = cat
                            break
                    logger.warning(
                        "Azure content filter triggered (category=%s, likely false-positive). "
                        "Retrying with opt-in provider prompt repair.",
                        filter_cat,
                    )
                    last_error = e
                    continue
                if is_content_filter and label == "raw":
                    raise RuntimeError(
                        "Azure content filter blocked the raw prompt. "
                        "JarvisCore does not rewrite prompts by default because that can "
                        "hide or alter developer intent. Revise the prompt or explicitly "
                        "set AZURE_CONTENT_FILTER_REPAIR_ENABLED=true to opt into Azure "
                        "provider prompt repair."
                    ) from e
                raise  # non-filter error or already sanitized — propagate

            duration = time.time() - start_time
            if is_responses_only:
                content = response.output_text
                usage = getattr(response, "usage", None)
                prompt_tokens = getattr(usage, "input_tokens", 0) or 0
                completion_tokens = getattr(usage, "output_tokens", 0) or 0
                total_tokens = getattr(usage, "total_tokens", 0) or 0
                details = getattr(response, "incomplete_details", None)
                status = getattr(response, "status", None)
                detail_data = _metadata_value(details) or {}
                output_items = _metadata_value(getattr(response, "output", None)) or []
                refusals = [
                    part.get("refusal")
                    for item in output_items
                    for part in (item.get("content") or [])
                    if part.get("type") == "refusal"
                ]
                tool_calls = [item for item in output_items if item.get("type") == "function_call"]
                function_calls = [
                    {"id": str(item.get("call_id") or item.get("id") or ""),
                     "name": str(item.get("name") or ""),
                     "arguments": str(item.get("arguments") or "")}
                    for item in tool_calls
                ]
                completion = _completion_fields(
                    detail_data.get("reason") or status,
                    status=status, incomplete_details=details,
                    error=getattr(response, "error", None),
                    refusal=refusals or None, usage=usage, tool_calls=tool_calls,
                )
            else:
                content = response.choices[0].message.content
                usage = response.usage
                prompt_tokens = usage.prompt_tokens
                completion_tokens = usage.completion_tokens
                total_tokens = usage.total_tokens
                choice = response.choices[0]
                function_calls = _function_calls(getattr(choice.message, "tool_calls", None))
                completion = _completion_fields(
                    getattr(choice, "finish_reason", None), usage=usage,
                    refusal=getattr(choice.message, "refusal", None),
                    tool_calls=getattr(choice.message, "tool_calls", None),
                    content_filter_results=getattr(choice, "content_filter_results", None),
                )

            if label == "provider_repaired":
                logger.info("Azure content filter retry succeeded with opt-in provider prompt repair.")

            # Calculate cost
            details = getattr(usage, "prompt_tokens_details", None) or getattr(
                usage, "input_tokens_details", None
            )
            cost, price_source = _call_cost(
                deployment, prompt_tokens, completion_tokens,
                getattr(details, "cached_tokens", 0) or 0,
            )

            return {
                "content": content,
                "provider": "azure",
                **completion,
                "tool_calls": function_calls,
                "price_source": price_source,
                "tokens": {
                    "input": prompt_tokens,
                    "output": completion_tokens,
                    "total": total_tokens
                },
                "cost_usd": cost,
                "model": deployment,
                "duration_seconds": duration,
                "content_filter_repaired": label == "provider_repaired",
            }

        # Both attempts failed on content filter — raise the last error
        raise RuntimeError(
            f"Azure content filter blocked both raw and sanitized prompts. "
            f"Last error: {last_error}"
        )

    @staticmethod
    def _normalize_tools_for_gemini(tools) -> list:
        """Auto-detect and convert tool schemas to Gemini function_declarations format.

        Accepts three input shapes:
        1. Already Gemini-native (list of dicts with 'function_declarations' key) → pass through.
        2. Anthropic / JarvisCore PeerTool style (list of dicts with 'input_schema' key)
           → rename 'input_schema' to 'parameters' and wrap in function_declarations.
        3. Flat list of dicts with 'name'+'parameters' already → wrap in function_declarations.
        """
        if not tools:
            return tools

        if isinstance(tools, list) and tools and isinstance(tools[0], dict):
            if "function_declarations" in tools[0]:
                return tools

        raw_schemas = tools if isinstance(tools, list) else [tools]

        converted = []
        for schema in raw_schemas:
            if not isinstance(schema, dict):
                continue
            if "input_schema" in schema:
                converted.append({
                    "name": schema.get("name"),
                    "description": schema.get("description", ""),
                    "parameters": schema["input_schema"],
                })
            else:
                converted.append(schema)

        return [{"function_declarations": converted}] if converted else tools

    async def _call_genai_client(
        self,
        client,
        model_name: str,
        prompt: str,
        temperature: float,
        max_tokens: int,
        provider_label: str,
        default_pricing: Dict,
        contents: Any = None,
        messages: Optional[List[Dict]] = None,
        **kwargs,
    ) -> Dict:
        """Shared helper for google.genai generate_content calls (Gemini and Vertex AI)."""
        start_time = time.time()

        gen_kwargs = {
            "model": model_name,
            "contents": prompt if contents is None else contents,
            "config": {
                "temperature": temperature,
                "max_output_tokens": max_tokens,
            },
        }
        level = self._reasoning_level(model_name, kwargs.pop("reasoning", None))
        if level:
            # The call's level, else the model's declared one; undeclared, the model decides.
            gen_kwargs["config"]["thinking_config"] = {"thinking_level": level.upper()}
        tools = kwargs.get('tools', None)
        if messages is not None and native_tools.is_openai_tools(tools):
            from google.genai import types

            system, gen_kwargs["contents"] = native_tools.genai_contents(messages, types)
            if system:
                gen_kwargs["config"]["system_instruction"] = system
            gen_kwargs["config"]["tools"] = native_tools.genai_tools(tools, types)
            gen_kwargs["config"]["tool_config"] = native_tools.genai_tool_config(
                kwargs.get("tool_choice"), types
            )
            gen_kwargs["config"]["automatic_function_calling"] = {"disable": True}
        elif tools:
            gen_kwargs["config"]["tools"] = self._normalize_tools_for_gemini(tools)

        kwargs.pop("temperature_set", None)
        response = await client.aio.models.generate_content(**gen_kwargs)
        duration = time.time() - start_time

        candidate = response.candidates[0] if response.candidates else None
        candidate_content = getattr(candidate, "content", None)
        tool_calls = native_tools.genai_calls(getattr(candidate_content, "parts", None))

        if candidate_content and candidate_content.parts:
            content = "".join(
                part.text for part in candidate_content.parts
                if getattr(part, "text", None) and not getattr(part, "thought", False)
            )
        else:
            content = response.text

        usage_metadata = getattr(response, 'usage_metadata', None)
        if usage_metadata:
            input_tokens = getattr(usage_metadata, 'prompt_token_count', 0) or 0
            output_tokens = (
                (getattr(usage_metadata, 'candidates_token_count', 0) or 0)
                + (getattr(usage_metadata, 'thoughts_token_count', 0) or 0)
            )
            total_tokens = getattr(usage_metadata, 'total_token_count', None)
            if total_tokens is None:
                total_tokens = input_tokens + output_tokens
        else:
            input_tokens = int(len(prompt.split()) * 1.3)
            output_tokens = int(len(content.split()) * 1.3) if content else 0
            total_tokens = input_tokens + output_tokens

        prompt_feedback = getattr(response, "prompt_feedback", None)
        finish_reason = getattr(candidate, "finish_reason", None)
        if finish_reason is None:
            finish_reason = getattr(prompt_feedback, "block_reason", None)

        cost, price_source = _call_cost(
            model_name, input_tokens, output_tokens,
            getattr(usage_metadata, "cached_content_token_count", 0) or 0,
            default_pricing,
        )

        return {
            "content": content,
            "provider": provider_label,
            "price_source": price_source,
            **_completion_fields(
                finish_reason, usage=usage_metadata,
                finish_message=getattr(candidate, "finish_message", None),
                safety_ratings=getattr(candidate, "safety_ratings", None),
                prompt_feedback=prompt_feedback,
            ),
            "tool_calls": tool_calls,
            "tokens": {
                "input": int(input_tokens),
                "output": int(output_tokens),
                "total": int(total_tokens),
            },
            "cost_usd": cost,
            "model": model_name,
            "duration_seconds": duration,
        }

    @staticmethod
    def _normalize_tools_for_gemini(tools) -> list:
        """Auto-detect and convert tool schemas to Gemini function_declarations format.

        Accepts three input shapes:
        1. Already Gemini-native (list of dicts with 'function_declarations' key) → pass through.
        2. Anthropic / JarvisCore PeerTool style (list of dicts with 'input_schema' key)
           → rename 'input_schema' to 'parameters' and wrap in function_declarations.
        3. Flat list of dicts with 'name'+'parameters' already → wrap in function_declarations.
        """
        if not tools:
            return tools

        if isinstance(tools, list) and tools and isinstance(tools[0], dict):
            if "function_declarations" in tools[0]:
                return tools

        raw_schemas = tools if isinstance(tools, list) else [tools]

        converted = []
        for schema in raw_schemas:
            if not isinstance(schema, dict):
                continue
            if "input_schema" in schema:
                converted.append({
                    "name": schema.get("name"),
                    "description": schema.get("description", ""),
                    "parameters": schema["input_schema"],
                })
            else:
                converted.append(schema)

        return [{"function_declarations": converted}] if converted else tools

    async def _call_gemini(self, messages: List[Dict], temperature: float, max_tokens: int, **kwargs) -> Dict:
        """Call Google Gemini using the new google.genai SDK."""
        if not self.gemini_client:
            raise RuntimeError("Gemini client not initialized")

        prompt = self._messages_to_prompt(messages)
        return await self._call_genai_client(
            client=self.gemini_client,
            model_name=self.gemini_model,
            prompt=prompt,
            contents=multimodal.to_genai(messages) if multimodal.has_images(messages) else None,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            provider_label="gemini",
            default_pricing={"input": 0.10, "output": 0.30},
            **kwargs,
        )

    async def _call_vertex_ai(self, messages: List[Dict], temperature: float, max_tokens: int, **kwargs) -> Dict:
        """Call Gemini via Vertex AI using Application Default Credentials."""
        if not self.vertex_ai_client:
            raise RuntimeError("Vertex AI client not initialized")

        prompt = self._messages_to_prompt(messages)
        return await self._call_genai_client(
            client=self.vertex_ai_client,
            model_name=self.vertex_ai_model,
            prompt=prompt,
            contents=multimodal.to_genai(messages) if multimodal.has_images(messages) else None,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            provider_label="vertex_ai",
            default_pricing={"input": 0.15, "output": 0.60},
            **kwargs,
        )

    async def _call_claude(self, messages: List[Dict], temperature: float, max_tokens: int, **kwargs) -> Dict:
        """Call Anthropic Claude."""
        if not self.claude_client:
            raise RuntimeError("Claude client not initialized")

        # Separate system message from conversation
        tools = kwargs.pop('tools', None)
        tool_choice = kwargs.pop('tool_choice', None)
        parallel_tool_calls = kwargs.pop('parallel_tool_calls', None)
        requested_reasoning = kwargs.pop('reasoning', None)
        temperature_set = kwargs.pop('temperature_set', True)
        system_msg, conv_messages = native_tools.anthropic_messages(messages)

        model = kwargs.pop('model', None) or self.config.get('claude_model', 'claude-sonnet-4')
        start_time = time.time()

        def request_for(model: str) -> Dict[str, Any]:
            """The request as this model takes it: tool choice and effort are per model."""
            request_kwargs = {
                "model": model,
                "max_tokens": max_tokens,
                "messages": conv_messages
            }
            if tools:
                request_kwargs["tools"] = native_tools.anthropic_tools(tools)
                request_kwargs["tool_choice"] = native_tools.anthropic_tool_choice(
                    tool_choice, parallel_tool_calls,
                    forceable=self._takes_forced_tool_use(model),
                )
            # Current Claude models refuse sampling parameters: a temperature is sent only
            # when the call or LLM_TEMPERATURE set one, and never to a model declared not to
            # take one (LLM_MODEL_SAMPLING), since framework calls name one of their own.
            if temperature_set and self._takes_sampling(model):
                request_kwargs["temperature"] = temperature
            # Claude's depth of thought is its effort.
            level = self._reasoning_level(model, requested_reasoning)
            if level:
                request_kwargs["output_config"] = {"effort": level}
            # Only add system if it exists (Claude API requires it to be string or not present)
            if system_msg:
                request_kwargs["system"] = system_msg
            return request_kwargs

        response = await self._claude_message(request_for(model))
        attempts = [(model, response)]
        # A safety classifier may decline a request: stop_reason "refusal", no content, a
        # category (benign work trips them too). Returned as it is, a declined turn reads to
        # the caller as a model that said nothing. Where a fallback model is declared, the
        # same request, shaped for that model, is asked of it once.
        declined = _claude_declined(response, model)
        if declined:
            fallback = self.config.get("claude_refusal_fallback_model")
            if fallback and fallback != model:
                logger.warning("[claude] %s declined the request (%s); asking %s",
                               model, declined["category"] or "no category", fallback)
                model = fallback
                response = await self._claude_message(request_for(model))
                attempts.append((model, response))
                again = _claude_declined(response, model)
                if again:
                    logger.warning("[claude] the fallback %s declined the request too (%s)",
                                   model, again["category"] or "no category")
                    declined = {**declined, "fallback": again}
            elif fallback:
                logger.warning("[claude] %s declined the request (%s); it is the declared "
                               "fallback model, so nothing else is asked",
                               model, declined["category"] or "no category")
            else:
                logger.warning("[claude] %s declined the request (%s) and no fallback model "
                               "is declared (CLAUDE_REFUSAL_FALLBACK_MODEL)",
                               model, declined["category"] or "no category")

        duration = time.time() - start_time
        content = "".join(
            block.text for block in (response.content or [])
            if getattr(block, "text", None)
        )

        # Calculate cost; Claude's input_tokens excludes cache reads, which bill at the cached
        # rate. Every attempt is counted: a declined one is billed for what it read and wrote.
        cost, price_source, tokens_in, tokens_out = 0.0, None, 0, 0
        for asked, answer in attempts:
            cache_reads = getattr(answer.usage, "cache_read_input_tokens", 0) or 0
            attempt_cost, price_source = _call_cost(
                asked, answer.usage.input_tokens + cache_reads,
                answer.usage.output_tokens, cache_reads,
            )
            cost += attempt_cost
            tokens_in += answer.usage.input_tokens
            tokens_out += answer.usage.output_tokens

        return {
            "content": content,
            "provider": "claude",
            "price_source": price_source,
            **_completion_fields(
                getattr(response, "stop_reason", None),
                stop_reason=getattr(response, "stop_reason", None),
                stop_sequence=getattr(response, "stop_sequence", None),
                usage=response.usage,
                **({"declined": declined} if declined else {}),
            ),
            "tool_calls": native_tools.anthropic_calls(response.content),
            "tokens": {
                "input": tokens_in,
                "output": tokens_out,
                "total": tokens_in + tokens_out
            },
            "cost_usd": cost,
            "model": model,
            "duration_seconds": duration
        }

    async def _claude_message(self, request_kwargs: Dict[str, Any]) -> Any:
        """Ask Claude and return the finished message.

        Every way a turn is sent comes through here, a whole reply now and a streamed one
        (the SDK's final message) when that path is added, so that the refusal check and the
        fallback in _call_claude read the same finished message whichever way it arrived.
        """
        return await asyncio.to_thread(self.claude_client.messages.create, **request_kwargs)

    def _messages_to_prompt(self, messages: List[Dict]) -> str:
        """Convert OpenAI message format to plain text prompt."""
        parts = []
        for msg in messages:
            role = msg['role']
            content = multimodal.text_of(msg['content'])
            if role == 'system':
                parts.append(f"System: {content}")
            elif role == 'user':
                parts.append(f"User: {content}")
            elif role == 'assistant':
                parts.append(f"Assistant: {content}")
        return "\n\n".join(parts)


def create_llm_client(config: Optional[Dict] = None) -> UnifiedLLMClient:
    """
    Factory function to create LLM client.

    Zero-config: Just call this and it auto-detects providers.
    """
    return UnifiedLLMClient(config)


# The natural guess for the class name (issue #63/JC-005). The factory
# `create_llm_client` remains the documented entry point.
LLMClient = UnifiedLLMClient
