# Ctrl+Alt+Build dashboard - API contract (workflow v4)

The dashboard is a small local web app: `ui/server.py` (Python stdlib, binds to 127.0.0.1 only) serves
`ui/static/` and a JSON API. The page polls the GET endpoints every 3 seconds. All data is read from the
job folders (`factory/jobs/<job-id>/`); nothing is estimated or invented. A value the factory does not
have is `null` and the UI shows the word **unavailable**.

Three primary tabs: **Overview**, **Workflow**, **Token Burn**. Configuration lives behind a settings (gear) icon.

Errors: HTTP 4xx/5xx with `{"error": "human readable message"}`. Timestamps are ISO-8601 UTC strings.
Durations are seconds (number) or `null`.

## Read endpoints (GET, no key needed)

### `/api/overview`
```json
{
  "now": "2026-12-12T10:00:00Z",
  "mode": "buildathon",
  "current": "job-002",
  "jobs": [{
    "id": "job-002", "status": "RUNNING", "terminal": false, "active": true,
    "stage": "builder", "stage_label": "Builder",
    "progress": {"done": 2, "total": 5},
    "requirement": "first 200 chars of the requirement",
    "created_at": "...", "updated_at": "...",
    "driver_alive": true,
    "tasks": {"total": 3, "done": 1, "pending": 1, "blocked": 1},
    "qa": {"status": "passed", "round": 2, "limit": 3},
    "verification": {"status": "PENDING"},
    "ship": {"status": "PENDING"},
    "active_agents": [{"agent": "backend-developer", "task": "task-002", "model": "qwen3-coder-next", "started_at": "..."}]
  }]
}
```
`jobs` is newest first. `status` is one of PENDING RUNNING WAITING_FOR_REVIEW CHANGES_REQUIRED BLOCKED PASSED
FAILED COMPLETED REJECTED CANCELLED. `terminal` = COMPLETED/REJECTED/CANCELLED.
`active` = not terminal. `qa.status` is `not_started|waiting_for_review|changes_required|blocked|passed`.
`tasks`: counts of the job's developer tasks (worktrees): done = integrated/removed, pending = active/completed,
blocked = conflict/abandoned.

### `/api/jobs/<id>`
```json
{
  "id": "job-002", "status": "RUNNING", "requirement": "full original requirement text",
  "created_at": "...", "updated_at": "...", "epoch": 0,
  "blocked": {"reason": "...", "at": "..."},
  "next": "plain-English next action",
  "stages": [{
    "id": "planner", "label": "Planner", "status": "PASSED",
    "started_at": "...", "ended_at": "...", "duration_s": 312.0, "note": "...",
    "agents": [{
      "invocation": "inv-001", "agent": "planner", "task": "plan", "status": "completed",
      "model": "qwen3-coder-next", "actual_model": "qwen3-coder-next",
      "started_at": "...", "ended_at": "...", "duration_s": 300.2,
      "summary": "...", "error": null, "attempt": 1, "round": null, "worktree": null,
      "tokens": {"input": 1200, "output": 340, "cached": 0, "total": 1540},
      "transcript": "logs/inv-001-planner.transcript.jsonl"
    }],
    "artifacts": [{"path": "plan.md", "size": 1832, "modified": "..."}],
    "errors": ["inv-004 qa-execution: report rejected: ..."]
  }],
  "qa": {
    "scenarios": 12, "test_cases": 30, "status": "passed", "round": 2, "limit": 3,
    "review_rounds": [{"round": 1, "verdict": "CHANGES_REQUIRED", "report": "qa/review-round-1.md", "at": "..."}]
  },
  "builder": {
    "repos": [{"name": "app", "path": "...", "target_branch": "main", "integration_branch": "job-002-integration"}],
    "worktrees": [{"id": "wt-001", "repo": "app", "branch": "task-001-frontend", "task": "task-001",
                   "agent": "frontend-developer", "status": "integrated", "head": "abc1234",
                   "commits": [{"sha": "abc1234", "subject": "feat: login form"}],
                   "files_changed": 3, "uncommitted": 0, "path": "...", "epoch": 0}],
    "builds": [{"n": 1, "repo": "app", "cmd": "pnpm test", "passed": true, "exit_code": 0, "seconds": 41.2,
                "log": "logs/build-001.log", "head_sha": "..."}],
    "conflicts": [{"branch": "task-002-backend", "repo": "app", "files": ["a.ts"], "resolved": false}]
  },
  "verification": {
    "status": "WAITING_FOR_REVIEW", "build_ok": true,
    "totals": {"total": 30, "passed": 25, "failed": 2, "blocked": 1, "not_executed": 2},
    "rounds": [{"round": 1, "counts": {"PASS": 25, "FAIL": 2, "BLOCKED": 1, "NOT_EXECUTED": 2},
                "execution_report": "verification/test-execution-round-1.md",
                "defects_report": "verification/defects-round-1.md", "verdict": "CHANGES_REQUIRED"}],
    "defects": [{"id": "DEF-2", "severity": "high", "tc": "TC-2", "resolved": false, "round": 1}],
    "retests": [{"round": 2, "report": "verification/retest-round-1.md"}],
    "exceptions": [{"case": "TC-9", "reason": "..."}]
  },
  "ship": {
    "status": "COMPLETED", "at": "...", "package": "ship.md", "error": null,
    "merge_commits": [{"repo": "app", "branch": "main", "commit": "3f9c2ab", "pushed": false, "push_note": "push not requested"}]
  },
  "logs": [{"path": "logs/build-001.log", "size": 900, "modified": "..."}],
  "events": [{"ts": "...", "type": "stage_changed", "summary": "Builder: PENDING -> RUNNING"}]
}
```
`totals` is the latest known status of every approved test case across all rounds. If no QA execution round
exists yet, `verification.totals` is `null`. `events` = the last 60 events, newest last.

