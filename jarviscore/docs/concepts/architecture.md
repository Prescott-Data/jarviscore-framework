---
icon: material/hexagon-multiple
title: JarvisCore Multi-Agent Framework Architecture
description: Understand JarvisCore's AutoAgent and CustomAgent profiles, peer-to-peer Mesh, durable workflow state, memory, credentials, and execution model.
---

# Architecture Overview

JarvisCore is a Python framework for building autonomous, multi-agent systems. It provides a structured execution model, a composable infrastructure layer, and a peer-to-peer communication mesh that allows multiple agents to collaborate without centralised coordination.

This page establishes the mental model you need before working with any other part of the framework. Read it once carefully. Every other concept, guide, and reference document in this documentation site assumes familiarity with the terms defined here.

```mermaid
flowchart TB
    App["Your Python application"]

    subgraph Profiles["Agent profiles"]
        Auto["AutoAgent<br/>Kernel OODA harness"]
        Custom["CustomAgent<br/>Application-owned handlers"]
    end

    subgraph Runtime["JarvisCore runtime"]
        Mesh["Mesh lifecycle and identity"]
        Workflow["Workflow DAG and durable goals"]
        Peer["PeerClient and mailbox"]
        Registry["Typed atom registry and sandbox"]
    end

    subgraph State["State and trust boundaries"]
        Redis["Redis<br/>claims, attempts, obligations"]
        Blob["Blob storage<br/>artifacts and scratchpads"]
        Athena["Athena<br/>semantic memory"]
        Nexus["Nexus<br/>credential resolution"]
    end

    Providers["External providers"]

    App --> Auto
    App --> Custom
    Auto --> Mesh
    Custom --> Mesh
    Mesh --> Workflow
    Mesh --> Peer
    Auto --> Registry
    Workflow --> Redis
    Peer --> Redis
    Registry --> Blob
    Auto --> Athena
    Registry --> Nexus
    Nexus --> Providers
```

---

## The Two Agent Profiles

JarvisCore provides two distinct agent profiles. Choosing the right one is the first architectural decision you make.

### AutoAgent

`AutoAgent` is a fully autonomous reasoning agent. It receives a task description in natural language and completes it without further instruction. Internally it runs an OODA loop (Observe, Orient, Decide, Act) powered by a `Kernel` that decides which tools to call, in what order, and when the task is complete.

Use `AutoAgent` when:

- The task requires adaptive reasoning or multi-step planning.
- The steps needed to complete the task are not known in advance.
- You want the agent to handle retries, tool failures, and replanning automatically.

### CustomAgent

`CustomAgent` is a structured execution agent. You implement
`on_peer_request()` for message-driven work and/or `execute_task()` for workflow
steps, giving you complete control over execution. The framework provides the
infrastructure (memory, peer communication, tool access) but does not impose a
reasoning loop.

Use `CustomAgent` when:

- The execution logic is deterministic and known in advance.
- You are implementing a specialised worker (data transformer, notifier, gateway).
- You are wrapping an existing service inside the agent mesh.

---

## The Kernel

The `Kernel` is the reasoning engine inside every `AutoAgent`. It is not instantiated directly; `AutoAgent.setup()` creates and manages it.

On each OODA loop turn the Kernel:

1. Reads the current context bundle from `UnifiedMemory`.
2. Selects the next action by calling the LLM with the full context.
3. Executes the chosen tool or sub-agent call.
4. Writes the result back to memory.
5. Evaluates whether the task is complete or whether it should continue.

The Kernel has a configurable turn limit (`KERNEL_MAX_TURNS`, default `30`). If the limit is reached before the task is complete, the Kernel returns a partial result with an explanation.

---

## The Mesh

The `Mesh` is the top-level runtime object that hosts one or more agents and connects them to shared infrastructure. You create one `Mesh`, add agents to it, and call `start()`.

```python title="Minimal mesh startup"
from jarviscore import Mesh

async def main():
    mesh = Mesh()
    mesh.add(MyResearcher)
    mesh.add(MyAnalyst)
    await mesh.start()
```

