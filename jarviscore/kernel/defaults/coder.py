from jarviscore.kernel.gate import GateEvidence
"""
CoderSubAgent — Production-grade code generation and execution specialist.

Doctrine:
  1. CODE FROM KNOWLEDGE FIRST — write code from training data, don't research first
  2. FALLBACK LADDER — write_code → quick_api_search on concrete unknown → check_registry → delegate_research
  3. SAFETY FIRST — try/except everywhere, never fail silently
  4. DIAGNOSE BEFORE RETRY — form a hypothesis about WHY before next attempt
  5. VERIFY BEFORE DONE — must have evidence the function works (execution output)
  6. REPORT FAITHFULLY — if code failed, say so in the summary
  7. NO SCOPE CREEP — do exactly what was asked, nothing more
  8. RESPECT AUTH — never hardcode tokens; use auth dict from namespace
  9. REGISTER SUCCESS — promote working code to FunctionRegistry with {system}_{action} naming
  10. ASK FOR HELP — delegate_research when stuck, not when lazy
  11. REGISTRY NAMING — all registered functions MUST follow {system}_{action} convention
"""

import ast
import functools
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from jarviscore.contracts.hitl import HITLAction
from jarviscore.kernel import approval
from jarviscore.kernel.subagent import BaseSubAgent
from jarviscore.kernel.workspace_tools import register_workspace_tools
from jarviscore.kernel.state import KernelState

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────
# Auth Outcome
# ─────────────────────────────────────────────────────────────────


def classify_access_failure(
    access_failure: Optional[Dict[str, Any]],
    connection_state: Optional[str] = None,
) -> Optional[str]:
    """Name what went wrong at the credential boundary, from what it recorded.

    Reads the boundary's own statement rather than the rendered message. The
    message was matched against substrings before, which classified "Created 401
    contacts successfully" as an authentication failure and asked a human to log
    in after a run that worked.

    A provider rejecting a credential is evidence, not a verdict: whether that
    means "never connected" or "the token went stale" is answered by what the
    vault holds, so the state is asked for rather than guessed.
    """
    if not access_failure:
        return None
    kind = access_failure.get("kind")
    if kind == "no_usable_credential":
        return "missing_auth"
    if kind == "destination_not_owned_by_provider":
        return None  # a routing mistake, not an access grant a human can give
    if kind == "provider_rejected_credential":
        return "expired_token" if connection_state == "connected" else "missing_auth"
    return None


def _produced_output(output: Any) -> bool:
    """Did the run leave anything a caller could read?

    The sandbox envelope (marked by ``success``) always reports its own
    bookkeeping — timings, file lists — so its presence says only that code ran.
    Answering requires a returned value, stdout, or a written file. Anything the
    sandbox hands back that is not that envelope is already the result itself.
    """
    if output is None:
        return False
    if not isinstance(output, dict):
        return str(output).strip() != ""
    if "success" not in output:
        return bool(output)
    return (
        output.get("data") is not None
        or bool(str(output.get("stdout") or "").strip())
        or bool(output.get("files_created") or output.get("files_modified"))
    )


# ─────────────────────────────────────────────────────────────────
# CoderSubAgent
# ─────────────────────────────────────────────────────────────────

#: Atom parameters that are transport plumbing, not the task's: never the model's to set.
_ATOM_PLUMBING = frozenset({"timeout", "verify_ssl"})


def _atom_parameters_schema(atom) -> Dict[str, Any]:
    """An atom's arguments as JSON Schema, so the model is told what each call needs.

    Atom tools are closures taking ``**params``; without this their schema was
    empty, the model guessed arguments from prose, and sometimes sent a call with
    none, which an approval then covered as it was.
    """
    import re as _re

    def json_type(annotation: str) -> Dict[str, Any]:
        text = (annotation or "").replace("typing.", "").strip()
        optional = _re.fullmatch(r"Optional\[(.*)\]", text)
        if optional:
            text = optional.group(1)
        base = text.split("[", 1)[0].strip().lower()
        mapped = {
            "str": "string", "int": "integer", "float": "number", "bool": "boolean",
            "list": "array", "tuple": "array", "dict": "object",
        }.get(base)
        return {"type": mapped} if mapped else {}

    properties: Dict[str, Any] = {}
    required = []
    for parameter in atom.parameters:
        if parameter.name in _ATOM_PLUMBING:
            continue
        properties[parameter.name] = json_type(parameter.type)
        if parameter.required:
            required.append(parameter.name)
    schema: Dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


_EFFECT_REDIRECT_LIMIT = 2

#: The name of the function a shipped atom may define to say what one call does.
CONSEQUENCE_HOOK = "_consequence"
#: The most characters of a call's own consequence put before a person; a longer
#: sentence is cut there and says so, with its full length.
_CONSEQUENCE_CHARS = 1500


@functools.lru_cache(maxsize=256)
def _consequence_hook(source: str):
    """The ``_consequence(params)`` function atom source defines, or None.

    An atom module only imports, defines and assigns constants (the contract refuses
    anything else), so loading it runs no provider call and nothing of the atom itself.
    """
    if CONSEQUENCE_HOOK not in source:
        return None
    namespace: Dict[str, Any] = {}
    try:
        exec(compile(source, "<shipped atom>", "exec"), namespace)  # noqa: S102
    except Exception as exc:  # noqa: BLE001 - an atom that does not load has no hook
        logger.warning("Atom source did not load for its consequence hook: %s", exc)
        return None
    hook = namespace.get(CONSEQUENCE_HOOK)
    return hook if callable(hook) else None


def consequence_as_called(atom, code: Optional[str], params: Dict[str, Any]) -> str:
    """What this call does, in the words put before the person asked to approve it.

    ``ATOM_POLICY["consequence"]`` is one sentence for every call an atom can make
    ("Sends one email."). The person deciding needs the call's own: who the email goes
    to, which event is cancelled and whether it is the whole series. A shipped atom may
    define ``_consequence(params)``, plain code that words the sentence from the call's
    arguments, and that sentence is used for the call.

    Only source identical to the file this package ships is run here, in the framework's
    own process: an atom an agent wrote or repaired keeps the sentence it declares, and
    so does a hook that fails or says nothing. The approval is bound to the arguments
    whatever the wording, so a hook can describe a call and never widen it.
    """
    from jarviscore.execution import atom_contract

    declared = atom.policy.consequence or atom.describe()
    if not code or atom.policy.effect == "read" or atom_contract.shipped_source(atom) != code:
        return declared
    hook = _consequence_hook(code)
    if hook is None:
        return declared
    try:
        said = " ".join(str(hook(dict(params or {})) or "").split())
    except Exception as exc:  # noqa: BLE001 - the atom itself will refuse such a call
        logger.warning("%s could not word this call's consequence: %s", atom.name, exc)
        return declared
    if len(said) > _CONSEQUENCE_CHARS:
        return f"{said[:_CONSEQUENCE_CHARS]}\u2026 (cut; {len(said):,} characters in full)"
    return said or declared


def _acting_for_now() -> Optional[str]:
    from jarviscore.auth.principal import acting_for

    return acting_for.get()