### `/api/jobs/<id>/tokens`
Token usage of THIS job only (never combined across jobs).
```json
{
  "job": "job-002", "available": true, "provider": "openai-compatible",
  "totals": {"input": 90000, "output": 12000, "cached": 40000, "total": 102000, "calls": 64, "duration_s": 1710.5},
  "models": [{"model": "qwen3-coder-next", "input": 90000, "output": 12000, "cached": 40000, "total": 102000, "calls": 64}],
  "by_agent": [{"agent": "planner", "input": 1, "output": 1, "cached": 0, "total": 2, "calls": 3, "duration_s": 12.3}],
  "by_stage": [{"stage": "planner", "input": 1, "output": 1, "cached": 0, "total": 2, "calls": 3, "duration_s": 12.3}],
  "by_subagent": [{"subagent": "task-001-frontend", "agent": "frontend-developer", "input": 1, "output": 1, "cached": 0, "total": 2, "calls": 3, "duration_s": 5.0}],
  "invocations": [{"invocation": "inv-001", "agent": "planner", "subagent": "inv-001", "stage": "planner", "task": "plan",
                   "model": "qwen3-coder-next", "input": 10, "output": 5, "cached": 0, "total": 15, "calls": 3,
                   "duration_s": 12.3, "status": "ok", "timestamp": "...", "cost": null}],
  "unreported_calls": 0,
  "cost": {"available": false, "reason": "no reliable price list is configured for this model"}
}
```
A field the provider did not report is `null` (never `0`, never estimated). `available` is false when the job
has no usage records yet. `cost.available` is true only when `cost.total_usd` is a number.

### `/api/jobs/<id>/file?path=<job-relative path>`
`{"path": "plan.md", "size": 1832, "text": "...", "truncated": false}`. Text files inside the job folder only
(not `state.json`/`events.jsonl`), max 200 KB. Secrets are masked by the server.