`Mesh.start()` performs the following sequence in order:

1. Reads settings and detects Redis, blob storage, Nexus, and Athena.
2. Injects stores, local mailboxes, and HITL queues into agents registered by
   `mesh.add()`.
3. Calls each agent's `setup()` method.
4. Starts SWIM/ZMQ when the P2P transport is enabled and available.
5. Injects `PeerClient` instances for local or network peer communication.
6. Initialises authentication, the workflow engine, and Redis-backed workers.
7. Starts optional metrics and marks the Mesh ready.

```mermaid
sequenceDiagram
    autonumber
    participant App as Application
    participant Mesh
    participant Infra as Infrastructure
    participant Agent
    participant Workers as Runtime workers

    App->>Mesh: add(AgentClass)
    Mesh->>Agent: construct and validate identity
    App->>Mesh: start()
    Mesh->>Infra: detect Redis, blob, Nexus, Athena
    Mesh->>Agent: inject stores, mailbox, HITL
    Mesh->>Agent: setup()
    Mesh->>Infra: start optional SWIM/ZMQ
    Mesh->>Agent: inject PeerClient and auth manager
    Mesh->>Workers: start workflow engine and Redis workers
    Mesh-->>App: ready
```

Every piece of infrastructure is opt-in. If none of the infrastructure environment variables are set, the Mesh runs in pure in-process mode using only in-memory state.

### Decentralised goal execution

With Redis enabled, `Mesh.execute_goal()` registers the exact source goal and
public context before any planning begins. Any planning-capable node may acquire
a short lease, compile a complete capability-addressed DAG, and publish it
atomically. The lease grants permission to compile that revision only: it does
not assign agents or retain authority after publication.

Each peer independently scans the shared DAG and atomically claims ready work
matching its capabilities. Claims have renewable leases and fenced completion
tokens, so an expired executor cannot overwrite a newer attempt. Dependency
outputs, failures, waiting states, resumptions and append-only graph amendments
remain in the shared ledger. Steps request capabilities, never named agent
instances.

```mermaid
flowchart LR
    Goal["Immutable source goal"] --> Lease["Temporary planning lease"]
    Lease --> Plan["Validated capability DAG"]
    Plan --> Publish["Atomic Redis publication"]
    Publish --> ScanA["Peer A scans ready work"]
    Publish --> ScanB["Peer B scans ready work"]
    ScanA --> Claim{"Atomic claim"}
    ScanB --> Claim
    Claim --> Attempt["Leased immutable attempt"]
    Attempt --> Evidence["Output and interpretation"]
    Evidence --> Projection["Current obligation projection"]
    Projection -->|Satisfied| Response["Current-revision response"]
    Projection -->|Actionable gap| Revise["Append selective revision"]
    Revise --> Publish
```

The distributed runtime therefore has two distinct planes:

| Plane | Responsibility |
|---|---|
| SWIM/ZMQ | Peer membership, capability announcements and direct messages |
| Redis | Immutable source goals, versioned DAGs, claims, outputs, mailboxes and audit events |

Neither plane is a master agent. A node may submit a goal without planning or
executing it, and a planning node relinquishes authority after atomic publication.

### One durable execution model

Distributed execution is carried by a canonical `WorkflowEnvelope`: source goal,
neutral source context, obligations, DAG steps, revision and `ExecutionBudget`.
Caller context cannot supply provider authority; each peer reconstructs systems
and effects from its own capability contract.

Step attempts are immutable execution history. Redis also maintains one current
projection for each source obligation: pending, unresolved or satisfied, with the
step IDs that currently supply its evidence and the step IDs they superseded. A
new revision appends steps only for unresolved obligation IDs. It does not ask a
planner to reproduce the full DAG, and it does not reset satisfied obligations
that the delta does not cover.

This produces three independent terminal facts: current-revision execution
status, source-obligation status and current final-response status. A failed
response cannot erase successful provider work, and a completed attempt cannot
by itself hide an unresolved domain requirement.

