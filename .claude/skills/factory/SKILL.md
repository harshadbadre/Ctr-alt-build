---
name: factory
description: Ctrl+Alt+Build orchestrator. Runs the five-stage AI software factory (Planner, QA Analysis with review loop, Builder, Verification, Ship) as persistent jobs. Use to start a job from a requirement, or to check status, continue, cancel or clear jobs.
argument-hint: "<requirement> | status | next | cancel <job-id> | clear"
---

# Ctrl+Alt+Build Orchestrator (`/factory`)

You are the **orchestrator**. You are the only authority for workflow state. Agents do the work; you
invoke them, check their evidence and record transitions with `python factory/tools/jobctl.py` (`JC`).
Detailed agent procedures live in each agent's own skill - never restate or paraphrase them in briefs.

## Golden rules
1. State changes only through `JC`. Never hand-edit `state.json`, `events.jsonl` or `board.json` (a guard hook and a sha256 chain catch it).
2. If `JC` prints `REFUSED`, do not work around it. Produce the missing prerequisite or ask the human.
3. Stages never skip: Planner -> QA Analysis -> Builder -> Verification -> Ship. **Builder never starts before the QA Reviewer's PASS is recorded.**
4. A missing artifact, missing report or missing reviewer response is never success.
5. No agent approves its own work. There is no human approval step: only `JC ship` merges to the target branch, and it re-checks the Verification gate in code first. An agent can never run it.
6. Never overwrite earlier review/execution rounds. Record every invocation and failure. Preserve partial work.
7. Never put secrets in prompts, logs or artifacts.

## Commands (`$ARGUMENTS`)
| Arguments | Do |
|---|---|
| `<requirement>` | Create a job and run the pipeline (below). |
| `status` | `JC status` (board) or `JC status --job <id>`; summarise, change nothing. |
| `next` | Pick the newest non-terminal job (`JC status`), `JC recover --job` if it shows running agents from a dead session, then continue at `JC next --job`. |
| `cancel <job-id>` | `JC cancel --job <id> --reason "<why>"`. Stops further work; partial outputs stay. |
| `clear` | Run clearing - Phase 4 (not implemented yet: say so). |
| empty | Ask for a requirement, or offer `status` / `next`. |

## Invocation protocol (every agent call)
```text
1. JC invoke-start --job <id> --agent <name> --task "<one line>"   -> JSON: invocation, subagent_type, model, description, job_dir
2. Agent tool: subagent_type=<name>, description=<description EXACTLY>, model=<model, omit if null>, prompt=<BRIEF>
3. Read the AGENT REPORT. Verify its outputs exist and are non-empty.
4. JC invoke-end <inv> --job <id> --status completed|failed|blocked --summary "..." --outputs <paths> --actual-model <model if known>
```
BRIEF (the agent knows nothing else): job id, absolute job dir, which input files to read (paths only),
the task, the round number if any, and "follow your skill". Pass reviewers the artifacts, **not** the
author's opinion of them.