### `/api/settings`
```json
{
  "runtime_mode": "buildathon", "forbidden_models": ["claude", "opus"],
  "profile": "openai-compatible",
  "endpoint": {"base_url": "https://host/v1", "key_present": true, "default_model": "qwen3-coder-next",
               "floor_configured": false},
  "agents": [{"agent": "planner", "model": "qwen3-coder-next", "source": "default"}],
  "limits": {"qa_review_rounds": 3, "verification_rounds": 3, "max_agent_attempts": 3},
  "pricing": {"available": false}
}
```
Never contains a key or token. `source` is `default` or `override`.

### `/api/runs/clear-preview`
`{"count": 4, "jobs": [{"id": "job-001", "status": "COMPLETED", "files": 40, "bytes": 123456}], "excluded_active": ["job-005"], "blockers": []}`

### `/api/jobs/<id>/delete-preview`
```json
{"job_id": "job-001", "status": "COMPLETED", "deletable": true, "blockers": [],
 "artifacts": [{"path": "plan.md", "size": 1832}], "logs": [{"path": "logs/usage.jsonl", "size": 5000}],
 "total_files": 40, "total_bytes": 123456, "worktrees": [{"path": "...", "action": "will be removed"}]}
```
`deletable` is false (with `blockers`) for an active job or a job whose worktrees hold uncommitted work.

## Write endpoints (POST, JSON body)

Every POST needs the header **`X-Action-Key: <key>`**. The key is printed in the terminal where the dashboard
was started and is never served to the page. The UI asks for it once (a small modal), keeps it in
`sessionStorage` and sends it with every POST. A 403 means "missing or wrong key": clear it and ask again.

| Endpoint | Body | Result |
|---|---|---|
| `/api/runs/start` | `{"requirement": "...", "repos": [{"name": "app", "path": "C:/x/app"}], "build_cmds": {"app": "pnpm test"}}` | `{"job_id": "job-003"}` - starts the headless driver |
| `/api/jobs/<id>/resume` | `{}` | `{"ok": true}` - starts the driver for an unfinished job (repos/build commands are remembered from the start) |
| `/api/jobs/<id>/cancel` | `{"reason": "..."}` | `{"ok": true}` - marks CANCELLED and stops the driver process |
| `/api/jobs/<id>/delete` | `{"confirm": "job-001"}` | `{"ok": true, "deleted_files": 40}` - only a finished job; `confirm` must equal the job id |
| `/api/runs/clear` | `{"confirm": "CLEAR 4"}` | `{"ok": true, "deleted": ["job-001", ...]}` - `confirm` must equal `CLEAR <count from clear-preview>` |
| `/api/settings/model` | `{"agent": "planner", "model": "name"\|null}` | `{"ok": true}` - override one agent's model (null removes the override). Applies to new agent runs only |

## UI requirements (summary)
- Header: product name, a run selector, a "Start new run" button, the settings gear. Tabs: Overview | Workflow | Token Burn.
- Overview: current job card (status, progress bar of N/5 stages, current stage, active agents, tasks done/pending/blocked,
  QA review status, verification status, ship status), and a Recent runs table with the row actions
  View / Resume / Cancel / Delete and a "Clear past runs" button. Actions are only enabled when they apply.
- Workflow: the five stages in order Planner -> QA Analysis -> Builder -> Verification -> Ship, each expandable:
  agents (status, model, start, end, duration), artifacts (click opens the file text), logs, errors. QA Analysis also shows
  QA Analyser/QA Reviewer, scenario and test-case counts, review rounds, coverage status. Builder shows developers, tasks,
  repository, worktree, branch, commit, status. Verification shows build, total/passed/failed/blocked/not executed,
  defects, retest rounds. Ship has no agent and no buttons: it shows the merge commits per repository, whether each was pushed,
  and the ship report. There is no approval step; Ship runs by itself once Verification has passed.
- Token Burn: for the selected run only: input, output, cached, total, provider, actual model, per agent / subagent /
  stage tables, invocation count, duration, cost (or "unavailable"), and a simple bar chart per agent. Unreported = "unavailable".
- Settings drawer: runtime mode (read-only), endpoint (base URL, key present yes/no), per-agent model with override
  edit, limits. No secret is ever shown.
- Destructive actions (delete, clear, cancel) use a confirmation dialog that shows what will happen.