When an agent needs specialist help it creates a scoped `CapabilityMandate`.
`PeerClient.request_capability()` owns discovery, lineage-cycle prevention,
durable publication, claiming, lease renewal, fencing, timeout, cancellation and
direct-P2P fallback. The LLM-facing tool only states the capability and question.
Incoming peer mandates run through one bounded Kernel OODA execution rather than
starting another unrestricted planner.

After each goal step, the existing evaluator also returns an agent-owned goal
decision: `continue`, `complete` or `replan`. This lets evidence invalidate
obsolete conditional work without provider-specific rules. Final-response peers
receive one `WorkflowEvidence` snapshot containing every artifact, semantic
interpretation, step state and current obligation projection, not only direct
dependency outputs. The selected user response always comes from the current
revision; earlier responses remain audit history.

Before a provider mutation, the agent performs a focused effect-intent review
against the source objective, source context and evidence gathered in its OODA
loop. The review may allow the effect, redirect the agent to missing evidence,
or return `already_satisfied` with evidence that the requested real-world
outcome already exists. The latter completes as a successful no-op instead of
repeating the mutation. Invalid reviews fail closed. This protects conditional
effects without encoding provider sequences or domain decisions in atoms.
The review judges preconditions only: a call missing required arguments is
refused before review, permission to act is left to policy and approval, and
the same call redirected twice is stopped (`EFFECT_INTENT_UNRESOLVED`) so the
agent reports the missing evidence instead of asking again.

The workflow budget caps the existing Kernel lease and goal loop. Every LLM call
made during planning, evaluation, dependency review, effect review, direct step
execution or peer fulfillment reserves capacity from one Redis-backed workflow
account before dispatch and settles provider-reported tokens and cost afterward.
Parallel peers therefore share one balance rather than receiving independent
copies of the token allowance. Wall-clock time, steps, replans, peer depth and
peer wait time also derive from the same durable envelope.

Provider atoms remain typed API primitives. Provider-native reads preserve the
identity and state needed for agent judgment, such as Calendar attendees and
organizers, HubSpot object associations, and Google Workspace export content.
They do not decide whether records are duplicates or which business action to
take.

When a registered atom fails, the registry records the execution failure and
demotes its stage. Coder may open repair only from that observed failure, inspect
the exact source/version, and submit corrected source under the same atom name.
The replacement must pass the atom contract and execute successfully against the
original invocation before registration. Registration writes immutable version
`v+1`, retains the prior source, records `repair_of_version`, and promotes the
new current version from its execution evidence. Authentication, invalid task
input, permissions, rate limits and truthful provider refusals are not by
themselves evidence that atom source should be rewritten.