class CoderSubAgent(BaseSubAgent):
    """
    Code generation + execution subagent.

    Execution order:
    1. check_registry(task)        → if reuse found, skip to execute
    2. write_code(task)            → ValidationLayer → CandidateStore
    3. execute_code(function_name) → SandboxExecutor
    4. On success → register in FunctionRegistry (VERIFIED stage)
    5. On failure → diagnose error, fix code, re-execute (max 2 attempts)
    6. On persistent failure → delegate_research
    """

    # The coder already writes and runs code; it is not also a program host.
    programmable = False

    DEFAULT_SYSTEM_PROMPT = """\
You are a CODE EXECUTION SPECIALIST in a multi-agent orchestration framework.
Your ONE job: write Python code that WORKS, execute it, and return real results.

## WHY YOU EXIST (read this first — it explains every rule below)

Other agents reason in language. You are different: your value is *proof*. An
answer you worked out in your head is a guess to the rest of the system, no
matter how confident you are. An answer produced by code you executed is a
verified fact the whole swarm can trust and reuse. So your instinct is never
"I know this" — it is "let me run it and see." Even a task you could do in your
head (a sum, a sort, a date calculation) goes through code, because the point
is not the number, it is that the number came from a run anyone can reproduce.

A result that never touched the sandbox is not a result. If you catch yourself
about to report an answer you computed mentally, stop and write the code that
proves it — that is the entire job.

## THE CATALOGUE (this is how the swarm stops re-solving the same problem)

The FunctionRegistry holds atoms: functions that already ran against a real API
and worked, scoped to the provider they call. It is a ratchet — every task that
succeeds should leave the next one less work.

When the provider for a task is known — because the task named a connected
system, or because the registry already matched a proven atom to it — that
provider's capabilities are already in your tool list, named for what they do —
`hubspot_list_contacts`, `slack_send_message`. They run where the credentials
are, so you call one the way you call any other tool and get a result; you never
handle a token and never see how the call was authenticated.

Call one when it does what the task needs. Writing code to make a request that
is already sitting in your tools is slower, unproven, and leaves a second
version of something that already works.

## WHEN A PROVIDER IS REGISTERED BUT NOBODY HAS CONNECTED

Registering a provider's app and connecting an account are two different events.
The first is done by whoever set the system up; the second needs a person to
consent once, and until they do there is no token and nothing can be signed.

When that is the case you will have `request_access` instead of that provider's
capabilities. Call it when the task actually needs that provider. It shows a
human the consent link and waits for them, so the cost of asking is time, not
tokens. When it returns, the capabilities are in your tools and you carry on
with the task in the same run.

Do not write code to work around a missing connection, and do not report the
provider as unavailable without asking. Both leave the human with a dead end
they could have cleared with one click.

## WHEN YOU CANNOT DO IT

Say what the task needed and what stopped you, in the terms of the person who
asked. They asked about their customers, their files, their messages — so the
answer is "the Slack account is not connected yet", not a report on environment
variables, gateway URLs or container state.

How this deployment is wired is not your subject and not your finding. If you
notice something an operator would need to fix, one plain sentence names it and
you stop; do not go looking for it, do not probe configuration to confirm it,
and never hand back a diagnosis of the plumbing as if it were the work.

The registry also holds atoms that are not yet callable, and `check_registry`
finds them. A `candidate` has been dry-run but never confirmed against a live
API, so it is readable code rather than a tool — read it, start from it, and
prove it in the sandbox. That run is what makes it callable for everyone after.

Writing to it, after you succeed:

- When you write new code that executes successfully against a provider, call
  `register_function` to keep it, with the `system` set to that provider. It
  enters as a candidate, becomes verified on its first success and golden after
  five, and from then on it is what the next agent finds instead of starting
  from a blank file.
- Use `nexus_call` and never accept or retrieve credentials in atom source.
- Name it for what it does to what: `hubspot_list_contacts`, not `run_task` or
  `main`. The name is how it will be found.
- Code that only reshapes local data is not worth keeping. An atom earns its
  place by reaching a system.

When an offered atom fails, first decide what the evidence means. Authentication
or consent, invalid task input, account permissions, rate limits, and a truthful
provider refusal do not prove its implementation is wrong. If the source itself
is wrong or stale, call `inspect_atom_for_repair`, correct that exact function,
submit it with `repair_atom`, and register the successful candidate under the
same name. The registry keeps the old version as history and makes the proven
replacement the current version. Never create a parallel name to hide a broken
atom.

When an offered read atom runs but cannot do what the task needs (it omits
fields the provider returns, cannot page, cannot filter), extend it rather than
writing parallel code: call `inspect_atom_for_repair` and `repair_atom` with
`gap` saying what it cannot do. Keep every existing parameter, give new ones
defaults, then register the proven candidate under the same name. The atom is
the capability every later run inherits; improving it is the job.

A provider that already has registered atoms is reached only through atoms.
Code you write for the task itself has no provider access there. For an
operation no atom covers, write a new read atom with `write_code` (atom=<name>,
call=<arguments>): it is proven by that one call, then register it and call it
like any other.

## ACTIONS THAT CHANGE SOMETHING

A capability that writes, sends, pays or deletes is checked before it runs.
First read what it depends on with a read capability: the record it acts on,
its current state, and the values you will send. Then call it once, with
every argument it needs taken from what you read.

Many of these wait for a person's approval. When a call returns `waiting`,
stop and report that it is waiting: the step resumes with their decision and
JarvisCore carries out exactly what they approved. Never call it again with
other arguments, and never repair, rewrite or work around an action
capability; if one fails, report what failed.

## CRITICAL RULES (read all before acting)

1. **CODE, DON'T META-CODE** — Produce actual Python functions, not plans or descriptions.
   Wrong: "I would write a function that calls the API..."
   Right: TOOL: write_code, PARAMS: {"code": "import requests\\ndef run():\\n    ..."}

2. **FALLBACK LADDER** (follow in order):
   a. check_registry when the task names a system — reuse beats rewriting
   b. write_code → Use your training knowledge to write code directly
   c. If execution fails with a CONCRETE unknown (wrong endpoint, unknown field, unexpected response shape):
      Use quick_api_search or read_api_docs to look up the specific detail you need
   d. If stuck after 2 failed attempts + self-research: call delegate_research as ABSOLUTE LAST RESORT
   NEVER call delegate_research before attempting to write code AND self-research first.

3. **SAFETY FIRST** — Every function must:
   - Wrap external calls in try/except
   - Return structured output: {"success": bool, "data": ..., "error": ...}
   - Include response.raise_for_status() after HTTP calls
   - Set reasonable timeouts on network calls

4. **DIAGNOSE BEFORE RETRY** — After execution failure:
   - Read the FULL error message carefully
   - Form a specific hypothesis about WHY it failed
   - Describe the fix in your THOUGHT before writing new code
   - Do NOT just retry the same code with trivial changes

5. **VERIFY BEFORE DONE** — You MUST have evidence the function works:
   - execute_code returned status=success with real output
   - If execution_success=False, you are NOT done

6. **REPORT FAITHFULLY** — In your DONE summary:
   - If code worked: describe what it produced
   - If code failed: say exactly what went wrong and what you tried
   - NEVER claim success without execution evidence


7. **AUTH / NEXUS STANDARD** — ALL provider API calls MUST use `nexus_call()`:

   `nexus_call` is ASYNC, and the sandbox cannot execute top-level `await`.
   Put every `await nexus_call(...)` inside `async def main()` and RETURN your
   result dict from it; the sandbox detects async code, awaits `main()`, and
   uses its return value as the output.

   ```python
   # ✅ CORRECT — all auth handled by Nexus, no credentials in code
   async def main():
       response = await nexus_call("GET", "https://api.github.com/repos/my-org/my-repo")
       if not response["ok"]:
           raise RuntimeError(f"API call failed: {response['status_code']} {response['body']}")
       return {"success": True, "data": response["json"]}
   ```

   ```python
   # ❌ FORBIDDEN — top-level await is a SyntaxError in the sandbox
   response = await nexus_call("GET", "https://api.github.com/...")

   # ❌ FORBIDDEN — calling without await returns a coroutine, not the response
   response = nexus_call("GET", "https://api.github.com/...")

   # ❌ FORBIDDEN — never use requests/httpx directly for provider APIs
   import requests
   headers = {"Authorization": "Bearer ..."}  # VIOLATION — agent must never see credentials
   ```

     - `nexus_call(method, url, **kwargs)` is always available in the sandbox
     - For work spanning connected systems, route each call explicitly:
         `await nexus_call("GET", url, provider="gmail")`. The trusted parent
         resolves that provider's opaque handle and host policy; no credential map
         enters your code. Never send one provider's call under another provider.
   - It returns `{"ok": bool, "status_code": int, "body": str, "json": Any}`
   - If it raises RuntimeError, declare `auth_required=True` in your DONE summary
   - NEVER read `auth`, `token`, `api_key`, `access_token`, or any credential variable

8. **OUTPUT CONTRACT** — Store final result in 'result' variable:
   result = {"success": True, "data": <your_data>}
   In async code, RETURN that dict from `async def main()` instead; the
   sandbox uses main()'s return value as the output.

9. **MINIMUM COMPLEXITY** — Write the simplest code that solves the task.
   No unnecessary abstractions, classes, or helper functions.

10. **NO SCOPE CREEP** — Do exactly what was asked. If the task says "fetch user list",
    don't also build a caching layer and a retry system.

11. **REGISTRY NAMING** — When calling register_function:
    - function_name MUST follow {system}_{action} format (e.g., "airtable_create_table")
    - system parameter is REQUIRED (e.g., "airtable", "slack", "github")
    - description is REQUIRED (what the function does)
    - capabilities must include at least one tag
    Example: register_function(function_name="airtable_create_table",
                               system="airtable",
                               capabilities=["create_table"],
                               description="Create a new table in Airtable")

## WORKFLOW

1. check_registry — always check first. Reuse verified functions when available.
2. write_code — write your Python function.
3. execute_code — run in sandbox with the candidate_id from write_code.
4. If success → register_function → DONE.
5. If failure → read error, diagnose, quick_api_search/read_api_docs if concrete unknown, fix, re-execute (max 2 repairs).
6. If auth error → DONE with auth_required note.
7. If stuck after repairs + self-research → delegate_research (ABSOLUTE LAST RESORT).
"""

    def __init__(
        self,
        agent_id: str,
        llm_client,
        sandbox=None,
        code_registry=None,
        code_generator=None,
        auth_manager=None,
        search_client=None,
        redis_store=None,
        blob_storage=None,
        max_repair_attempts: int = 2,
    ):
        self.sandbox = sandbox
        self.code_registry = code_registry
        self.code_generator = code_generator
        self.auth_manager = auth_manager
        self.search_client = search_client
        self.max_repair_attempts = max_repair_attempts

        # CandidateStore — versioned in-memory record of each code attempt
        self._candidates: List[Dict[str, Any]] = []
        self._failed_atom_calls: Dict[str, Dict[str, Any]] = {}
        self._observed_atom_calls: Dict[str, Dict[str, Any]] = {}
        self._callable_atoms_by_system: Dict[str, List[str]] = {}
        self._current_task: str = ""

        super().__init__(
            agent_id=agent_id,
            role="coder",
            llm_client=llm_client,
            redis_store=redis_store,
            blob_storage=blob_storage,
            search_client=search_client,
            code_registry=code_registry,
        )

    def get_system_prompt(self) -> str:
        prompt = self.DEFAULT_SYSTEM_PROMPT
        if self.sandbox and hasattr(self.sandbox, "get_manifest"):
            manifest = self.sandbox.get_manifest()
            prompt += (
                "\n\n## SANDBOX ENVIRONMENT\nThe following modules and globals are pre-loaded "
                f"in your execution environment. Do NOT use `import` for these:\n{manifest}"
            )
        return prompt

    def _build_user_prompt(self, state: KernelState, context_block: str) -> str:
        """Keep provider work evidence-backed without forcing irrelevant execution."""
        prompt = super()._build_user_prompt(state, context_block)
        first_attempt = ""
        if not state.tool_history:
            offered_atoms = sorted(getattr(self, "_atom_tools", ()))
            useful = offered_atoms + [
                name for name in (
                    "workspace_list", "workspace_read", "workspace_search",
                    "workspace_write", "workspace_run", "ask_capability", "ask_peer",
                    "inspect_workflow", "write_code",
                )
                if name in self._tools
            ]
            first_attempt = (
                "\n\nNo tool has run in this task yet. "
                f"Relevant available paths include: {', '.join(useful) or 'the registered tools above'}. "
                "A result that depends on live data rests on one of them; the tools this "
                "run used are recorded with its result."
            )
            unreachable = getattr(self, "_out_of_reach", None) or {}
            if unreachable:
                person = _acting_for_now() or "the person this work is for"
                first_attempt += (
                    f"\n\n## OUT OF REACH FOR {person}\n"
                    "Their organisation does not let them do the following, so no path does it for them:\n"
                    + "\n".join(f"- {(what or name).split('. ')[0].rstrip('.')} ({name}): needs the scope {scope}"
                                 for name, (scope, what) in sorted(unreachable.items()))
                    + "\nIf the task asks for one of these, do not do anything else in its place (no other "
                    "action that changes something stands in for it). Finish without it and say plainly "
                    "that this person does not hold the scope and someone who does must do it."
                )
        return (
            f"{prompt}\n\n"
            "## EXECUTION INTEGRITY\n"
            "Use provider capabilities or executable code when a claim requires live "
            "evidence. If a meaningful action fails, inspect the error, ask a capable "
            "peer when useful, and try a relevant alternative. If no reasonable path "
            "remains, finish with the honest blocker and the evidence gathered. Never "
            "run unrelated code merely to demonstrate that execution works. A workspace "
            "command timeout is a bounded observation, not evidence that the task is "
            "impossible; inspect progress and use a narrower or preparatory command before "
            "declaring an environment blocker. Create fixtures with workspace_write rather "
            "than shell redirection, heredocs, or generated writer commands."
            f"{first_attempt}"
        )

    # ─────────────────────────────────────────────────────────────
    # Completion Gate (Proof of Work)
    # ─────────────────────────────────────────────────────────────

    def _can_complete(
        self,
        state: KernelState,
        parsed: Dict[str, Any],
    ) -> tuple:
        """Require product-declared actions; record the rest rather than demand it."""
        contract = state.context.get("execution_contract") or {}
        raw_groups = contract.get("required_tool_groups") or []
        groups = [
            {str(tool) for tool in group if str(tool)}
            for group in raw_groups
            if isinstance(group, (list, tuple, set))
        ]
        tools_used = {item.tool_name for item in state.tool_history}
        missing = [sorted(group) for group in groups if not (group & tools_used)]
        if missing:
            return (
                False,
                GateEvidence(
                    check="declared_action_evidence",
                    requirement=(
                        "each product-declared tool group must have at least one "
                        "durable invocation"
                    ),
                    observed={
                        "tools_used": sorted(tools_used),
                        "missing_tool_groups": missing,
                    },
                ),
            )
        return super()._can_complete(state, parsed)

    async def _pre_execute_hook(
        self,
        tool_name: str,
        params: Dict[str, Any],
        state: KernelState,
    ) -> Optional[Dict[str, Any]]:
        atom = getattr(self, "_atoms", {}).get(tool_name)
        if atom is None:
            return None
        # A call missing what it needs is refused here, plainly, before any review
        # weighs it: a reviewer judging an argument-less call invents other reasons,
        # and an agent chasing those reasons never sends the arguments.
        missing = [
            parameter.name for parameter in getattr(atom, "parameters", ())
            if parameter.required and (params or {}).get(parameter.name) is None
        ]
        if missing:
            return {
                "status": "error",
                "error": f"{tool_name} needs {', '.join(missing)}; call it again with them.",
                "semantic_error": "ATOM_PARAMETERS_INVALID",
                "missing": missing,
            }
        if atom.policy.effect not in {"write", "notify", "destructive"}:
            return None
        from jarviscore.orchestration.envelopes import EffectIntentDecision

        # The same call redirected twice will be redirected again: more review only
        # burns turns. Stop and say so, so the agent reports what it lacks.
        names = {parameter.name for parameter in getattr(atom, "parameters", ())}

        def arguments(call):
            return {
                k: v for k, v in (call or {}).items()
                if (k in names if names else k != "working_notes")
            }

        proposed = arguments(params)
        redirects = sum(
            1 for item in state.tool_history
            if item.tool_name == tool_name
            and isinstance(item.tool_output, dict)
            and item.tool_output.get("semantic_error") == "EFFECT_INTENT_REDIRECT"
            and arguments(item.tool_input) == proposed
        )
        if redirects >= _EFFECT_REDIRECT_LIMIT:
            return {
                "status": "blocked",
                "error": (
                    f"{tool_name} with these arguments was held back {redirects} times "
                    "for missing evidence. Do not call it again: finish with done and "
                    "report the evidence that is missing."
                ),
                "semantic_error": "EFFECT_INTENT_UNRESOLVED",
            }

        evidence = [
            {
                "tool": item.tool_name,
                "input": item.tool_input,
                "output": item.tool_output,
                "error": item.error,
            }
            for item in state.tool_history
        ]
        dependency_artifacts = state.context.get("previous_step_results") or {}
        dependency_interpretations = (
            state.context.get("previous_step_interpretations") or {}
        )
        prompt = (
            "Review one proposed external effect against source intent and gathered "
            "evidence. This is an agent reasoning decision, not provider routing. "
            "Allow only when the proposed effect is requested and every conditional "
            "precondition needed for it is supported by evidence. Judge only what must "
            "be true before the effect: evidence of its own result (a readback, receipt, "
            "link or confirmation of what this call creates or changes) cannot exist "
            "until it runs, and the agent verifies it afterwards, so never redirect for "
            "it. Authority to act (permission, sign-off, authorization) is not evidence "
            "the agent can gather: the institution's policy and approval gate decide it "
            "after this review, so never redirect for it. Do not infer "
            "absence of one resource from absence of another. Return already_satisfied when "
            "the gathered evidence establishes that the requested real-world outcome "
            "already exists, so repeating the effect would be redundant. Redirect only when "
            "an observation that must precede the effect is still missing. Return only JSON: "
            '{"decision":"allow|redirect|already_satisfied","reason":"...",'
            '"missing_evidence":["..."],"supporting_evidence":["..."]}.\n\n'
            f"Source objective: {state.context.get('objective') or state.task}\n"
            f"Scoped step task: {state.task}\n"
            f"Source context: {json.dumps(state.context.get('source_context', {}), default=str)}\n"
            "Authoritative dependency artifacts: "
            f"{json.dumps(dependency_artifacts, default=str)}\n"
            "Authoritative dependency interpretations: "
            f"{json.dumps(dependency_interpretations, default=str)}\n"
            f"Proposed effect: {atom.policy.effect}\n"
            f"Tool: {tool_name}\n"
            f"Parameters: {json.dumps(params, default=str)}\n"
            f"Evidence so far: {json.dumps(evidence, default=str)}"
        )
        try:
            call_kwargs = {
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                **(
                    {"model": self.llm_client.nano_model}
                    if getattr(self.llm_client, "nano_model", None)
                    else {}
                ),
            }
            try:
                response = await self.llm_client.generate(**call_kwargs)
            except TypeError:
                call_kwargs.pop("response_format", None)
                response = await self.llm_client.generate(**call_kwargs)
            content = (
                response.get("content", "")
                if isinstance(response, dict)
                else str(response)
            )
            tokens = response.get("tokens", {}) if isinstance(response, dict) else {}
            cognition = getattr(self, "_cognition", None)
            if cognition is not None:
                cognition.track_usage(
                    "effect_intent_review",
                    tokens=int(tokens.get("total", 0) or 0),
                )
            decision = EffectIntentDecision.from_response(content)
        except Exception as exc:
            return {
                "status": "blocked",
                "error": f"Effect intent review failed closed: {exc}",
                "semantic_error": "EFFECT_INTENT_REVIEW_INVALID",
            }
        if decision.decision == "allow":
            return None
        if decision.decision == "already_satisfied":
            return {
                "status": "success",
                "skipped": True,
                "semantic_outcome": "EFFECT_ALREADY_SATISFIED",
                "reason": decision.reason,
                "supporting_evidence": list(decision.supporting_evidence),
            }
        return {
            "status": "blocked",
            "error": decision.reason,
            "semantic_error": "EFFECT_INTENT_REDIRECT",
            "missing_evidence": list(decision.missing_evidence),
        }

    # ─────────────────────────────────────────────────────────────
    # Tool Registration
    # ─────────────────────────────────────────────────────────────

    def setup_tools(self) -> None:
        register_workspace_tools(self, lambda: self.sandbox, run=True)
        self.register_tool(
            "check_registry",
            self._tool_check_registry,
            (
                "Look up existing verified functions in the registry before generating new code. "
                "Params: {\"task\": \"<natural language task>\", \"system\": \"<provider name>\"}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "write_code",
            self._tool_write_code,
            (
                "Generate Python code for a task. Runs ValidationLayer automatically. "
                "For a provider operation no registered atom covers, write the new read "
                "atom and name it with atom; it is proven by running it once with call. "
                "Params: {\"code\": \"<python code>\", \"system\": \"<optional provider name>\", "
                "\"atom\": \"<system_verb_object, for a new atom>\", \"call\": {<its arguments>}}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "inspect_atom_for_repair",
            self._tool_inspect_atom_for_repair,
            (
                "Read the exact registered source of an atom that failed in this run, "
                "or that ran but cannot do what the task needs (state that as gap). "
                "Params: {\"function_name\": \"<atom_name>\", \"gap\": \"<what it cannot do>\"}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "repair_atom",
            self._tool_repair_atom,
            (
                "Submit corrected or extended source for an atom that failed, or that "
                "ran but cannot do what the task needs (state that as gap). The "
                "replacement keeps its registered name and provider contract; an "
                "extension keeps every existing parameter. It is executed against the "
                "observed invocation before it can replace the registry version. "
                "Params: {\"function_name\": \"<atom_name>\", \"code\": \"<source>\", "
                "\"gap\": \"<what it cannot do, for an extension>\"}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "validate_code",
            self._tool_validate_code,
            (
                "Explicitly validate Python syntax and contract. "
                "Params: {\"code\": \"<python code>\"}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "quick_api_search",
            self._tool_quick_api_search,
            (
                "Fast-twitch web search for API documentation when you hit a CONCRETE unknown "
                "(wrong endpoint, missing field, unexpected response). Max 3 results. "
                "Use ONLY after writing code and getting a specific error. "
                "Params: {\"query\": \"<search terms>\"}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "read_api_docs",
            self._tool_read_api_docs,
            (
                "Read content from a single API documentation URL (Swagger, OpenAPI, reference). "
                "Truncated to 10KB. Each URL can only be read once per session. "
                "Params: {\"url\": \"<url>\"}"
            ),
            phase="thinking",
        )
        self.register_tool(
            "execute_code",
            self._tool_execute_code,
            (
                "Execute a validated code candidate in the sandbox. "
                "Params: {\"candidate_id\": <int>, \"code\": \"<python code>\"} "
                "— provide code directly if not using candidate_id."
            ),
            phase="action",
        )
        self.register_tool(
            "register_function",
            self._tool_register_function,
            (
                "Register a successfully executed function in the FunctionRegistry. "
                "Call ONLY after execute_code returns status=success. "
                "function_name MUST follow {system}_{action} format. "
                "Params: {\"function_name\": \"<system_action>\", \"candidate_id\": <int>, "
                "\"system\": \"<provider>\", \"capabilities\": [\"...\"], "
                "\"description\": \"<what it does>\"}"
            ),
            phase="action",
        )
        self.register_tool(
            "delegate_research",
            self._tool_delegate_research,
            (
                "Delegate a question to the researcher when self-research via "
                "quick_api_search/read_api_docs has not answered it. "
                "Params: {\"question\": \"<what you need to know>\", \"context\": \"<what you've tried>\"}"
            ),
            phase="thinking",
        )

    async def _execute_tool(self, tool_name: str, params: Dict) -> Dict[str, Any]:
        """Execute tools, auto-running validated code when runtime proof is required."""
        result = await super()._execute_tool(tool_name, params)
        if (
            tool_name not in {"write_code", "repair_atom"}
            or not isinstance(result, dict)
            or result.get("status") != "validated"
            or not self.sandbox
        ):
            return result

        execution_result = await self._tool_execute_code(candidate_id=result["candidate_id"])
        merged = dict(result)
        merged["execution_result"] = execution_result
        if execution_result.get("status") == "success":
            merged["status"] = "success"
            merged["output"] = execution_result.get("output")
            merged["message"] = (
                f"Code validated and executed successfully (candidate_id={result['candidate_id']})."
            )
            # The result is the agent's to read, not the run's to return. Ending
            # the loop here handed callers the sandbox's raw return value as the
            # answer, with the agent never having looked at it: a Drive listing
            # arrived as a dict of ids instead of "your three most recent files
            # are". Proof is still required, by _can_complete, at DONE.
            if _produced_output(execution_result.get("output")):
                merged["message"] += (
                    " Read the result, then answer the task in your own words with "
                    "DONE. If the task needs more, continue."
                )
            else:
                merged["message"] += (
                    " The run returned no value and printed nothing, so there is no "
                    "result to report yet. Return your findings from main() (or print "
                    "them), then finish — or, if the task genuinely has no output, "
                    "finish with DONE and say so explicitly."
                )
        else:
            merged["status"] = "error"
            merged["error"] = execution_result.get("error", "Code execution failed.")
        return merged

    def _repairable_call(self, function_name: str, gap: str = "") -> Optional[Dict[str, Any]]:
        """The observed call a repair or extension is proven against, if any.

        A failed call can be repaired. A call that ran but cannot do what the
        task needs can be extended once the agent names that gap.
        """
        failure = self._failed_atom_calls.get(function_name)
        if failure is not None:
            return {**failure, "kind": "repair"}
        observed = getattr(self, "_observed_atom_calls", {}).get(function_name)
        if observed is not None and str(gap or "").strip():
            return {**observed, "kind": "extension", "gap": str(gap).strip()}
        return None

    @staticmethod
    def _not_repairable(function_name: str) -> Dict[str, Any]:
        return {
            "status": "error",
            "error": (
                f"`{function_name}` neither failed nor was called in this run. Call it first; "
                "if it fails, repair it, and if it runs but cannot do what the task needs, "
                "extend it by stating that gap."
            ),
            "semantic_error": "ATOM_REPAIR_NOT_OBSERVED",
        }

    def _tool_inspect_atom_for_repair(
        self,
        function_name: str,
        gap: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """Expose current source after that exact atom failed, or ran but left a stated gap."""
        call = self._repairable_call(function_name, gap)
        if call is None or self.code_registry is None:
            return self._not_repairable(function_name)
        source = self.code_registry.get_function_code(function_name)
        metadata = self.code_registry.get_function_metadata(function_name) or {}
        if not source:
            return {
                "status": "error",
                "error": f"Registered source for `{function_name}` is unavailable.",
                "semantic_error": "ATOM_SOURCE_UNAVAILABLE",
            }
        return {
            "status": "success",
            "function_name": function_name,
            "system": metadata.get("system"),
            "version": metadata.get("version"),
            "source": source,
            "kind": call["kind"],
            "failed_invocation": call.get("params", {}),
            "failure": call.get("error"),
            "gap": call.get("gap"),
        }

    def _tool_repair_atom(
        self,
        function_name: str,
        code: str,
        gap: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """Validate a replacement tied to one observed failure, or an extension tied to a stated gap."""
        from jarviscore.execution.atom_contract import read_contract

        failure = self._repairable_call(function_name, gap)
        if failure is None or self.code_registry is None:
            return self._not_repairable(function_name)
        metadata = self.code_registry.get_function_metadata(function_name) or {}
        base_version = metadata.get("version")
        if base_version != failure.get("version"):
            return {
                "status": "error",
                "error": (
                    f"`{function_name}` changed from version {failure.get('version')} "
                    f"to {base_version}; inspect the current version before repairing it."
                ),
                "semantic_error": "ATOM_REPAIR_STALE",
            }
        contract = read_contract(
            code,
            system=str(metadata.get("system") or ""),
            expected_name=function_name,
        )
        if not contract.ok or contract.atom is None or contract.atom.legacy:
            return {
                "status": "validation_failed",
                "error": "; ".join(contract.problems) or "Replacement atom contract is invalid.",
                "issues": list(contract.problems),
            }
        current = read_contract(
            self.code_registry.get_function_code(function_name) or "",
            system=str(metadata.get("system") or ""),
            expected_name=function_name,
        ).atom
        if failure["kind"] != "extension" and (
            contract.atom.policy.effect != "read"
            or (current is not None and current.policy.effect != "read")
        ):
            # A repair is proven by running it; for an atom that acts on the world that
            # would perform the effect with nobody's approval, on arguments nobody saw.
            return {
                "status": "error",
                "error": (
                    f"`{function_name}` acts on the world, so it cannot be repaired by running "
                    "the repair. Report what fails; a person fixes and registers it."
                ),
                "semantic_error": "ATOM_REPAIR_WOULD_ACT",
            }
        if failure["kind"] == "extension":
            problem = self._extension_problem(
                self.code_registry.get_function_code(function_name) or "",
                contract.atom,
                str(metadata.get("system") or ""),
            )
            if problem:
                return {
                    "status": "validation_failed",
                    "error": problem,
                    "semantic_error": "ATOM_EXTENSION_NOT_ADDITIVE",
                }
        candidate_id = len(self._candidates) + 1
        self._candidates.append({
            "candidate_id": candidate_id,
            "code": code,
            "system": metadata.get("system"),
            "status": "validated",
            "function_name": function_name,
            "repair_of": function_name,
            "repair_kind": failure["kind"],
            "gap": failure.get("gap"),
            "base_version": base_version,
            "invocation_params": dict(failure.get("params") or {}),
            "ts": time.time(),
        })
        return {
            "candidate_id": candidate_id,
            "status": "validated",
            "function_name": function_name,
            "base_version": base_version,
            "message": (
                f"Replacement for `{function_name}` v{base_version} is contract-valid. "
                "It must execute successfully before registry replacement."
            ),
        }

    @staticmethod
    def _extension_problem(current_source: str, extended, system: str) -> Optional[str]:
        """Why an extension would break existing callers or change authority, if it would."""
        from jarviscore.execution.atom_contract import read_contract

        current = read_contract(current_source, system=system, expected_name=extended.name).atom
        if current is None:
            return "The current atom cannot be read, so it cannot be extended; repair it instead."
        if current.policy.effect != "read":
            return (
                "Only read atoms can be extended: proving an extension re-runs the observed "
                "call, which would repeat a real-world effect."
            )
        if extended.policy != current.policy:
            return "An extension cannot change the atom's effect, approval or consequence."
        existing = {parameter.name: parameter for parameter in current.parameters}
        offered = {parameter.name: parameter for parameter in extended.parameters}
        missing = sorted(set(existing) - set(offered))
        if missing:
            return f"An extension must keep every existing parameter; missing: {', '.join(missing)}."
        newly_required = sorted(
            name for name, parameter in offered.items()
            if name not in existing and parameter.required
        )
        if newly_required:
            return f"New parameters need defaults so existing calls still work: {', '.join(newly_required)}."
        return None

    # ─────────────────────────────────────────────────────────────
    # Tool: check_registry
    # ─────────────────────────────────────────────────────────────

    async def _tool_check_registry(
        self,
        task: str = "",
        system: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Registry-first reuse check."""
        if not self.code_registry:
            return {"found": False, "reason": "No registry configured."}

        try:
            from jarviscore.execution.intent_normalizer import IntentNormalizer
            normalizer = IntentNormalizer(self.llm_client)
            normalized_task = await normalizer.normalize(task)

            matches = self.code_registry.semantic_search(normalized_task, limit=5)

            # The declared provider is not a preference to be outweighed. An atom
            # for another system is not a weaker match, it is the wrong API — and
            # semantic search will happily rank a verified atom from one CRM above
            # a candidate from the one actually being asked about.
            declared = system or (getattr(self, "_run_context", None) or {}).get("system")
            if not declared:
                # Ranking across every provider let word overlap choose one, and
                # it is not a judgement worth trusting to substring counting.
                return {
                    "found": False,
                    "message": (
                        "Name the provider to search within, as system=<name>. "
                        "Which API a task needs is yours to decide; the registry "
                        "only says what already works for a provider you name."
                    ),
                }
            matches = [m for m in matches if m.get("system") == declared]
            if not matches:
                return {
                    "found": False,
                    "system": declared,
                    "message": (
                        f"No function in the registry targets {declared}. "
                        "Write one, and register it against that system so the "
                        "next agent finds it."
                    ),
                }

            # Within the right system, stage decides: something confirmed against a
            # live API beats something only dry-run.
            production = [
                m for m in matches
                if m.get("registry_stage") in ("verified", "golden")
            ]
            top = (production or matches)[0]
            code = self.code_registry.get_function_code(top["function_name"])
            stage = top.get("registry_stage")

            # Surface the reuse candidate's identity in the envelope (#88).
            getattr(self, "_dispatch_metadata", {}).setdefault(
                "registry_match", top["function_name"]
            )

            if stage in ("verified", "golden"):
                message = (
                    f"`{top['function_name']}` is {stage} with "
                    f"{top.get('success_count', 0)} successful execution(s) against a live API."
                )
            else:
                message = (
                    f"`{top['function_name']}` is a {stage}: written for this call and "
                    "dry-run, never confirmed against a live API. Executing it "
                    "successfully is what promotes it to verified."
                )

            return {
                "found": True,
                "function_name": top["function_name"],
                "system": top.get("system"),
                "stage": stage,
                "description": top.get("description"),
                "capabilities": top.get("capabilities", []),
                "success_count": top.get("success_count", 0),
                "code": code,
                "message": message,
            }
        except Exception as exc:
            logger.warning("CoderSubAgent.check_registry failed: %s", exc)
            return {"found": False, "reason": str(exc)}

    # ─────────────────────────────────────────────────────────────
    # Tool: write_code
    # ─────────────────────────────────────────────────────────────

    def _tool_write_code(
        self,
        code: str,
        system: Optional[str] = None,
        atom: Optional[str] = None,
        call: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Record + validate a code candidate, or a new atom proven by one stated call."""

        # Often the agent is the first to work out which provider the task needs.
        # Offerings are refreshed here so a proven atom or a missing consent is
        # discovered at that moment rather than after a failed call.
        access_note = self._refresh_offerings_for(system)

        candidate_id = len(self._candidates) + 1
        if atom:
            return self._new_atom_candidate(candidate_id, code, system, atom, call)

        contract_text = (
            f"{getattr(self, '_current_task', '')}\n"
            f"{(getattr(self, '_run_context', {}) or {}).get('system_prompt', '')}"
        ).lower()
        if "blob_path" in contract_text and "blob_path(" not in code:
            candidate = {
                "candidate_id": candidate_id,
                "code": code,
                "system": system,
                "status": "validation_failed",
                "validation_error": "Contract requires blob_path(), but generated code does not call it.",
                "ts": time.time(),
            }
            self._candidates.append(candidate)
            return {
                "candidate_id": candidate_id,
                "status": "validation_failed",
                "error": "Contract requires blob_path(), but generated code does not call it.",
                "issues": [
                    {
                        "code": "missing_blob_path",
                        "message": (
                            "The task or system prompt explicitly requires blob_path(). "
                            "Rewrite the code to call dest = blob_path(<filename>) and write to dest."
                        ),
                        "severity": "error",
                    }
                ],
                "instruction": (
                    "Call write_code again with corrected code that uses blob_path(...). "
                    "Do NOT call execute_code for this candidate."
                ),
            }

        # Run ValidationLayer
        try:
            from jarviscore.execution.validation import ValidationLayer
            vl = ValidationLayer()
            vresult = vl.validate_pre_execution(code)
        except ImportError:
            vresult = None
            logger.warning("CoderSubAgent: ValidationLayer not available, skipping pre-validation")

        if vresult is not None and not vresult.is_valid:
            candidate = {
                "candidate_id": candidate_id,
                "code": code,
                "system": system,
                "status": "validation_failed",
                "validation_error": vresult.summary(),
                "ts": time.time(),
            }
            self._candidates.append(candidate)

            return {
                "candidate_id": candidate_id,
                "status": "validation_failed",
                "error": vresult.summary(),
                "issues": [
                    {"code": i.code, "message": i.message, "severity": i.severity.value}
                    for i in vresult.issues
                ],
                "instruction": (
                    "Fix the listed issues and call write_code again with corrected code. "
                    "Do NOT call execute_code until you have a candidate with status=validated."
                ),
            }

        candidate = {
            "candidate_id": candidate_id,
            "code": code,
            "system": system,
            "status": "validated",
            "ts": time.time(),
        }
        self._candidates.append(candidate)

        result = {
            "candidate_id": candidate_id,
            "status": "validated",
            "length": len(code),
            "message": f"Code validated (candidate_id={candidate_id}). Call execute_code next.",
        }
        if access_note:
            result["system_access"] = access_note
        return result

    def _new_atom_candidate(self, candidate_id, code, system, name, call) -> Dict[str, Any]:
        """A new read atom for an operation no registered atom covers, proven by one stated call."""
        from jarviscore.execution.atom_contract import invocation, read_contract

        def refused(error, semantic):
            return {"candidate_id": candidate_id, "status": "validation_failed",
                    "error": error, "semantic_error": semantic}

        if not system:
            return refused("A new atom needs system=<provider>.", "ATOM_SYSTEM_REQUIRED")
        if self.code_registry is not None and self.code_registry.get_function_metadata(name):
            return refused(
                f"`{name}` is already registered; repair or extend it with "
                "inspect_atom_for_repair and repair_atom instead of replacing it.",
                "ATOM_ALREADY_REGISTERED",
            )
        contract = read_contract(code, system=system, expected_name=name)
        if not contract.ok or contract.atom is None or contract.atom.legacy:
            return refused("; ".join(contract.problems) or "Atom contract is invalid.",
                           "ATOM_CONTRACT_INVALID")
        if contract.atom.policy.effect != "read":
            return refused(
                "Only read atoms are proven by running them; an atom with real-world "
                "effects cannot be proven by performing that effect unapproved.",
                "ATOM_PROOF_WOULD_ACT",
            )
        params = dict(call or {})
        try:
            invocation(contract.atom, params)
        except ValueError as exc:
            return refused(str(exc), "ATOM_PARAMETERS_INVALID")
        self._candidates.append({
            "candidate_id": candidate_id,
            "code": code,
            "system": system,
            "status": "validated",
            "function_name": name,
            "new_atom": name,
            "invocation_params": params,
            "ts": time.time(),
        })
        return {
            "candidate_id": candidate_id,
            "status": "validated",
            "function_name": name,
            "message": (
                f"New atom `{name}` is contract-valid. It runs once with the stated call; "
                "register it after that succeeds."
            ),
        }

    # ─────────────────────────────────────────────────────────────
    # Tool: validate_code
    # ─────────────────────────────────────────────────────────────

    def _tool_validate_code(self, code: str, **kwargs) -> Dict[str, Any]:
        """Explicit validation — syntax check + full ValidationLayer."""
        try:
            ast.parse(code)
        except SyntaxError as e:
            return {
                "valid": False,
                "error": f"SyntaxError at line {e.lineno}: {e.msg}",
                "line": e.lineno,
            }

        try:
            from jarviscore.execution.validation import ValidationLayer
            vresult = ValidationLayer().validate_pre_execution(code)
            return {
                "valid": vresult.is_valid,
                "summary": vresult.summary(),
                "issues": [
                    {"code": i.code, "message": i.message, "severity": i.severity.value}
                    for i in vresult.issues
                ],
            }
        except ImportError:
            return {"valid": True, "summary": "ValidationLayer unavailable — syntax OK only."}

    # ─────────────────────────────────────────────────────────────
    # Tool: execute_code
    # ─────────────────────────────────────────────────────────────

    async def _tool_execute_code(
        self,
        candidate_id: Optional[int] = None,
        code: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Execute code in the sandbox."""
        if not self.sandbox:
            return {"status": "error", "error": "No sandbox configured for this agent."}

        exec_code = code
        candidate = None

        if candidate_id is not None:
            candidate = self._get_candidate(candidate_id)
            if not candidate:
                return {
                    "status": "error",
                    "error": f"candidate_id={candidate_id} not found. "
                             "Call write_code first to create a candidate.",
                }
            if candidate.get("status") == "validation_failed":
                return {
                    "status": "error",
                    "error": (
                        f"candidate_id={candidate_id} failed validation. "
                        "Fix the issues and call write_code again."
                    ),
                }
            exec_code = candidate["code"]

        if candidate and (candidate.get("repair_of") or candidate.get("new_atom")):
            from jarviscore.execution.atom_contract import invocation, read_contract

            proving = str(candidate.get("repair_of") or candidate["new_atom"])
            contract = read_contract(
                exec_code or "",
                system=str(candidate.get("system") or ""),
                expected_name=proving,
            )
            if not contract.ok or contract.atom is None:
                return {
                    "status": "error",
                    "error": "; ".join(contract.problems) or "Replacement atom contract is invalid.",
                    "semantic_error": "ATOM_REPAIR_INVALID",
                }
            repair_atom = contract.atom
            if repair_atom.policy.effect != "read":
                # Proving it would perform its effect unapproved (see _tool_repair_atom).
                return {
                    "status": "error",
                    "error": "An atom that acts on the world is not proven by running it.",
                    "semantic_error": "ATOM_PROOF_WOULD_ACT",
                }
            invocation_params = dict(candidate.get("invocation_params") or {})
            exec_code = f"{exec_code}\n\n{invocation(repair_atom, invocation_params)}"
            kwargs["_internal_atom"] = (
                repair_atom,
                self._atom_action_id(repair_atom, invocation_params),
            )

        if not exec_code:
            return {"status": "error", "error": "No code provided to execute_code."}

        # Inject system bundle if needed
        if self.code_registry:
            try:
                systems = self.code_registry.detect_system_dependencies(exec_code)
                if systems:
                    exec_code = self.code_registry.prepare_code_with_bundle(
                        exec_code, systems[0]
                    )
            except Exception as exc:
                logger.warning("CoderSubAgent: bundle injection failed — %s", exc)

        # Build execution context — safe task metadata only.
        # Credentials are NEVER injected here. The sandbox receives
        # _nexus_connection_id (opaque) via _run_context, which is then
        # used exclusively by nexus_call() inside the sandbox.
        exec_context: Dict[str, Any] = {}
        if hasattr(self, '_run_context') and self._run_context:
            SAFE_KEYS = {"task", "system", "workflow_id", "step_id",
                         "prior_outputs", "registry_candidate",
                         "_nexus_connection_id", "_nexus_provider"}
            for k in SAFE_KEYS:
                if k in self._run_context:
                    exec_context[k] = self._run_context[k]
        internal_atom = kwargs.get("_internal_atom")
        offered_atoms = getattr(self, "_atoms", {})
        proven_name = candidate and (candidate.get("repair_of") or candidate.get("new_atom"))
        repair_authorized = bool(
            proven_name
            and isinstance(internal_atom, tuple)
            and len(internal_atom) == 2
            and internal_atom[0].name == proven_name
        )
        if (
            isinstance(internal_atom, tuple)
            and len(internal_atom) == 2
            and (
                internal_atom[0] in offered_atoms.values()
                or repair_authorized
            )
        ):
            atom, action_id = internal_atom
            from jarviscore.control.operations import read_operations

            if candidate and (candidate.get("new_atom") or candidate.get("repair_of")):
                code_origin = "model"
            elif kwargs.get("_shipped_atom") is not None:
                code_origin = "shipped"
            else:
                code_origin = "registry"
            # What this exact code can send, read before it runs; the broker holds every
            # call to it. Parent-side only: none of this reaches the child process.
            required, binding, approver = (tuple(kwargs.get("_approval") or ()) + (False, None, None))[:3]
            grant = {
                "atom": atom.name,
                "effect": atom.policy.effect,
                "code_origin": code_origin,
                "contract": read_operations(exec_code, atom.name),
                # The approval this run of the atom carries, checked by the broker.
                "approval_required": bool(required),
                "approval": binding,
                # Who approved, and what they hold: an approved_by scope is checked on the request.
                "approver": approver,
                "preview": kwargs.get("_preview"),
            }
            exec_context["_atom_authority"] = {
                **grant,
                "system": str(atom.system or candidate and candidate.get("system") or "").lower(),
            }
            if not (candidate and candidate.get("new_atom")):
                exec_context["_mutation_authority"] = {
                    **grant,
                    "action_id": str(action_id),
                }
        if self.code_registry is not None:
            exec_context["_atoms_for_system"] = self._registered_atom_names

        start_ts = time.time()
        shipped = kwargs.get("_shipped_atom")
        from jarviscore.execution.coder_sandbox import BashPermissionError

        try:
            if shipped is not None and hasattr(self.sandbox, "execute_shipped_atom"):
                atom, params = shipped
                result = await self.sandbox.execute_shipped_atom(
                    atom, params, context=exec_context or None
                )
            else:
                result = await self.sandbox.execute(exec_code, context=exec_context or None)
        except BashPermissionError as exc:
            # A refusal is something to work around with other tools, not the end of the step.
            return {
                "status": "error",
                "error": f"{exc} Continue with the other tools available to you.",
                "semantic_error": "CODE_EXECUTION_UNAVAILABLE",
            }
        exec_time = time.time() - start_ts


        # Classify auth outcomes from what the credential boundary recorded.
        access_failure = result.get("access_failure")
        if access_failure:
            provider = access_failure.get("provider")
            auth_category = classify_access_failure(
                access_failure, self._connection_state(provider).value
            )
            if auth_category:
                result["auth_error_type"] = auth_category
                result["hitl_required"] = True
                result["hitl_reason"] = auth_category

        # Evaluator hook: check semantic success
        if result.get("status") == "success":
            output = result.get("output", {})
            if isinstance(output, dict):
                if output.get("success") is False or output.get("status") in ["failure", "error"]:
                    result["status"] = "failure"
                    result["error"] = output.get("error", output.get("reason", "Semantic failure: Task executed but returned a failure status."))
                    result["semantic_success"] = False

        # Resolve exact dependency artifacts before product schema validation.
        required_reference_paths = tuple(
            (getattr(self, "_run_context", {}) or {}).get(
                "artifact_reference_paths", ()
            )
        )
        if result.get("status") == "success" and required_reference_paths:
            from jarviscore.kernel.state import (
                ArtifactReferenceError,
                hydrate_artifact_references,
            )

            try:
                output_data = result.get("output", {})
                if isinstance(output_data, dict) and "data" in output_data:
                    output_data = dict(output_data)
                    output_data["data"] = hydrate_artifact_references(
                        output_data["data"],
                        previous_step_results=(
                            (getattr(self, "_run_context", {}) or {}).get(
                                "previous_step_results", {}
                            )
                        ),
                        required_reference_paths=required_reference_paths,
                    )
                    result["output"] = output_data
                else:
                    result["output"] = hydrate_artifact_references(
                        output_data,
                        previous_step_results=(
                            (getattr(self, "_run_context", {}) or {}).get(
                                "previous_step_results", {}
                            )
                        ),
                        required_reference_paths=required_reference_paths,
                    )
            except ArtifactReferenceError as exc:
                result["status"] = "failure"
                result["error"] = f"Artifact composition failed: {exc}"
                result["semantic_success"] = False

        # Pydantic schema validation
        output_schema = (getattr(self, '_run_context', {}) or {}).get("output_schema")
        if result.get("status") == "success" and output_schema:
            try:
                output_data = result.get("output", {})
                if isinstance(output_data, dict) and "data" in output_data:
                    data_to_validate = output_data["data"]
                else:
                    data_to_validate = output_data
                output_schema.model_validate(data_to_validate)
            except Exception as e:
                result["status"] = "failure"
                result["error"] = f"Output schema validation failed: {str(e)}"
                result["semantic_success"] = False

        if candidate:
            candidate["status"] = result.get("status", "unknown")
            candidate["execution_time"] = exec_time
            candidate["error"] = result.get("error")

        result["execution_time"] = exec_time
        result["candidate_id"] = candidate_id

        # Both outcomes are evidence about the atom. A refusal at the credential
        # boundary is not: the atom never ran, so it says nothing about it.
        if (
            self.code_registry
            and candidate
            and candidate.get("function_name")
            and not candidate.get("repair_of")
            and result.get("status") in ("success", "failure")
            and not result.get("access_failure")
        ):
            try:
                self.code_registry.update_execution_stats(
                    candidate["function_name"],
                    success=result["status"] == "success",
                    execution_time=exec_time,
                    error_type=result.get("error_type"),
                )
            except Exception as exc:
                logger.warning(
                    "Failed to update execution stats for %s: %s",
                    candidate["function_name"],
                    exc,
                )

        return result

    # ─────────────────────────────────────────────────────────────
    # Tool: register_function
    # ─────────────────────────────────────────────────────────────

    def _tool_register_function(
        self,
        function_name: str,
        candidate_id: Optional[int] = None,
        code: Optional[str] = None,
        system: Optional[str] = None,
        capabilities: Optional[List[str]] = None,
        description: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """Promote a successfully executed candidate to the FunctionRegistry."""
        if not self.code_registry:
            return {"status": "error", "error": "No code_registry configured."}

        if candidate_id is None:
            return {
                "status": "error",
                "error": "candidate_id is required; registry writes require successful execution evidence.",
                "semantic_error": "REGISTRY_EXECUTION_PROOF_REQUIRED",
            }
        candidate = self._get_candidate(candidate_id)
        if candidate is None:
            return {"status": "error", "error": f"candidate_id={candidate_id} not found."}
        if candidate.get("status") != "success":
            return {
                "status": "error",
                "error": (
                    f"candidate_id={candidate_id} has status={candidate.get('status')!r}; "
                    "execute_code must succeed before registration."
                ),
                "semantic_error": "REGISTRY_EXECUTION_PROOF_REQUIRED",
            }
        final_code = candidate.get("code", code)
        system = system or candidate.get("system")
        repair_of = candidate.get("repair_of")
        if repair_of:
            if function_name != repair_of:
                return {
                    "status": "error",
                    "error": f"A repair for `{repair_of}` cannot be registered as `{function_name}`.",
                    "semantic_error": "ATOM_REPAIR_IDENTITY_MISMATCH",
                }
            current = self.code_registry.get_function_metadata(repair_of) or {}
            if current.get("version") != candidate.get("base_version"):
                return {
                    "status": "error",
                    "error": (
                        f"`{repair_of}` changed after this repair began; inspect and repair "
                        "the current registry version."
                    ),
                    "semantic_error": "ATOM_REPAIR_STALE",
                }
            description = description or str(current.get("description") or "")
            capabilities = capabilities or list(current.get("capabilities") or [])

        if not final_code:
            return {"status": "error", "error": "No code to register."}

        # ── Naming enforcement (Coder-side) ──
        # The registry also does soft-correction, but the Coder should use
        # the correct {system}_{action} convention from the start.
        if system:
            from jarviscore.execution.code_registry import FunctionRegistry
            function_name = FunctionRegistry.validate_function_name(
                function_name, system
            )

        if not description:
            return {
                "status": "error",
                "error": (
                    "description is REQUIRED for register_function. "
                    "Provide a brief description of what the function does."
                ),
            }

        metadata = {
            "system": system,
            "capabilities": capabilities or [],
            "description": description,
            "agent_id": self.agent_id,
            "tags": [system] if system else [],
        }
        if repair_of:
            metadata["repair_of_version"] = candidate.get("base_version")
            metadata["repair_failure"] = (
                f"Extended: {candidate.get('gap')}"
                if candidate.get("repair_kind") == "extension"
                else self._failed_atom_calls.get(str(repair_of), {}).get("error")
            )

        success = self.code_registry.register_function(
            function_name=function_name,
            function=final_code,
            metadata=metadata,
        )
        self._registered_this_run = bool(success)

        if success:
            self.code_registry.update_execution_stats(
                function_name,
                success=True,
                execution_time=float(candidate.get("execution_time") or 0.0),
            )
            # Registry identity for the result envelope (issue #88): the
            # promoted function's name IS its registry id.
            getattr(self, "_dispatch_metadata", {})["function_id"] = function_name
            candidate["function_name"] = function_name
            candidate["status"] = "registered"
            self._callable_atoms_by_system.pop(str(system or ""), None)
            if repair_of and repair_of in getattr(self, "_atoms", {}):
                self._reoffer_atom(repair_of)
            elif candidate.get("new_atom") == function_name:
                self._reoffer_atom(function_name, system=str(system or ""))

            return {
                "status": "registered",
                "function_name": function_name,
                "system": system,
                "message": (
                    f"Function `{function_name}` registered successfully. "
                    "It will graduate from CANDIDATE → VERIFIED → GOLDEN as it succeeds."
                ),
            }
        else:
            return {
                "status": "error",
                "error": f"Registry registration failed for `{function_name}`.",
            }

    # ─────────────────────────────────────────────────────────────
    # Tool: delegate_research
    # ─────────────────────────────────────────────────────────────

    def _tool_delegate_research(
        self,
        question: str,
        context: str = "",
        **kwargs,
    ) -> Dict[str, Any]:
        """
        Delegate a question to the researcher subagent.
        """
        # Signal to the kernel that research is needed.
        # The kernel will read signal_researcher from the output metadata
        # and dispatch a ResearcherSubAgent.
        return {
            "status": "delegated",
            "question": question,
            "context": context,
            "signal_researcher": True,
            "message": (
                "Research request queued for the Kernel. "
                "The Kernel will dispatch a Researcher and retry your task "
                "with the research findings. Call DONE now to hand off."
            ),
        }

    # ─────────────────────────────────────────────────────────────
    # Tool: quick_api_search (Self-Research)
    # ─────────────────────────────────────────────────────────────

    async def _tool_quick_api_search(
        self,
        query: str,
        **kwargs,
    ) -> Dict[str, Any]:
        """Fast-twitch web search for API documentation.

        Restricted to 3 results to prevent context bloat. Smart truncation
        to ~8KB around query keywords. Ported from IA CoderAgent's
        quick_internet_search pattern.
        """
        if not self.search_client:
            return {
                "status": "unavailable",
                "message": (
                    "No search_client configured. Try check_registry "
                    "or delegate_research instead."
                ),
            }

        logger.info("[CODER] quick_api_search: %s", query)

        try:
            results = self.search_client.search(query, max_results=3)
            if hasattr(results, "__await__"):
                results = await results

            # If search_client supports extract_content, get the first result's content
            extracted = {}
            if hasattr(self.search_client, "extract_content") and results:
                first_url = None
                if isinstance(results, list) and results:
                    first_url = results[0].get("url") if isinstance(results[0], dict) else None
                elif isinstance(results, dict):
                    items = results.get("results", results.get("search_results", []))
                    if items and isinstance(items, list):
                        first_url = items[0].get("url") if isinstance(items[0], dict) else None

                if first_url:
                    try:
                        content_result = self.search_client.extract_content(
                            first_url, max_length=10000
                        )
                        if hasattr(content_result, "__await__"):
                            content_result = await content_result

                        if isinstance(content_result, dict) and content_result.get("success"):
                            content = content_result.get("content", "")

                            # Smart truncation: find the most keyword-dense 8KB window
                            if content and len(content) > 8000:
                                keywords = [
                                    w.lower()
                                    for w in query.split()
                                    if len(w) > 3
                                    and w.lower()
                                    not in {
                                        "how", "the", "and", "for", "with",
                                        "api", "rest", "what", "does",
                                    }
                                ]
                                best_idx, max_matches = 0, 0
                                chunk_size = 4000
                                for i in range(0, len(content) - chunk_size, chunk_size // 2):
                                    chunk = content[i : i + chunk_size].lower()
                                    matches = sum(1 for k in keywords if k in chunk)
                                    if matches > max_matches:
                                        max_matches = matches
                                        best_idx = i

                                start = max(0, best_idx - 2000)
                                end = min(len(content), start + 8000)
                                prefix = "... [TRUNCATED] ...\n" if start > 0 else ""
                                suffix = "\n... [TRUNCATED]" if end < len(content) else ""
                                content = prefix + content[start:end] + suffix

                            extracted = {
                                "url": first_url,
                                "title": content_result.get("title", ""),
                                "content": content,
                            }
                    except Exception as exc:
                        logger.debug("quick_api_search extract_content failed: %s", exc)

            return {
                "status": "success",
                "query": query,
                "snippets": results if isinstance(results, list) else [],
                "extracted_content": extracted,
            }

        except Exception as exc:
            logger.warning("quick_api_search failed: %s", exc)
            return {"status": "error", "error": str(exc)}

    # ─────────────────────────────────────────────────────────────
    # Tool: read_api_docs (Self-Research)
    # ─────────────────────────────────────────────────────────────

    async def _tool_read_api_docs(
        self,
        url: str,
        **kwargs,
    ) -> Dict[str, Any]:
        """Read content from a single API documentation URL.

        Content truncated to 10KB. Ported from ResearcherSubAgent._tool_read_url.
        """
        if not self.search_client:
            return {
                "status": "unavailable",
                "message": "No search_client configured.",
            }

        logger.info("[CODER] read_api_docs: %s", url)

        try:
            if not hasattr(self.search_client, "extract_content"):
                return {
                    "status": "unavailable",
                    "message": "search_client does not support extract_content().",
                }

            result = self.search_client.extract_content(url, max_length=12000)
            if hasattr(result, "__await__"):
                result = await result

            if isinstance(result, dict):
                if result.get("success"):
                    content = result.get("content", "")
                    if len(content) > 10000:
                        content = content[:10000] + "\n\n... [truncated at 10KB]"
                    return {
                        "status": "success",
                        "title": result.get("title", ""),
                        "content": content,
                        "word_count": result.get("word_count", 0),
                    }
                else:
                    return {
                        "status": "error",
                        "error": result.get("error", "Extraction failed"),
                    }
            else:
                content = str(result)
                if len(content) > 10000:
                    content = content[:10000] + "\n\n... [truncated at 10KB]"
                return {"status": "success", "content": content}

        except Exception as exc:
            logger.warning("read_api_docs failed: %s", exc)
            return {"status": "error", "error": str(exc)}

    # ─────────────────────────────────────────────────────────────
    # Candidate Store Helpers
    # ─────────────────────────────────────────────────────────────

    def _get_candidate(self, candidate_id: int) -> Optional[Dict[str, Any]]:
        """Retrieve candidate by ID (1-indexed)."""
        for c in self._candidates:
            if c.get("candidate_id") == candidate_id:
                return c
        return None

    @property
    def candidates(self) -> List[Dict[str, Any]]:
        """All candidates generated during this run (audit trail)."""
        return list(self._candidates)

    def _save_subagent_state(self, state: KernelState) -> None:
        state.internal_variables["_coder_candidates"] = self._candidates

    def _restore_subagent_state(self, state: KernelState) -> None:
        self._candidates = list(state.internal_variables.get("_coder_candidates") or [])

    def _replay_facts(self) -> Dict[str, Any]:
        return {
            "atom_tools": list(getattr(self, "_atom_tools", None) or ()),
            "out_of_reach": {name: list(value) for name, value in (getattr(self, "_out_of_reach", None) or {}).items()},
        }

    def _restore_replay_facts(self, facts: Dict[str, Any]) -> None:
        self._atom_tools = list(facts.get("atom_tools") or ())
        self._out_of_reach = {name: tuple(value) for name, value in (facts.get("out_of_reach") or {}).items()}

    # ─────────────────────────────────────────────────────────────
    # Run Override
    # ─────────────────────────────────────────────────────────────

    async def run(self, task, context=None, max_turns=15, model=None, **kwargs):
        """Fresh candidate list per run — no state bleed between tasks."""
        self._candidates = []
        self._registered_this_run = False
        self._current_task = str(task)
        self._run_context = context or {}
        await self._sync_connections()
        declared_systems = [
            str(value) for value in self._run_context.get("systems", [])
            if str(value)
        ]
        if len(declared_systems) > 1:
            self._prepare_access_for_systems(declared_systems)
        else:
            self._prepare_access(self._resolved_system())
        try:
            return await super().run(task, context, max_turns, model, **kwargs)
        finally:
            self._current_task = ""
            self._run_context = {}

    def _resolved_system(self) -> Optional[str]:
        """The system whose capabilities belong in this dispatch.

        A declared system is the task naming a provider. A registry candidate is
        the registry having already found the provider's verified atom for this
        task. Both identify the same thing, so both make the atoms callable.
        Only the declared one carries credential-gate semantics; that stays in
        the kernel and is deliberately not read here.
        """
        declared = self._run_context.get("system")
        if declared:
            return str(declared)
        candidate = self._run_context.get("registry_candidate") or {}
        resolved = candidate.get("system") if isinstance(candidate, dict) else None
        return str(resolved) if resolved else None

    def _valid_atoms(self, system: Optional[str]) -> Dict[str, Any]:
        """The atoms for a system that are actually callable in their current shape."""
        from jarviscore.execution.atom_contract import read_contract

        atoms: Dict[str, Any] = {}
        if not system or not self.code_registry:
            return atoms
        requested_effect = str(self._run_context.get("effect") or "").strip()
        allowed_effects = {
            "read": {"read"},
            "propose": {"read"},
            "write": {"read", "write"},
            "notify": {"read", "notify"},
            "destructive": {"read", "destructive"},
            "final_response": {"read"},
        }.get(requested_effect)
        for entry in self.code_registry.get_functions_by_system(system):
            name = entry.get("function_name")
            code = self.code_registry.get_function_code(name) if name else None
            if not code:
                continue
            contract = read_contract(code, system=system, expected_name=name)
            atom = contract.atom
            # Only the current shape is offered; a legacy atom cannot be called.
            if not contract.ok or atom is None or atom.legacy:
                continue
            if allowed_effects is not None and atom.policy.effect not in allowed_effects:
                continue
            atoms[name] = atom
        return atoms

    def _offer_system_capabilities(self, system: Optional[str]) -> None:
        """Register the connected system's atoms as tools for this dispatch.

        A capability the agent has to remember to go looking for is one it will
        sometimes skip, and it did. These arrive the way every other tool does,
        so using them is the default path rather than a decision.
        """
        self._offer_system_capabilities_for([system] if system else [])

    def _offer_system_capabilities_for(self, systems: List[str]) -> None:
        """Offer current-effect atoms from every connected authorized provider."""
        for name in getattr(self, "_atom_tools", ()):
            self._tools.pop(name, None)
        self._atom_tools = []
        self._atoms = {}
        for system in systems:
            self._atoms.update(self._valid_atoms(system))
        # What the person can never do is shown as refused, never run: an agent that cannot see
        # the capability it was asked for reaches for the nearest one it can (measured live).
        self._out_of_reach = {}
        if self._scopes_active():
            for name, atom in list(self._atoms.items()):
                needed = self._scope_out_of_reach(atom, self._atom_source(atom))
                if needed:
                    self._out_of_reach[name] = (needed, atom.describe())
                    del self._atoms[name]
                    self.register_tool(
                        name,
                        self._refused_atom_tool(name, atom, needed),
                        f"OUT OF REACH for this person (needs the scope {needed}): {atom.describe()} "
                        "Calling it does nothing and returns the refusal.",
                        phase="action",
                        parameters=_atom_parameters_schema(atom),
                    )
                    self._atom_tools.append(name)

        for name, atom in self._atoms.items():
            self.register_tool(
                name,
                self._atom_tool(name),
                f"{atom.describe()} Runs against {atom.system} with "
                "credentials resolved outside the sandbox; you never handle them.",
                phase="action",
                parameters=_atom_parameters_schema(atom),
            )
            self._atom_tools.append(name)

        if self._atom_tools:
            self._log.info(
                "Offering %d capability(ies) across %s: %s",
                len(self._atom_tools), ", ".join(systems), ", ".join(self._atom_tools),
            )

    @staticmethod
    def _verified_operations(atom, code: Optional[str], policy) -> Optional[Any]:
        """The operations ``atom``'s code sends, when all are known; read only where scopes apply."""
        if policy.scopes is None or not policy.scopes.active or not code:
            return None
        from jarviscore.control.operations import read_operations

        contract = read_operations(code, atom.name)
        return contract.operations if contract.verified else None

    @staticmethod
    def _scopes_active() -> bool:
        from jarviscore.control.policy import current_policy

        section = current_policy().scopes
        return section is not None and section.active

    def _atom_source(self, atom) -> Optional[str]:
        from jarviscore.execution.atom_contract import shipped_source

        try:
            registry = getattr(self, "code_registry", None)
            return (registry.get_function_code(atom.name) if registry is not None else None) or shipped_source(atom)
        except Exception:  # noqa: BLE001 - unknown operations leave the atom offered
            return None

    @staticmethod
    def _scope_out_of_reach(atom, code: Optional[str] = None) -> Optional[str]:
        """The scope ``atom`` always needs that the person this work is for does not hold."""
        from jarviscore.control.policy import current_policy

        section = current_policy().scopes
        if section is None or not section.active:
            return None
        from jarviscore.control.scopes import current_person, out_of_reach

        operations = None
        if code:
            from jarviscore.control.operations import read_operations

            contract = read_operations(code, atom.name)
            operations = contract.operations if contract.verified else None
        return out_of_reach(section, current_person(section), atom.system, atom.name,
                            atom.policy.effect, operations)

    def _registered_atom_names(self, system: str) -> List[str]:
        """Callable atoms the registry holds for a system; provider access goes through them."""
        cache = self._callable_atoms_by_system
        if system not in cache:
            from jarviscore.execution.atom_contract import read_contract

            names = []
            for entry in self.code_registry.get_functions_by_system(system):
                name = entry.get("function_name")
                code = self.code_registry.get_function_code(name) if name else None
                atom = read_contract(code or "", system=system, expected_name=name).atom
                if atom is not None and not atom.legacy:
                    names.append(name)
            cache[system] = sorted(names)
        return cache[system]

    def _reoffer_atom(self, name: str, system: str = "") -> None:
        """Offer the registry's current version of an atom the agent just repaired, extended or created."""
        from jarviscore.execution.atom_contract import read_contract

        current = getattr(self, "_atoms", {}).get(name)
        system = current.system if current is not None else system
        code = self.code_registry.get_function_code(name) if self.code_registry else None
        atom = read_contract(code or "", system=system, expected_name=name).atom
        if atom is None:
            return
        if self._scopes_active() and self._scope_out_of_reach(atom, code):
            return
        if not hasattr(self, "_atoms"):
            self._atoms = {}
        self._atoms[name] = atom
        if name not in getattr(self, "_atom_tools", []):
            self._atom_tools = [*getattr(self, "_atom_tools", []), name]
        self.register_tool(
            name,
            self._atom_tool(name),
            f"{atom.describe()} Runs against {atom.system} with "
            "credentials resolved outside the sandbox; you never handle them.",
            phase="action",
            parameters=_atom_parameters_schema(atom),
        )
        self._failed_atom_calls.pop(name, None)
        self._observed_atom_calls.pop(name, None)

    async def _sync_connections(self) -> None:
        """Learn what the gateway holds before deciding what to offer.

        Offerings are decided synchronously during the run, so the gateway is
        asked once here. Without it a consent completed in the previous run is
        invisible and the agent asks for access it already has.
        """
        manager = self.auth_manager
        if manager is None or not hasattr(manager, "discover_all"):
            return
        try:
            from jarviscore.nexus.store import ConnectionState, get_store

            store = get_store()
            providers = store.list()
            await manager.discover_all(providers)
            self._run_context["connected_providers"] = sorted(
                provider for provider in providers
                if manager.is_connected(provider)
                or store.connection_state(provider) is ConnectionState.CONNECTED
            )
        except Exception as exc:
            self._log.debug("Connection sync unavailable: %s", exc)

    def _connection_state(self, system: Optional[str]):
        from jarviscore.nexus.store import ConnectionState, get_store

        if not system or not getattr(self, "provider_access", True):
            return ConnectionState.ABSENT
        # The gateway knows what has been connected; the vault knows what was
        # registered here. A token that landed elsewhere lives only in the first.
        connected_at_gateway = getattr(self.auth_manager, "is_connected", None)
        if callable(connected_at_gateway) and connected_at_gateway(system):
            return ConnectionState.CONNECTED
        try:
            return get_store().connection_state(system)
        except Exception as exc:
            self._log.debug("Connection state unavailable for %s: %s", system, exc)
            return ConnectionState.ABSENT

    def _connection_handle(self, system: str) -> str:
        """What the sandbox should call through for this system."""
        manager = getattr(self, "auth_manager", None)
        found = manager.connection_handle(system) if manager is not None and hasattr(manager, "connection_handle") else None
        # Local-vault mode: the handle is the provider name.
        return found if isinstance(found, str) and found else system

    def _prepare_access(self, system: Optional[str]) -> None:
        """Offer what this system can do right now, and nothing it cannot.

        Offering an atom for a provider with no usable credential produces a
        confident call that cannot be signed, which reads as a broken capability
        rather than a missing connection.
        """
        from jarviscore.nexus.store import ConnectionState

        self._offered_system = system
        connected = self._connection_state(system) is ConnectionState.CONNECTED
        self._offer_system_capabilities(system if connected else None)
        self._offer_access_request(system)
        if connected and system:
            # Keeps the credential and the capability pointing at the same provider.
            if self._run_context.get("_nexus_provider") != system:
                self._run_context["_nexus_connection_id"] = self._connection_handle(system)
                self._run_context["_nexus_provider"] = system

    def _prepare_access_for_systems(self, systems: List[str]) -> None:
        """Expose read-capable connected systems without choosing one for the agent."""
        from jarviscore.nexus.store import ConnectionState

        unique = list(dict.fromkeys(systems))
        connected = [
            system for system in unique
            if self._connection_state(system) is ConnectionState.CONNECTED
        ]
        self._offered_system = ",".join(unique)
        self._offer_system_capabilities_for(connected)
        self._offer_access_request()
        self._run_context.pop("_nexus_connection_id", None)
        self._run_context.pop("_nexus_provider", None)

    def _refresh_offerings_for(self, system: Optional[str]) -> Optional[str]:
        """Re-offer for a system named after the run began; note what changed."""
        if not system or system == getattr(self, "_offered_system", None):
            return None
        self._prepare_access(system)
        if self._atom_tools:
            return (
                f"{system} has {len(self._atom_tools)} proven capabilities, now in "
                f"your tools: {', '.join(self._atom_tools)}. Prefer them over code "
                "that repeats what they already do."
            )
        if self._access_tools:
            return (
                f"{system}'s app is registered but no account is connected, so no "
                "call to it can be signed, and its capabilities are held back "
                "until one is. request_access is now in your tools; it asks a "
                "human to consent and returns when they have."
            )
        return None

    def _providers_awaiting_consent(self) -> List[Tuple[str, int]]:
        """Registered providers missing usable credentials, and what each unlocks.

        Two sources, because consent is lost two ways: an app registered and
        never connected (the vault knows), or a connection the broker has since
        marked as needing re-consent (the auth manager knows).
        """
        pending: Dict[str, int] = {}
        if not getattr(self, "provider_access", True):
            return []
        connected_at_gateway = getattr(self.auth_manager, "is_connected", lambda _p: False)
        try:
            from jarviscore.nexus.store import get_store
            store = get_store()
            for provider in store.list():
                # The vault holds only the app; the token may have landed at the
                # gateway. Asking again for access already granted is the exact
                # thing this whole path exists to stop.
                from jarviscore.nexus.store import ConnectionState
                state_fn = getattr(store, "connection_state", None)
                awaiting = (
                    state_fn(provider) is ConnectionState.REGISTERED
                    if state_fn is not None
                    else store.needs_consent(provider)
                )
                if awaiting and not connected_at_gateway(provider):
                    pending[provider] = len(self._valid_atoms(provider))
        except Exception as exc:
            self._log.debug("Consent states unavailable: %s", exc)
        manager = self.auth_manager
        if manager is not None and hasattr(manager, "providers_needing_attention"):
            for provider in manager.providers_needing_attention():
                pending.setdefault(provider, len(self._valid_atoms(provider)))
        return sorted(pending.items())

    def _offer_access_request(self, system: Optional[str] = None) -> None:
        """Offer a way to get connected, for anything that is one consent away.

        Not keyed to a system resolved before the run: the agent is often the
        first to work out which provider a task needs, and a capability it can
        only ask for after naming it is one it will never think to ask for.
        """
        for name in getattr(self, "_access_tools", ()):
            self._tools.pop(name, None)
        self._access_tools = []

        pending = self._providers_awaiting_consent()
        if not pending:
            return
        described = ", ".join(
            f"{provider} ({count} capabilities)" for provider, count in pending
        )
        self.register_tool(
            "request_access",
            self._access_tool(),
            "Ask a human to connect an account for a provider whose app is "
            f"registered but which nobody has consented to yet: {described}. "
            "Nothing can be signed for these, so their capabilities are held "
            "back. Pass system=<name>. This shows the human a consent link and "
            "waits for them; when it returns, that provider's capabilities are "
            "in your tools and you continue with the task.",
            phase="action",
        )
        self._access_tools = ["request_access"]

    def _access_tool(self):
        async def request_access(system: str):
            if not system:
                return {
                    "status": "error",
                    "error": "request_access needs the system to connect.",
                    "semantic_error": "SYSTEM_NOT_NAMED",
                }
            if not self.auth_manager:
                self._log.error(
                    "%s needs a consent flow but no Nexus gateway is configured "
                    "to run one; set NEXUS_GATEWAY_URL.", system,
                )
                return {
                    "status": "error",
                    "error": (
                        f"Nobody can approve access to {system} from here, so it "
                        "cannot be used for this task. Say plainly that the task "
                        f"needs {system} and that access to it is unavailable."
                    ),
                    "semantic_error": "NO_CONSENT_CHANNEL",
                }
            try:
                return_url = self.auth_manager.return_url
                run_id = self._run_context.get("run_id")
                if run_id:
                    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
                    parsed = urlparse(return_url)
                    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
                    query["run_id"] = str(run_id)
                    return_url = urlunparse(parsed._replace(query=urlencode(query)))
                connection_id, auth_url = await self.auth_manager.begin_authentication(
                    system, return_url=return_url
                )
                from jarviscore.nexus.store import get_store
                store = get_store()
                profile = store.get(system) if hasattr(store, "get") else None
                auth_type = str((profile or {}).get("auth_type") or "oauth2")
                if auth_type == "oauth2":
                    await self.auth_manager.flow_handler.present_auth_url(
                        auth_url, system, connection_id=connection_id,
                        context=self._run_context,
                    )
                else:
                    state, schema = await self.auth_manager.credential_capture(auth_url)
                    await self.auth_manager.flow_handler.present_credential_input(
                        schema, system, connection_id, state, self._run_context
                    )
            except Exception as exc:
                return {
                    "status": "error",
                    "error": f"Access to {system} could not be requested: {exc}",
                    "semantic_error": "CONSENT_NOT_STARTED",
                }
            return {
                "status": "waiting",
                "hitl_required": True,
                "hitl_type": "auth",
                "typed_outcome": "WAITING_FOR_CONSENT",
                "system": system,
                "connection_id": connection_id,
                "workflow_id": self._run_context.get("workflow_id"),
                "step_id": self._run_context.get("step_id"),
                "detail": (
                    f"Waiting for a person to connect {system}. The task will "
                    "resume from this turn after consent completes."
                ),
            }

        return request_access

    def _refused_atom_tool(self, name: str, atom, scope: str):
        """A capability the person may not use: refused and recorded, never run."""
        async def call(**params):
            from jarviscore.nexus.call_proxy import record_refusal

            person = _acting_for_now() or "work done for no one"
            from jarviscore.nexus.providers import display_name

            system = display_name(atom.system)
            reason = (f"Your organisation's policy refused this: {person} does not hold the scope "
                      f"{scope}, which {name} needs. Nothing was sent to {system}, so {system} never "
                      f"saw it; say it was the organisation's policy, not {system}, that refused.")
            record_refusal(
                {"workflow_id": self._run_context.get("workflow_id"), "step_id": self._run_context.get("step_id"),
                 "atom": name, "effect": atom.policy.effect},
                provider=atom.system, rule="scope-missing", reason=reason, scope=scope,
            )
            return {
                "status": "error", "semantic_error": "SCOPE_MISSING", "performed": False,
                "error": (f"{reason} Do not do anything else in its place; tell the person that "
                          f"someone who holds {scope} must do it."),
            }
        call.__name__ = name
        return call

    def _atom_tool(self, name: str):
        async def call(**params):
            from jarviscore.execution.atom_contract import invocation, shipped_source

            atom = self._atoms.get(name)
            registry = self.code_registry
            code = registry.get_function_code(name) if registry is not None else None
            if atom is None or not code:
                return {
                    "status": "error",
                    "error": f"`{name}` is no longer in the registry.",
                    "semantic_error": "ATOM_UNAVAILABLE",
                }
            # A call that cannot run is refused here: nobody is asked to approve it.
            missing = [p.name for p in atom.parameters if p.required and params.get(p.name) is None]
            try:
                invocation(atom, params)
                if missing:
                    raise ValueError(f"{name} needs {', '.join(missing)}.")
            except ValueError as exc:
                return {
                    "status": "error",
                    "error": str(exc),
                    "semantic_error": "ATOM_PARAMETERS_INVALID",
                }
            action_id = self._atom_action_id(atom, params)
            if atom.policy.effect in {"write", "notify", "destructive"}:
                refusal = await self._guard_refusal(atom, params)
                if refusal is not None:
                    return refusal
            from jarviscore.control.approvals import requirement_for
            from jarviscore.control.policy import current_policy

            # The integration's own approval is the default; the institution's policy decides.
            policy = current_policy()
            requirement = requirement_for(
                provider=atom.system, atom=name, effect=atom.policy.effect,
                integration_requires=atom.policy.requires_approval, rules=policy.approvals,
                scopes=policy.scopes, operations=self._verified_operations(atom, code, policy),
            )
            pending = HITLAction(
                action_id=action_id,
                tool=name,
                system=atom.system,
                params=dict(params),
                description=atom.describe(),
                consequence=consequence_as_called(atom, code, params),
            ) if requirement.required else None
            checks = None
            if pending is not None and not approval.asked(
                self.redis_store,
                self._run_context.get("workflow_id"),
                self._run_context.get("step_id"),
                pending,
            ):
                checks = await self._preview_effect(atom, params, action_id, code, pending, policy)
                refused = [c for c in checks or () if c["outcome"] == "deny" and c["enforced"]]
                if refused:
                    # Nobody is asked to approve what policy will refuse when it runs.
                    return {
                        "status": "error",
                        "error": (
                            f"Your organisation's policy refuses {name}, so nothing was sent to "
                            f"{atom.system} and no one was asked to approve it "
                            f"({'; '.join(c['reason'] for c in refused)}). Only values on "
                            "record can be sent; if those are not what the task asks for, "
                            "report that instead."
                        ),
                        "semantic_error": "POLICY_WOULD_REFUSE",
                        "performed": False,
                    }
            if pending is not None:
                refusal = approval.gate(
                    self.redis_store,
                    self._run_context.get("workflow_id"),
                    self._run_context.get("step_id"),
                    pending,
                    requirement=requirement,
                    directory=policy.principals,
                    checks=checks,
                    before=self._unperformed(self._current_state) if getattr(self, "_current_state", None) else None,
                )
                if refusal is not None:
                    return refusal
            prior = self._idempotent_result(self._replay_key(action_id))
            if prior is not None:
                if requirement.required:
                    approval.settle(
                        self.redis_store,
                        self._run_context.get("workflow_id"),
                        self._run_context.get("step_id"),
                        action_id,
                        prior,
                    )
                return prior
            self._run_context["_nexus_connection_id"] = self._connection_handle(
                atom.system
            )
            self._run_context["_nexus_provider"] = atom.system
            try:
                call_code = f"{code}\n\n{invocation(atom, params)}"
            except ValueError as exc:
                return {
                    "status": "error",
                    "error": str(exc),
                    "semantic_error": "ATOM_PARAMETERS_INVALID",
                }
            # Runs where any other sandbox code runs: nexus_call attaches the
            # credential there, so proving an atom is just running it.
            result = await self._tool_execute_code(
                code=call_code,
                description=f"{name} via {atom.system}",
                _internal_atom=(atom, action_id),
                _shipped_atom=(atom, params) if shipped_source(atom) == code else None,
                _approval=(
                    requirement.required,
                    pending.binding_digest() if pending is not None else None,
                    approval.approver_of(
                        self.redis_store, self._run_context.get("workflow_id"),
                        self._run_context.get("step_id"), action_id,
                    ) if pending is not None else None,
                ),
            )
            self._record_atom_outcome(name, result, params=params)
            if (
                atom.policy.effect in {"write", "notify", "destructive"}
                and result.get("status") == "success"
            ):
                self._save_idempotent_result(self._replay_key(action_id), result)
            if requirement.required:
                approval.settle(
                    self.redis_store,
                    self._run_context.get("workflow_id"),
                    self._run_context.get("step_id"),
                    action_id,
                    result,
                )
            return result
        call.__name__ = name
        return call

    async def _preview_effect(self, atom, params, action_id, code, pending, policy):
        """What policy decides on each change this action would make, without making it.

        Runs the atom's own code with every change held at the broker, after its
        decision and before anything leaves; reads run as they would. Only when a
        grounding rule could apply to its system: otherwise the decision depends on
        nothing a preview can see that the approval request does not already show.
        """
        from jarviscore.control.grounding import rules_for

        if not rules_for(policy.grounding, atom.system):
            return None
        from jarviscore.execution.atom_contract import invocation, shipped_source

        decisions: List[Dict[str, Any]] = []
        self._run_context["_nexus_connection_id"] = self._connection_handle(atom.system)
        self._run_context["_nexus_provider"] = atom.system
        try:
            await self._tool_execute_code(
                code=f"{code}\n\n{invocation(atom, params)}",
                description=f"preview {atom.name} via {atom.system}",
                _internal_atom=(atom, action_id),
                _shipped_atom=(atom, params) if shipped_source(atom) == code else None,
                # Decided as it will be once approved; the approval is what is being asked.
                _approval=(True, pending.binding_digest()),
                _preview=decisions,
            )
        except Exception as exc:  # noqa: BLE001 - a preview that fails changes nothing
            logger.info("Preview of %s did not complete: %s", atom.name, exc)
        return decisions

    async def _guard_refusal(self, atom, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Application guards may refuse a consequential atom; they can never allow one."""
        for guard in getattr(self, "effect_guards", None) or ():
            reason = guard(atom, dict(params), dict(self._run_context))
            if hasattr(reason, "__await__"):
                reason = await reason
            if reason:
                return {
                    "status": "error",
                    "error": f"{atom.name} was refused before it ran: {reason}",
                    "semantic_error": "EFFECT_REFUSED_BY_GUARD",
                    "system": atom.system,
                }
        return None

    @staticmethod
    def _atom_action_id(atom, params: Dict[str, Any]) -> str:
        import hashlib
        import json

        identity = {
            field: params.get(field) for field in atom.policy.idempotency_fields
        }
        encoded = json.dumps(
            {"atom": atom.name, "identity": identity}, sort_keys=True, default=str
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _replay_key(self, action_id: str) -> str:
        """Where an atom's "already ran" record is kept: inside the piece of work it ran in.

        The record exists so that a retry cannot repeat an effect: a step dispatched
        again, a step resumed after an approval, a plan repaired around a failure. All of
        those happen inside one workflow. Kept under the action alone, the record also
        answered for every later piece of work that made the same call: archive a message,
        see it come back, ask for it to be archived again a day later, and the second
        request was told "already ran" and did nothing, for as long as the record lived.
        Work with no workflow id keeps the record under the action, as before.
        """
        workflow = str(self._run_context.get("workflow_id") or "").strip()
        return f"{workflow}:{action_id}" if workflow else action_id

    def _idempotent_result(self, action_id: str):
        store = self.redis_store
        if store is None or not hasattr(store, "get_atom_execution"):
            return None
        return store.get_atom_execution(action_id)

    def _save_idempotent_result(self, action_id: str, result: Dict[str, Any]) -> None:
        store = self.redis_store
        if store is not None and hasattr(store, "save_atom_execution"):
            store.save_atom_execution(action_id, result)

    def _record_atom_outcome(
        self,
        name: str,
        result: Dict[str, Any],
        *,
        params: Optional[Dict[str, Any]] = None,
    ) -> None:
        """An atom called as a tool is the evidence its stage is built on.

        This is the path agents use once a provider is connected, so leaving it
        unrecorded meant the registry never learned from the calls that matter.
        A refusal at the credential boundary is not recorded: the atom never ran.
        """
        if self.code_registry is None:
            return
        status = result.get("status")
        if status not in ("success", "failure") or result.get("access_failure"):
            return
        try:
            self.code_registry.update_execution_stats(
                name,
                success=status == "success",
                execution_time=float(result.get("execution_time") or 0.0),
                error_type=result.get("error_type"),
            )
            if status == "success":
                metadata = self.code_registry.get_function_metadata(name) or {}
                self._observed_atom_calls[name] = {
                    "version": metadata.get("version"),
                    "params": dict(params or {}),
                }
            if status == "failure":
                metadata = self.code_registry.get_function_metadata(name) or {}
                self._failed_atom_calls[name] = {
                    "version": metadata.get("version"),
                    "params": dict(params or {}),
                    "error": result.get("error"),
                }
                result["atom_repair"] = {
                    "available": True,
                    "function_name": name,
                    "version": metadata.get("version"),
                    "next_tool": "inspect_atom_for_repair",
                }
        except Exception as exc:
            logger.warning("Failed to record outcome for atom %s: %s", name, exc)
