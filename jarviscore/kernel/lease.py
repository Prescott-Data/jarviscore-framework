"""
6A: ExecutionLease — Token/turn/time budgets for subagent execution.

Each subagent dispatch gets a lease that tracks:
- Thinking budget (research, analysis, context gathering)
- Action budget (code generation, execution, messaging)
- Wall clock time limit
- Emergency turn fuse (hard stop on runaway loops)

Role-based profiles configure different budgets per subagent type.
"""

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


# Role-specific lease profiles
# model_tier: which tier family to use ("coding", "task", or "browser")
# complexity: optional hint within the task tier ("nano", "standard", "heavy").
#   The kernel reads this as a fallback when the caller hasn't set
#   context["complexity"]. Developers can override per-call via context.
ROLE_LEASE_PROFILES: Dict[str, Dict[str, Any]] = {
    "coder": {
        "thinking_budget": 132_000,
        "action_budget": 108_000,
        "max_total_tokens": 240_000,
        "wall_clock_ms": 240_000,
        "emergency_turn_fuse": 32,
        "model_tier": "coding",
        # No complexity hint — coding tier uses CODING_MODEL directly
    },
    "researcher": {
        "thinking_budget": 180_000,
        "action_budget": 60_000,
        "max_total_tokens": 240_000,
        # Real web research (search + fetch + PDF parse + LLM turns) regularly
        # needs more than 4 min wall clock; 240s killed the framework's own
        # research example (issue #136).
        "wall_clock_ms": 600_000,
        "emergency_turn_fuse": 36,
        "model_tier": "task",
        "complexity": "standard",  # Long-horizon web research — standard reasoning
    },
    "communicator": {
        "thinking_budget": 72_000,
        "action_budget": 48_000,
        "max_total_tokens": 120_000,
        "wall_clock_ms": 360_000,  # synthesis over multiple research outputs (issue #136)
        "emergency_turn_fuse": 18,
        "model_tier": "task",
        "complexity": "nano",  # Short creative writing — fast tier is sufficient
    },
    "browser": {
        # A browser turn carries the page or a collection's records (often 30-120k tokens),
        # so the time, not the tokens, should end an epoch of real work.
        "thinking_budget": 300_000,
        "action_budget": 900_000,
        "max_total_tokens": 1_200_000,
        "wall_clock_ms": 300_000,  # 5 min — page loads are slow
        "emergency_turn_fuse": 28,
        "model_tier": "browser",   # Dedicated tier — resolves BROWSER_MODEL first
        # No complexity hint — browser tier always uses BROWSER_MODEL or standard fallback
    },
}


