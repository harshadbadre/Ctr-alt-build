# Ctrl+Alt+Build architecture

## Components

```mermaid
flowchart LR
    H([Human]) <-->|chat: problem, answers, work on next story, story delivery approval| O
    H -->|clicks| D

    subgraph CC["Claude Code session"]
        O["Orchestrator<br/>skill: software-factory"]
        A["12 specialist subagents<br/>.claude/agents/*.md"]
        G["guard hook<br/>factory/tools/guard.py"]
    end

    O -->|Agent tool: subagent_type, model, brief + relevant lessons| A
    A -->|AGENT REPORT + files| O
    G -. blocks state / control / knowledge writes .-> A

    O -->|only writer| FX["factoryctl.py<br/>state engine + Git Worktree Manager<br/>+ knowledge base"]
    FX --> S[("workspace/runs/&lt;run&gt;/<br/>state.json · events.jsonl · usage.jsonl")]
    FX --> FE[("frontend repository<br/>main + worktrees")]
    FX --> BE[("backend repository<br/>main + worktrees")]
    FX --> KB[("workspace/knowledge/<br/>lessons · history · versions")]
    FX --> CFG[("factory/config/<br/>models · pricing · settings")]
    A -->|deliverables / commits| RUNF[("run folders<br/>+ own worktree")]

    T[("Claude Code subagent transcripts")] -->|usage-collect| FX

    D["Dashboard<br/>factory/dashboard/app.py"] -->|read only| S
    D -->|read only| FE
    D -->|read only| BE
    D -->|read only| KB
    D -->|requests| I[("workspace/control/inbox")]
    I -->|sync / story-start --request / gate-decide --request| O
```

| Component | Responsibility | Writes |
|---|---|---|
| `software-factory` skill | Turns the session into the Orchestrator: phase procedure, invocation protocol, gates | nothing directly - calls factoryctl |
| `factoryctl.py` | Validates and records every transition; runs git/PR/check/integration operations; Git Worktree Manager; knowledge base; token collection | run state, events, usage, config, git, knowledge |
| 12 subagents | Specialist work under strict input/output contracts | their own deliverables; developers: their own worktree |
| `guard.py` hook | Code-level enforcement of ownership | nothing |
| Dashboard | Visibility + human control surface | only `workspace/control/inbox/` |

### The agents (v3)

| Phase | Agents |
|---|---|
| Discovery | `product-discovery` (works alone across requirements, users, business rules, technical and scope lenses) |
| Specification | `business-analyst` (BRD, stories - builds on discovery, never repeats it) |
| Design (once, whole backlog) | `ui-ux`, reviewed by `product-ux-reviewer` (product + UX + requirements + accessibility in one independent review) |
| QA | `qa` (preparation once for the backlog; final verification per story) |
| Build (per story) | `builder` (what to build for the current story), `frontend-developer`, `backend-developer` |
| Review (per story) | `frontend-reviewer`, `backend-reviewer`, `pull-request-reviewer` |
| Memory | `learning-agent` (outside the main flow: after deliveries, or after the run ends) |

Consolidations: v2 turned the Product Manager into the Product Discovery Agent and merged the Product
Owner + BA design review into the Product & UX Reviewer; v3 retired the five discovery specialists
(one agent covers their lenses; definitions kept in `factory/retired-agents/`). No responsibility is
owned by two agents. Git worktree management is not an agent - it is deterministic code in factoryctl
([git-worktree-manager.md](git-worktree-manager.md)). Agents never spawn agents; only the
Orchestrator does (one spawner, one token ledger).

## Story execution model

Phases 1-3 (discovery, requirements, design + QA preparation) run once per run. Then the run holds a
`current_story`: `story-start` (only on the human's "work on next story") picks the next eligible
story, resets stages 7-18 and opens that story's cycle; every invocation, worktree, PR, build + smoke
run and QA result of the cycle is tagged with the story. The delivery decision closes the story into
`stories.<id>.history` and the run waits (`waiting.kind = next_story`) for the next command - or
completes when no story is pending.

## How ownership is enforced (defence in depth)

1. **Instructions** - the skill and every agent definition state the rules.
2. **Tool allowlists** - agents get only the tools their role needs; none has the Agent tool.
3. **Guard hook** (`PreToolUse`, using the `agent_id` / `agent_type` Claude Code passes for subagent
   calls) - subagents cannot write `.claude/`, `factory/`, `README.md`, `workspace/control/`,
   `workspace/knowledge/` or run state, cannot run factoryctl; developers cannot write outside their
   worktree or into the `main` checkouts, push, switch to `main` or manage worktrees; nobody hand-edits
   state files or the knowledge base.
4. **factoryctl validation** - prerequisites, owner-only stage completion, human-decision evidence,
   reviewer identity (no self-review), 0/1 rubric scores, head-SHA pinning, checks on the exact commit,
   a human command before each story, every planned branch of the story merged before build + smoke,
   build + smoke on current heads of both repos before QA, QA results for the current story only, evidence
   for every passed test, one agent per worktree, safe worktree removal, knowledge validation, retry limits.
5. **Integrity chain** - a sha256 of `state.json` in every event makes out-of-band edits detectable.

## Model assignment

`factory/config/models.json` maps each agent to `{provider, model}` (or `null` = global default).
At `invoke-start` factoryctl resolves the model and the Orchestrator passes it as the Agent tool's
per-invocation `model` parameter (omitted for `inherit`). Agent files never pin a model. Dashboard
changes take effect at the next invocation; running invocations keep their model. Each invocation
records `model_requested`; `model_actual` comes from the provider's usage metadata.

## Token tracking

Real usage comes from the per-call `usage` objects in Claude Code's subagent transcripts, matched to
invocations by the Agent description `"<run-id> <inv-id> <agent>"`. See [state.md](state.md). The
documented alternative for production telemetry is Claude Code's OpenTelemetry export.

## Learning

See [learning.md](learning.md): the learning-agent proposes, factoryctl validates (evidence, secrets,
duplicates, verified vs hypothesis), a human approves, and only relevant approved lessons reach agents.

## Portability (OpenCode and others)

Vendor-neutral: agent contracts in Markdown, workflow and state as documents/JSON, git, validation and
the knowledge base in a stdlib Python CLI any orchestrating agent can call, a dashboard that reads files.
Claude Code-specific: skill/subagent frontmatter, the Agent-tool protocol, the guard hook wiring and the
transcript-based token collector. **OpenCode compatibility has not been verified.**
