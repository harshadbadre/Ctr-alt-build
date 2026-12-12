# Ctrl+Alt+Build workflow (v3)

The authoritative phase rules for the Orchestrator. Every transition below is also enforced by
`factory/tools/factoryctl.py` - when the two disagree, the tool refuses and the Orchestrator must
fix the cause, not work around it. Diagram: [diagrams/software-factory-flow.mmd](diagrams/software-factory-flow.mmd).
Git isolation: [git-worktree-manager.md](git-worktree-manager.md). Learning: [learning.md](learning.md).

**What changed in v3** (2026-12-12): the factory builds **one story at a time**. Discovery,
requirements, design and QA preparation run once per run for the whole backlog; then every story
runs its own cycle - task decomposition, frontend + backend development and review, 5/5 PR review,
merge + build/smoke tests, final QA of its acceptance criteria and the human's delivery approval -
and the next story starts **only when the human says "work on next story"**. The Product Discovery
Agent works alone (the five discovery specialists are retired - see `factory/retired-agents/`); the
human story-selection gate is replaced by the "work on next story" command; learning runs after
deliveries. Runs created with v1 or v2 are kept (read-only) and still shown by the dashboard.

## Stages (dashboard + state ids)

| # | Stage id | Stage | Phase | Owner | Track | Runs |
|---:|---|---|---|---|---|---|
| 1 | `product_discovery` | Product Discovery | P1 | product-discovery | | once |
| 2 | `brd_preparation` | BRD Preparation | P2 | business-analyst | | once |
| 3 | `user_stories` | User Story Creation | P2 | business-analyst | | once |
| 4 | `uiux_design` | UI/UX Design | P3 | ui-ux | A | once |
| 5 | `design_review` | Product & UX Review | P3 | product-ux-reviewer | A | once |
| 6 | `qa_analysis` | QA Preparation | P3 | qa | B (parallel) | once |
| 7 | `story_selection` | Next Story Selection | P4 | orchestrator, on the **human's command** | | per story |
| 8 | `task_decomposition` | Task Decomposition | P4 | builder | | per story |
| 9 | `worktree_creation` | Git Worktree Creation | P4 | orchestrator (Git Worktree Manager) | | per story |
| 10 | `frontend_development` | Frontend Development | P4 | frontend-developer | FE | per story |
| 11 | `backend_development` | Backend Development | P4 | backend-developer | BE | per story |
| 12 | `frontend_review` | Frontend Review | P4 | frontend-reviewer | FE | per story |
| 13 | `backend_review` | Backend Review | P4 | backend-reviewer | BE | per story |
| 14 | `pr_review` | Pull Request Review (5/5) | P4 | pull-request-reviewer | | per story |
| 15 | `merge_to_main` | Merge FE + BE into Main | P5 | orchestrator | | per story |
| 16 | `integration_verification` | Build + Smoke Tests | P5 | orchestrator | | per story |
| 17 | `final_qa` | Final QA (acceptance criteria) | P6 | qa | | per story |
| 18 | `human_final_approval` | Story Delivery Approval | P7 | **human** | | per story |
| 19 | `knowledge_capture` | Learning & Knowledge Capture | P8 | learning-agent (outside the main flow) | | after deliveries |

Stages 7-18 are reset to `not_started` by every `story-start`; the previous story's stages, PRs and
QA result are kept in `stories.<id>.history`. Stage statuses: `not_started`, `in_progress`,
`completed`, `failed`, `blocked`, `waiting_for_approval`, `rework_required`, `not_applicable` (needs
a written reason, e.g. a story with no frontend work). A stage is completed only by its **owner's**
invocation, by a review/ingest command, by `story-start` (stage 7) or by a human decision (stage 18).

## Phases: entry -> work -> exit

| Phase | Entry criteria (enforced) | Work | Exit criteria |
|---|---|---|---|
| P1 Discovery | run initialised | Product Discovery Agent alone (requirements, users, rules, technical, scope) -> human answers | discovery exists; no unresolved **blocking** question |
| P2 Requirements | discovery completed | BA writes BRD + stories (`priority`, `depends_on`) | BRD + stories exist |
| P3 Design + QA preparation (parallel) | stories completed | Track A: UI/UX designs **all** stories -> Product & UX Reviewer PASS / CHANGES_REQUIRED loop. Track B: QA preparation (test cases for all stories) | reviewer PASS on the *current* design version; QA preparation completed after the latest story change -> **backlog ready**; Orchestrator STOPS |
| P4 Story execution | human says **"work on next story"**; backlog ready; no story in progress; no agent running | factoryctl picks the next eligible story -> Builder decomposes it -> Worktree Manager isolates -> FE/BE developers -> FE/BE reviewers -> PR + checks -> PR reviewer | every planned branch of the story has a 5/5 PR merged by the Orchestrator |
| P5 Integration | every planned branch of the story merged (both repos) | build / smoke checks across both `main` branches (`FX_STORY` set) | all pass on the current heads of both repositories |
| P6 Final QA | P5 passed on current heads | QA verifies the story's acceptance criteria (+ regression) with evidence on both integrated `main`s | QA PASS for **this story**: 0 failed, 0 blocked, no open critical/high defect, `tested_commits` = both heads |
| P7 Delivery | P6 PASS on current heads | Orchestrator presents the story's delivery report and STOPS | human APPROVE -> story **delivered**; next story waits for the human's command; when no story is pending the run is **COMPLETE** |
| P8 Learning | a story delivered and none in progress, or run complete/failed | learning-agent proposes lessons for the round; factoryctl validates and stores them as *proposed*; human approves | lessons ingested; approvals recorded |