@dataclass
class ExecutionLease:
    """
    Token/turn/time budget for a single subagent dispatch.

    Budget is split into thinking (research/analysis) and action
    (code gen/execution/messaging) phases. The lease tracks consumption
    and provides expiration checks.

    Usage:
        lease = ExecutionLease.for_role("coder")
        lease.consume(1500, "thinking")
        if lease.is_expired():
            # Budget exhausted — stop execution
    """

    max_total_tokens: int = 80_000
    thinking_budget: int = 56_000
    action_budget: int = 24_000
    wall_clock_ms: int = 180_000
    emergency_turn_fuse: int = 36
    model_tier: str = "task"
    # Optional complexity hint for task-tier model resolution.
    # Values: "nano" | "standard" | "heavy" | None
    # Set in ROLE_LEASE_PROFILES; can be overridden per-call via context["complexity"].
    complexity: Optional[str] = None
    # How long this role's model calls reason ("low" | "medium" | "high" | None). None sends
    # nothing, so the model's declared level (LLM_MODEL_REASONING_LEVELS) applies. Set in a
    # role profile (kernel_role_profiles); can be overridden per-call via context["reasoning"].
    reasoning: Optional[str] = None

    # Mutable tracking
    thinking_used: int = 0
    action_used: int = 0
    turns_used: int = 0
    start_time: float = field(default_factory=time.time)

    def is_expired(self) -> bool:
        """Check if any budget dimension is exhausted."""
        return bool(self.expired_dimensions())

    def expired_dimensions(self) -> list:
        """Name every exhausted budget dimension as "name(used/limit)".

        Five dimensions can end a lease; each needs a different remedy,
        so the yield summary must say which one fired.
        """
        dims = []
        total_used = self.thinking_used + self.action_used
        if total_used >= self.max_total_tokens:
            dims.append(f"total_tokens({total_used}/{self.max_total_tokens})")
        if self.thinking_used >= self.thinking_budget:
            dims.append(f"thinking({self.thinking_used}/{self.thinking_budget})")
        if self.action_used >= self.action_budget:
            dims.append(f"action({self.action_used}/{self.action_budget})")
        if self.turns_used >= self.emergency_turn_fuse:
            dims.append(f"turn_fuse({self.turns_used}/{self.emergency_turn_fuse})")
        elapsed = int(self.elapsed_ms())
        if elapsed >= self.wall_clock_ms:
            dims.append(f"wall_clock({elapsed}ms/{self.wall_clock_ms}ms)")
        return dims

    def remaining_thinking(self) -> int:
        """Remaining thinking tokens."""
        return max(0, self.thinking_budget - self.thinking_used)

    def remaining_action(self) -> int:
        """Remaining action tokens."""
        return max(0, self.action_budget - self.action_used)

    def remaining_total(self) -> int:
        """Remaining total tokens across both budgets."""
        used = self.thinking_used + self.action_used
        return max(0, self.max_total_tokens - used)

    def elapsed_ms(self) -> float:
        """Milliseconds elapsed since lease started."""
        return (time.time() - self.start_time) * 1000

    def remaining_wall_clock_ms(self) -> float:
        """Remaining wall clock time in milliseconds."""
        return max(0, self.wall_clock_ms - self.elapsed_ms())

    def consume(self, tokens: int, phase: str) -> None:
        """
        Consume tokens from the specified budget phase.

        Args:
            tokens: Number of tokens consumed
            phase: "thinking" or "action"

        Raises:
            ValueError: If phase is not "thinking" or "action"
        """
        if phase == "thinking":
            self.thinking_used += tokens
        elif phase == "action":
            self.action_used += tokens
        else:
            raise ValueError(f"Unknown phase: {phase!r}. Must be 'thinking' or 'action'.")

    def consume_turn(self) -> None:
        """Increment the turn counter."""
        self.turns_used += 1

    def summary(self) -> Dict[str, Any]:
        """Return a summary dict of current lease state."""
        return {
            "thinking": {
                "used": self.thinking_used,
                "budget": self.thinking_budget,
                "remaining": self.remaining_thinking(),
            },
            "action": {
                "used": self.action_used,
                "budget": self.action_budget,
                "remaining": self.remaining_action(),
            },
            "total": {
                "used": self.thinking_used + self.action_used,
                "budget": self.max_total_tokens,
                "remaining": self.remaining_total(),
            },
            "turns": {
                "used": self.turns_used,
                "fuse": self.emergency_turn_fuse,
            },
            "wall_clock": {
                "elapsed_ms": round(self.elapsed_ms(), 1),
                "budget_ms": self.wall_clock_ms,
                "remaining_ms": round(self.remaining_wall_clock_ms(), 1),
            },
            "model_tier": self.model_tier,
            "reasoning": self.reasoning,
            "expired": self.is_expired(),
        }

    @classmethod
    def for_role(cls, role: str) -> "ExecutionLease":
        """
        Create a lease from a role profile.

        Args:
            role: One of "coder", "researcher", "communicator"

        Returns:
            ExecutionLease configured for the role

        Raises:
            KeyError: If role not found in ROLE_LEASE_PROFILES
        """
        if role not in ROLE_LEASE_PROFILES:
            raise KeyError(
                f"Unknown role: {role!r}. "
                f"Available: {list(ROLE_LEASE_PROFILES.keys())}"
            )
        return cls(**ROLE_LEASE_PROFILES[role])
