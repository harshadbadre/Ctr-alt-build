# Factory Memory & Learning

The **Factory Memory & Learning Agent** (`learning-agent`, agent id `learning_agent`) makes later runs
better by learning from what already happened. It only **proposes**; factoryctl validates and stores; a human
approves; the Orchestrator applies lessons by passing a few relevant ones to agents. Nothing changes
agent instructions, the skill, the workflow, config or architecture automatically.

## Lifecycle

```mermaid
flowchart LR
    R["A story is delivered (between stories)<br/>or the run is complete / failed"] --> L["learning-agent round n reads what happened<br/>since the last round: artifacts, reviews,<br/>QA, defects, events, tokens, models"]
    L --> P["learning/round-n/lessons-proposed.json<br/>+ learning/round-n/report.md"]
    P --> I{"factoryctl kb-ingest<br/>evidence? secrets/PII?<br/>duplicate? verified?"}
    I -->|rejected| X["reported, never stored"]
    I -->|duplicate| M["merged into the existing lesson<br/>(new evidence, revalidated)"]
    I -->|new| N["stored as PROPOSED"]
    N --> H{"Human approves<br/>chat or dashboard"}
    H -->|approve| A["APPROVED - eligible for reuse"]
    A --> Q["Next run: invoke-start --with-lessons<br/>selects only relevant lessons"]
    Q --> F["Outcome recorded at the next learning step<br/>helped / no_effect / harmful"]
```

## What a lesson contains

`id` (LSN-nnnn), `category` (one of 10), `scope` (`general` = reusable engineering knowledge;
`project` = only for runs with the same `--project` key), `title`, `description`, `applies_to`
(agents, stages), `tags`, `kind` (`verified` = backed by a review, PR review, QA result, check or
integration record; otherwise `hypothesis`), `confidence` (high/medium/low), `evidence` (run +
artifact + detail), `origin_run`, `runs`, `created_at`, `last_validated_at`, `reuse_count`,
`outcomes` (helped / no_effect / harmful), `status` (proposed / approved / deactivated / deleted),
`revision`, `approved_by`.

Categories: requirement analysis, business analysis, UI/UX, development, QA and test coverage, code
review, architecture and integration, model performance, cost optimization, common execution failures.

## Safeguards (enforced by `factoryctl kb-ingest`)

- Learning runs outside the main flow: after a story delivery (no story in progress) or after the run
  is complete/failed - never on a story still in progress. Every lesson needs evidence that exists in that run.
- "Verified" without a review/QA/check/integration artifact is downgraded to "hypothesis".
- Lessons that look like secrets, credentials or personal data (emails, phone numbers) are rejected.
- Near-duplicates (same category, ≥ 82 % text similarity) are merged, not added.
- Reuse feedback is accepted only for lessons that were actually used in that run.
- Lessons with repeated `harmful` outcomes stop being selected.
- Improvement proposals (to agents, skill, workflow, config) are stored as *open* for a human to read;
  they are never applied automatically.

## Applying knowledge

`factoryctl invoke-start ... --with-lessons` returns at most `lessons_per_invocation` (default 5)
approved lessons, filtered by project scope and by the invoking agent/stage, ranked by overlap with
the problem statement and task, confidence, kind and past outcomes - never the whole knowledge base.
The invocation records which lessons it received (`invocations[].lessons`), and the lesson's
`reuse_count` and usage list are updated.

## Storage, versions and audit

`workspace/knowledge/lessons.json` (current version), `versions/vNNNN.json` (every previous version),
`history.jsonl` (who changed what: ingest, approve, deactivate, reactivate, delete, clear, used).
Only factoryctl writes here (the guard hook blocks agents and hand edits). Deleting marks a lesson
`deleted` (kept for audit); clearing needs the exact confirmation `CLEAR KNOWLEDGE BASE` and keeps the
previous version in `versions/`. The dashboard's **Knowledge** view inspects, searches, approves,
deactivates, reactivates, deletes and clears - as requests the Orchestrator applies (`factoryctl sync`).
