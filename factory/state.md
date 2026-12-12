# Ctrl+Alt+Build state model

**Single writer:** only the Orchestrator changes central state, configuration and the knowledge base,
and only through `factory/tools/factoryctl.py`. The dashboard and the agents only read it (the guard
hook blocks subagent writes and hand edits; the dashboard writes requests to its own inbox).

## Where state lives

```text
factory/config/
  models.json            agent -> model assignment (+ catalog, factory defaults)        [orchestrator]
  pricing.json           USD / 1M tokens per model, used only for cost estimates         [orchestrator]
  factory.json           retry_limit, repositories (frontend/backend locations),
                         lessons_per_invocation, check timeout                           [orchestrator]
workspace/control/
  inbox/req-*.json       requests from the dashboard (approvals, next story, model, kb)   [dashboard]
  processed/req-*.json   requests after the Orchestrator applied/rejected them           [orchestrator]
  config-events.jsonl    history of model-configuration changes                         [orchestrator]
workspace/knowledge/     the learning knowledge base (see learning.md)                   [orchestrator]
  lessons.json · history.jsonl · versions/vNNNN.json
workspace/runs/<run-id>/                    one folder per run - never overwritten
  state.json             current run state                                              [orchestrator]
  events.jsonl           append-only event log (live feed + audit trail)                [orchestrator]
  usage.jsonl            one record per model call, from real usage metadata            [orchestrator]
  config.snapshot.json   models.json as it was when the run started                     [orchestrator]
  requirements/ discovery/ brd/ stories/ designs/ qa/ implementation/ reviews/
  pull-requests/ reports/ learning/                       agent deliverables (each agent writes only its own)
                         per story: implementation/<story>/, qa/execution/<story>/; learning/round-<n>/
  application/frontend/  application/backend/   the two application git repositories (unless configured elsewhere)
  worktrees/<repo>/<branch>/                    native git worktrees, one per feature/fix branch
workspace/archive/       runs moved off the dashboard (kept; their ids may be reused)
```

## Integrity

Each event carries `state_sha256`, the hash of `state.json` right after that write. Before any write,
factoryctl recomputes the hash; if it differs, `state.json` was edited outside factoryctl and every
write is refused until `factoryctl verify` is run and a human authorises `verify --rebaseline --reason`.
Writes take a per-run lock (`.factory.lock`); the knowledge base has its own lock.

## `state.json` (schema 3 / workflow v3)

