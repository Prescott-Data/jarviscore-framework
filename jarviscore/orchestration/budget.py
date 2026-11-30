"""Workflow-global execution budget scope for every LLM call."""

from __future__ import annotations

import asyncio
import concurrent.futures
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Optional
from uuid import uuid4


class WorkflowBudgetExceeded(RuntimeError):
    """Raised before an LLM call when its workflow cannot reserve capacity."""

    def __init__(self, message: str, *, recoverable: bool = True):
        super().__init__(message)
        self.recoverable = bool(recoverable)


class ProviderUnavailable(WorkflowBudgetExceeded):
    """Every model provider was unreachable, overloaded or closed.

    Nothing about the work is wrong, so it is a resumable interruption like an exhausted
    epoch: agents checkpoint and the step resumes later. The mesh waits before resuming
    and does not spend the step's epoch limit on it. The provider's own error is the cause.
    """

    typed_outcome = "PROVIDER_UNAVAILABLE"

    def __init__(self, message: str):
        super().__init__(message, recoverable=True)


# 408 timeout, 425 too early, 429 rate limited, 5xx server-side, 529 overloaded.
_UNAVAILABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 529})

# Before Python 3.11 asyncio's and concurrent.futures' timeouts are their own classes, not
# the builtin TimeoutError.
_AWAY = (ProviderUnavailable, ConnectionError, TimeoutError, asyncio.TimeoutError,
         concurrent.futures.TimeoutError)


def is_provider_outage(error: BaseException | None) -> bool:
    """Whether a provider error says the provider is away rather than refusing the request."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, _AWAY):
            return True
        if getattr(error, "status_code", None) in _UNAVAILABLE_STATUS:
            return True
        name = type(error).__name__
        # httpx / openai / anthropic transport errors, without importing every SDK.
        if name in {"APIConnectionError", "APITimeoutError", "ConnectError", "ConnectTimeout",
                    "ReadTimeout", "RemoteProtocolError", "ServerDisconnectedError",
                    "ClientConnectorError"}:
            return True
        error = error.__cause__ or error.__context__
    return False


@dataclass(frozen=True)
class WorkflowBudgetAccount:
    store: Any
    workflow_id: str
    epoch_id: str

    def reserve(self, tokens: int) -> str:
        reservation_id = uuid4().hex
        if not self.store.reserve_workflow_tokens(
            self.workflow_id,
            self.epoch_id,
            reservation_id,
            max(1, int(tokens)),
        ):
            usage = self.store.get_workflow_budget_usage(
                self.workflow_id, epoch_id=self.epoch_id
            ) or {}
            limit = int(usage.get("max_tokens_per_epoch", 0) or 0)
            recoverable = not limit or int(tokens) <= limit
            raise WorkflowBudgetExceeded(
                f"Workflow {self.workflow_id!r} cannot reserve {tokens} tokens; "
                f"epoch={self.epoch_id!r}, "
                f"epoch_used={usage.get('epoch_used_tokens', 0)}, "
                f"epoch_reserved={usage.get('epoch_reserved_tokens', 0)}, "
                f"epoch_limit={limit}.",
                recoverable=recoverable,
            )
        return reservation_id

    def headroom(self) -> int:
        """Tokens this epoch can still reserve; reserve() remains authoritative."""
        usage = self.store.get_workflow_budget_usage(self.workflow_id, self.epoch_id)
        if usage is None:
            from jarviscore.orchestration.envelopes import ExecutionBudget

            goal = self.store.get_workflow_goal(self.workflow_id) or {}
            return ExecutionBudget.from_record(goal.get("budget")).max_tokens
        return max(
            0,
            int(usage.get("max_tokens_per_epoch") or 0)
            - int(usage.get("epoch_used_tokens") or 0)
            - int(usage.get("epoch_reserved_tokens") or 0),
        )

    def settle(self, reservation_id: str, tokens: int, cost_usd: float) -> None:
        self.store.settle_workflow_tokens(
            self.workflow_id,
            self.epoch_id,
            reservation_id,
            max(0, int(tokens)),
            max(0.0, float(cost_usd)),
        )

    def release(self, reservation_id: str) -> None:
        self.store.release_workflow_token_reservation(
            self.workflow_id,
            self.epoch_id,
            reservation_id,
        )


_CURRENT_WORKFLOW_BUDGET: ContextVar[Optional[WorkflowBudgetAccount]] = ContextVar(
    "jarviscore_workflow_budget",
    default=None,
)


def current_workflow_budget() -> Optional[WorkflowBudgetAccount]:
    return _CURRENT_WORKFLOW_BUDGET.get()


@contextmanager
def workflow_budget_scope(
    store: Any,
    workflow_id: str,
    epoch_id: str = "default",
) -> Iterator[None]:
    token = _CURRENT_WORKFLOW_BUDGET.set(
        WorkflowBudgetAccount(
            store=store,
            workflow_id=workflow_id,
            epoch_id=epoch_id,
        )
    )
    try:
        yield
    finally:
        _CURRENT_WORKFLOW_BUDGET.reset(token)