A read atom that ran but cannot do what the task needs can be extended once Coder
states the gap: the extension keeps the policy and every existing parameter and
is proven against the observed call. An operation no atom covers becomes a new
read atom, proven by one stated call. Generated code cannot call a provider that
has registered atoms except as the atom being proven, and it runs under OS
confinement (see [Production: Sandbox Execution](../guides/production.md#sandbox-execution)).

HITL is admissible only for account authorization, explicit approval of a
consequential action, or data proven both human-exclusive and unreachable after
autonomous paths are exhausted. Low confidence, token pressure and routine
execution failure replan or terminate honestly; they never become human work.

---

## The OODA Loop

The Observe-Orient-Decide-Act loop is the execution model for `AutoAgent`. Understanding it makes the framework's behaviour predictable.

```mermaid
flowchart LR
    Observe["Observe<br/>rehydrate context"] --> Orient["Orient<br/>frame task and evidence"]
    Orient --> Decide["Decide<br/>tool, peer, HITL, or complete"]
    Decide --> Act["Act<br/>execute and record outcome"]
    Act --> Done{"Complete or bounded?"}
    Done -->|Continue| Observe
    Done -->|Complete| Result["Structured result"]
    Done -->|Budget or fatal failure| Partial["Honest partial or failure"]
```

| Phase | What happens |
|---|---|
| Observe | The Kernel recalls what earlier sessions recorded about the task (`UnifiedMemory.recall()`). Each turn the agent sees the mission and everything it has done in the step (while the model's context holds it), with its working notes and the receipts of calls that have left view; a continued step restores these from its checkpoint. |
| Orient | The Kernel formats all context into a system prompt and calls the LLM to produce a next-action decision. |
| Decide | The LLM response is parsed into a structured action: a tool call, a sub-agent invocation, a HITL escalation, or a completion signal. |
| Act | The framework executes the chosen action and writes the outcome back to memory via `UnifiedMemory.log_turn()`. |

The loop continues until the Kernel receives a completion signal, hits the turn limit, or encounters a fatal error.

Each Decide is one action. Where every configured provider supports function calling (Azure OpenAI, Claude, Gemini, Vertex AI, vLLM), the tools are offered natively, the model must call one per turn, and `done` carries the answer and its data. A chain that includes a provider without native tool calls, such as promotional access, uses the equivalent text protocol (`TOOL`/`PARAMS`, `DONE`/`RESULT`).

---

## Infrastructure Layers

JarvisCore's infrastructure is composed of independent, opt-in layers. Each layer activates only when the corresponding environment variables are present.

| Layer | What it provides | Activates when |
|---|---|---|
| Redis | Distributed workflow state, durable mailboxes, episodic ledger | `REDIS_URL` is set |
| Blob Storage | Large output persistence (reports, datasets, generated files) | Always (defaults to local filesystem) |
| Athena MemOS | Cross-session semantic memory (STM, MTM, LTM graph) | `ATHENA_URL` is set |
| Nexus Gateway | OAuth and API-key credential management for third-party services | `NEXUS_GATEWAY_URL` is set |
| P2P / SWIM Mesh | Multi-node agent discovery and message routing | `p2p` extra installed and `P2P_ENABLED=true` (default) |

None of these layers are required for a single-node, single-session workflow. You add them as your operational requirements grow.

---

## Agent Personas

Every agent in JarvisCore has an identity that shapes how it reasons and what it is authorised to do. Identity is defined by two complementary mechanisms.

**Class-level attributes** define the agent's static identity: its role,
capabilities, optional description, and system prompt. These are set on the
class body and are available before the agent runs.

**Agent profiles** (YAML files) inject structured role intelligence into the system prompt at runtime. A profile adds expertise areas, standing operating procedures, artifact ownership, and escalation rules. Profiles are loaded from the directory pointed to by `JARVISCORE_PROFILES_DIR`.

The combination of class-level identity and a loaded profile gives each agent a complete, grounded understanding of its role without requiring the developer to embed long prose in the system prompt.

---

## Sub-agents

Sub-agents are specialised capability modules that the Kernel can call as tools. They are not standalone agents and do not run their own event loops. The Kernel treats them identically to any other tool call.

The built-in sub-agents are:

| Sub-agent | Purpose |
|---|---|
| `CoderSubAgent` | Write, review, and execute code |
| `ResearcherSubAgent` | Search the internet and synthesise findings |
| `CommunicatorSubAgent` | Format and deliver messages and files |
| `BrowserSubAgent` | Navigate web pages and interact with browser UIs |

You can implement custom sub-agents by subclassing `BaseSubAgent`. Custom sub-agents are registered with the Kernel via the `tools` list on the agent class.

---

## What to Read Next

If you are new to JarvisCore, follow this reading order:

1. [Agents](./agents.md): what an agent is, its identity, lifecycle, and the two execution models.
2. [Model Routing](./model-routing.md): understand how LLM calls are routed to the right model tier.
3. [Memory](./memory.md): understand how agents persist and retrieve context.
4. [Agent Personas](./agent-personas.md): understand how profiles shape agent behaviour.
5. [P2P Communication](./p2p.md): understand how agents communicate across a mesh.
6. Then proceed to the [Getting Started guide](../getting-started.md) to write your first agent.