| Key | Meaning |
|---|---|
| `workflow_version`, `schema` | 3 for new runs; v1 and v2 runs are read-only |
| `run_id`, `project`, `problem_statement`, `created_at`, `updated_at` | identity; `project` scopes project-specific lessons |
| `status` | `in_progress`, `waiting_for_human`, `failed`, `complete` |
| `current_phase` | `P1`...`P7` (P8 learning is outside the main flow) |
| `waiting` | `{kind: approval/escalation/clarification/blocker/next_story, gate, reason, since}` or null; `next_story` = waiting for the human's "work on next story" |
| `settings.retry_limit` | failures allowed per review loop before escalation |
| `design_version` | current UI/UX design version N (`designs/vN/`) |
| `stories.<id>` | backlog record synced from `stories/stories.json`: `title`, `priority`, `depends_on`, `status` (pending / in_progress / delivered / rejected), `cycle`, `started_at`, `delivered_at`, `qa` (its final QA record), `history[]` (one entry per closed cycle: outcome, decision source + quote/request, snapshot of stages 7-18, PR ids, QA summary) |
| `story_order`, `current_story` | backlog order; the story whose cycle is in progress (null between stories) |
| `stages.<id>` | `{status, started_at, ended_at, note}` for the 19 stages in workflow.md; stages 7-18 show the current (or last) story's cycle |
| `invocations[]` | one per agent call: `id`, `agent`, `stages`, `task`, `attempt`, `loop`, `worktree`, `repo`, `story`, `inputs`, `outputs`, `provider`, `model_requested`, `model_source`, `model_actual`, `status`, `started_at`, `ended_at`, `claude_agent_id`, `reported`, `usage`, `lessons` (lesson ids it received), `summary`, `error`, `description` |
| `loops.<id>` | `design`, `impl:<repo>:<branch>`, `pr:<id>`, `integration:<story>`, `qa-final:<story>`: reviewer, author, limit, allowance, fails, status, `story`, `attempts[]` |
| `approvals` | `design` (per design version), `final_qa` (`story`, `tested_commits` per repo), `story_delivery` (`story`, artifacts; `history` of every story's decision), `escalation:<loop>`; human gates keep a `history` with source and quote / request id |
| `feedback[]` | routed clarification / QA-gap items |
| `git.repos.<frontend|backend>` | `path`, `main_branch`, `target` (new/existing), `remote`, `pr_mode` (github/local), `blocker` |
| `git.worktrees[]` | `repo`, `branch`, `path`, `agent`, `story`, `stories`, `tasks`, `files`, `base_sha`, `head`, `commits`, `changed_files`, `status` (active/removed/abandoned) |
| `git.pull_requests[]` | `id`, `kind`, `repo`, `branch`, `base`, `author`, `story`, `stories`, `tasks`, `status`, `head_sha`, `checks[]`, `reviews[]` (rubric scores), `merged_sha` |
| `git.integration[]` | `n`, `story`, `main_shas` (per repo), `checks[]` (with repo), `passed` |
| `qa` | latest final-QA ingest: `story`, verdict, `tested_commits`, summary, coverage, history (all stories) |
| `knowledge` | `lessons_used[]` (invocation -> lesson ids), `ingested` (result of kb-ingest) |
| `usage_totals` | run token totals and cost (null cost when any call is unpriced) |

Agent status is derived from `invocations` (latest invocation per agent), so it cannot drift.

## Events (`events.jsonl`)

`{seq, ts, type, run, actor: "orchestrator", summary, data, state_sha256}`. Types: `run_created`,
`stage_changed`, `story_started`, `agent_started`, `agent_finished`, `review_recorded`, `loop_escalated`,
`feedback_routed`, `feedback_resolved`, `gate_requested`, `gate_decided`, `waiting_for_human`,
`resumed`, `worktree_created`, `worktree_plan_applied`, `worktree_removed`, `pr_opened`, `check_ran`,
`pr_reviewed`, `pr_merged`, `integration_ran`, `qa_ingested`, `usage_collected`,
`model_config_changed`, `knowledge_ingested`, `run_failed`, `run_completed`, `integrity_rebaselined`.

## Token usage (`usage.jsonl`)

One record per model call, built by `factoryctl usage-collect` from the Claude Code subagent
transcript of each invocation (matched by the Agent `description` `"<run-id> <inv-id> <agent>"` or
the recorded agent id), de-duplicated by API message id: `run, invocation, agent, stages, attempt,
call, provider, model, model_requested, input_tokens, cache_creation_input_tokens,
cache_write_5m_tokens, cache_write_1h_tokens, cache_read_input_tokens, output_tokens,
thinking_tokens, total_tokens, speed, service_tier, response_ms, cost_usd, ts, message_id, request_id`.
Values come from the provider's `usage` object - never estimated. `cost_usd` is null when the model or
speed has no configured price. The transcript format is internal to Claude Code; if it changes, usage
shows as unavailable rather than wrong. Run numbering continues from the active runs, so archiving
every run resets it to 001; a reused id is safe because a transcript is only attributed to an
invocation if it started after that invocation did.

## Dashboard requests (`workspace/control/inbox/req-*.json`)

```json
{"id": "req-20261212T101500-ab12", "created_at": "...", "source": "dashboard",
 "type": "approval | story_next | model_assign | model_default | model_clear | model_reset | kb_approve | kb_deactivate | kb_reactivate | kb_delete | kb_clear",
 "run": "factory-run-001", "gate": "story_delivery", "decision": "approve|reject|changes",
 "story": "ECOM-US-001", "comment": "...", "agent": "qa", "provider": "claude-code", "model": "sonnet",
 "lesson": "LSN-0004", "confirm": "CLEAR KNOWLEDGE BASE"}
```

The dashboard validates and writes the request; the Orchestrator applies it (`factoryctl sync` for
model and knowledge requests, `story-start --request` for "work on next story", `gate-decide --request`
for approvals) or rejects it, which moves it to
`processed/` with the outcome.