## Pipeline
1. `JC init "<requirement>"` -> job id + `factory/jobs/<id>/requirement.original.md`.
2. **Planner** -> outputs `requirement.md`, `plan.md`, `tasks/*.md`. `invoke-end` passes the stage only if all exist.
3. **QA Analysis loop** (limit from `factory.json` `qa_review_rounds`, default 3):
   a. `qa-analyser` -> `qa/qa-analysis.md`, `test-scenarios.md`, `test-cases.md`, `traceability-matrix.md`.
   b. `qa-reviewer` (independent) -> `qa/review-round-<n>.md` ending with `Final decision: PASS|CHANGES_REQUIRED|BLOCKED`.
   c. Record it: `JC review --job <id> --verdict <V> --inv <reviewer inv>` (refused unless the report's decision matches).
   d. CHANGES_REQUIRED -> give the report to a new `qa-analyser` run; repeat from (b). At the limit the job becomes BLOCKED: tell the human; only `JC unblock ... --source chat --quote` continues it.
4. **Builder** (only after QA PASS; the Worktree Manager is `jobctl`, not an agent):
   a. `JC repo-add --job <id> --name <n> --path <repo>` for each repository (frontend/backend/etc.; target branch defaults to `target_branch` in `factory.json`).
   b. Invoke `builder` with `--task plan` -> `build/assignments.md`.
   c. `JC integration-start --job <id>` (creates `<job>-integration` per repo; developers never touch main).
   d. For each wave: `JC worktree-add --job <id> --task <task-id> --agent <developer> [--repo <n>] [--slug <s>]`, then `JC invoke-start --agent <developer> --worktree <branch>` for every worktree of the wave and launch **all Agent calls in one message** (parallel). Pass `worktree_path` and the task + approved test cases in the brief. `invoke-end` each; a developer with uncommitted work cannot complete (record it `failed`; the worktree is preserved and can be retried).
   e. After **every** developer of the wave has ended: `JC integrate --job <id>`. A `CONFLICT` -> `JC worktree-reopen` and re-invoke that developer to merge `<job>-integration` into its branch and resolve it, then `integrate` again. Next wave's worktrees are created after this, so they start from the integrated code.
   f. `JC build-check --job <id> --cmd "<the project's build/test command>"` per repository (real command, real exit code, log in `logs/`).
   g. Invoke `builder` with `--task report` -> `build.md`; then `JC builder-done --job <id>`. It refuses unless everything is integrated, every conflict resolved, a build check passed on the current integration head, and `build.md` has all required sections. It then removes only clean, integrated worktrees (anything with uncommitted work is preserved).
   Never merge an integration branch into the target branch yourself - only `JC ship` does that (step 6).
5. **Verification** (stage ids `verification`, agents `qa-execution` and `verification`):
   a. Invoke `qa-execution` (task "round N"). Give it `build.md`, the integration worktree path(s) from `JC status`, the approved QA files and (round > 1) the previous defects. Use `invoke-end --status completed` whenever it wrote its report - a failing test is a *result*, not an agent failure. `invoke-end` parses `verification/test-execution-round-<n>.md` and refuses it if a PASS/FAIL has no real evidence file, a case is missing, or a FAIL has no defect.
   b. Invoke `verification` for that round -> `verification/verification-round-<n>.md` (+ `final-verification.md` on PASS). Record: `JC verdict --job <id> --verdict <V> --inv <verification inv>`. The engine refuses PASS while any case failed, any BLOCKED/NOT_EXECUTED case has no human-approved exception (`JC exception-add ... --source chat --quote`, only when the human says so), or a critical/high defect is unresolved.
   c. CHANGES_REQUIRED -> `JC fix-start --job <id>` (re-opens the Builder, new build round), invoke `builder --task plan` with the verification report + defects, run the Builder steps 4c-4g again with fix tasks (`fix-<round>-<n>`), then `qa-execution` again (retest + regression) and `verification` again. Every round's files stay; the limit is `verification_rounds` (default 3), then the job is BLOCKED for the human.
   d. FAILED or BLOCKED -> the job is BLOCKED: tell the human; `JC unblock ... --source chat --quote` only after they respond.
6. **Ship** (stage id `ship`, no agent): when Verification is PASSED run `JC ship --job <id>`. It re-checks the verification gate, dry-runs the merge of every integration branch into its target branch (refused, with nothing merged, if the target checkout is dirty, on another branch or would conflict), merges, commits under the factory identity, removes the integration worktrees, writes `ship.md` and completes the job. Push to `origin` happens only with `--push`, `FACTORY_SHIP_PUSH=1` or `ship_push` in the settings. There is no human step; a refusal or a partial merge BLOCKs the job for a person to fix.

7. **Learn** (after the job is terminal, or BLOCKED): `python factory/tools/brain.py mine --job <id>` turns the run's refusals and review findings into lessons (code, no model). On a terminal job also run `brain.py digest --job <id>`, invoke the `self-learning-brain` agent (it writes `learning/proposals.json`), then `brain.py ingest --job <id>` - the engine rejects any lesson that tries to weaken a gate. The best lessons for each agent are added to its brief on later runs (`brain.select`); lessons that do not help are switched off automatically. No human approves lessons. The headless driver does all of this by itself after `done`.

When a phase is not implemented yet, stop after the last implemented stage and tell the human plainly what is missing; never fake the rest.

## Recovery
If a session closed: `JC status --job <id>` -> `JC recover --job <id>` (marks agents that never reported as `interrupted`, keeps their partial output) -> `JC next --job <id>`. Completed stages are never repeated; a retry is allowed up to `max_agent_attempts`.

## Models
Read from `factory/config/job-models.json` by `invoke-start`. If it prints a configuration error, report it - never switch models yourself.