**Story eligibility.** `story-start` picks the first story that is `pending` and whose `depends_on`
are all **delivered**, ordered by priority (must, should, could) then backlog order. The human may
name a specific eligible story instead. A rejected story never satisfies a dependency.

## Review loops

| Loop id | Entry | Reviewer (independent) | PASS -> | Rework destination | Attempts / limit |
|---|---|---|---|---|---|
| `design` | design vN completed | product-ux-reviewer | backlog ready (with QA prep) | ui-ux (new version vN+1) | `retry_limit` failures -> escalated to the Orchestrator -> human |
| QA gap feedback | QA lists gaps | (routing) | - | BA updates stories -> QA refreshes cases | tracked as feedback items |
| `impl:<repo>:<branch>` | developer finished | frontend-/backend-reviewer | PR may open (pinned to head SHA) | same developer, same branch | `retry_limit` -> escalation |
| `pr:<id>` | impl PASS on head | pull-request-reviewer | merge authorised (5/5 only) | developer, same branch -> impl review -> checks -> PR review | `retry_limit` -> escalation |
| `integration:<story>` | every planned branch merged | orchestrator checks | final QA may start | `fix/<slug>` branch -> P4 build steps -> integrate | `retry_limit` -> escalation |
| `qa-final:<story>` | integration passed on current heads | qa | delivery gate | defects -> `fix/<slug>` -> P4-P5 -> QA | `retry_limit` -> escalation |

Every attempt is recorded (verdict, reviewer, report, design version / SHA, story, time). At the
limit the run waits on gate `escalation:<loop>`: the human grants another `retry_limit` attempts or stops the run.

## Human decisions

| Decision | Presented | Options | Effect |
|---|---|---|---|
| **"work on next story"** (`story-start`) | backlog with status, priority, dependencies; next eligible story | next by priority, or a named eligible story | starts that story's cycle (P4-P7) |
| `story_delivery` | story delivery report: acceptance criteria with QA evidence, tasks, merged PRs per repo with scores, build + smoke, defects, risks, tokens, lessons used | approve / changes / reject | approve -> delivered, wait for the next command (or COMPLETE); changes -> routed rework; reject -> story closed as rejected (its merged code stays on `main`) |
| `run-close` | stories not built yet | close | run COMPLETE without building the remaining stories (no story may be in progress) |
| `escalation:<loop>` | attempt history | approve (more attempts) / changes / reject (stop run) | - |
| knowledge base | proposed lessons, history | approve / deactivate / reactivate / delete / clear (confirmed) | only approved lessons are reused |

A decision is recorded only from the human's exact words in chat (`--source chat --quote`) or a
dashboard request id. **Silence is never approval, and the next story never starts by itself.** The
design review has no human gate by design: the Product & UX Reviewer owns it.

## Agent contracts (inputs -> outputs, run-relative)

| Agent | Reads | Writes |
|---|---|---|
| product-discovery | problem statement, human answers | `discovery/discovery.md`, `discovery/discovery.json` |
| business-analyst | discovery | `brd/brd.md`, `stories/user-stories.md`, `stories/stories.json`, `stories/traceability.md` |
| ui-ux | discovery, BRD, all stories; review feedback | `designs/v<N>/design-spec.md`, `designs/v<N>/screens/*.html` |
| product-ux-reviewer | discovery, BRD, all stories, `designs/v<N>/` | `reviews/design-review-v<N>.md` |
| qa (A, preparation) | discovery, BRD, all stories | `qa/qa-analysis.md`, `qa/test-cases.md`, `qa/test-cases.json` |
| qa (B, per story) | both `main` checkouts, the story's criteria, test cases, plan | `qa/execution/<story>/results.json`, `evidence/*`, `report.md` |
| builder (per story) | the story, approved design, BRD, discovery, both repos, earlier plans | `implementation/<story>/plan.md`, `implementation/<story>/tasks.json` |
| frontend-/backend-developer | plan, tasks, story, design, contracts; feedback | commits in its worktree; `implementation/<story>/<branch>-report.md` |
| frontend-/backend-reviewer | worktree diff, report, story, design/plan | `reviews/impl-<branch>-<n>.md` |
| pull-request-reviewer | PR diff, description, reviews, check logs | `pull-requests/<id>/review-<n>.md` |
| learning-agent | the run (read-only) since the previous round + knowledge base | `learning/round-<n>/report.md`, `learning/round-<n>/lessons-proposed.json` |
| orchestrator | everything | state via factoryctl; PR descriptions, `reports/<story>-delivery.md` |

Every agent ends with an `AGENT REPORT` block. Every brief includes only the lessons factoryctl
selected for that agent and stage.
