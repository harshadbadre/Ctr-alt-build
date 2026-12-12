# Builder vs Git Worktree Manager

Two separate responsibilities - one is AI judgement, the other is deterministic code.

| | **Builder** (AI agent, `.claude/agents/builder.md`) | **Git Worktree Manager** (`factoryctl`, no AI) |
|---|---|---|
| Decides | **What** to build for the current story: tasks, owners, order | **How** work is isolated and assigned |
| Input | the story started by "work on next story", approved design, BRD, discovery, both repos, earlier stories' plans | the Builder's `implementation/<story>/tasks.json` + run state |
| Output | `implementation/<story>/plan.md`, `implementation/<story>/tasks.json` | git branches, worktrees, assignments, tracking records (tagged with the story) |
| Never | creates branches/worktrees, writes code | invents tasks, changes the plan |

## Builder: task decomposition

- One story per invocation -> tasks `<STORY-ID>-Tnn` (e.g. `ECOM-US-001-T01 Product Listing API`,
  `-T02 Product Listing UI`, `-T03 Pagination`, `-T04 Filtering`, `-T05 Automated tests`).
- Each task is `frontend`, `backend` or `shared` (API contracts - owned by one developer, usually backend).
- API contract dependencies let frontend tasks build against the contract in parallel with the backend.
- Tasks are grouped into `feature/<slug>` branches, each in the **frontend** or **backend**
  repository, owned by exactly one developer, with `depends_on`, a `parallel_group`, owned files and
  at least one mandatory check. Branch names are unique across the run (earlier stories' branches exist).

## Git Worktree Manager: deterministic isolation

| Command | What it guarantees |
|---|---|
| `factoryctl worktree-plan <run>` | reads the **current story's** plan; creates a worktree for every planned branch whose `depends_on` branches are merged; defers the rest; refuses (per branch) ownership overlaps within a repository; idempotent - re-run after each merge |
| `factoryctl worktree-add` | one branch: from the latest `main` of the **right repository** (frontend-developer -> frontend repo, backend-developer -> backend repo); branch name `feature/*` or `fix/*`; path `worktrees/<repo>/<branch>`; only for the story in progress, after its task decomposition completed |
| `factoryctl invoke-start --worktree` | the developer must be the worktree's assignee; **one running agent per worktree** - a second is refused |
| `factoryctl invoke-end` (developer) | records the branch head, commits since base and changed files (`git log` / `git diff`) |
| `factoryctl worktree-remove` | only when no agent is working in it, the tree is clean, and the branch is merged into `main`; an unmerged branch can be discarded only with `--abandon` and the human's quoted instruction |
| guard hook | developers cannot write to the `main` checkouts (`application/<repo>`), another worktree, push, switch to `main` or manage worktrees |

## Two independent repositories

Every run has a **frontend** and a **backend** git repository (`state.git.repos`), each with its own
`main`, remote, PR mode (hosted GitHub or local review requests), branches, worktrees, PRs and merges.
Locations are configurable in `factory/config/factory.json` (`repositories.<name>.path`, may contain
`{run_id}`) or per run with `factoryctl init --frontend-repo <path> --backend-repo <path>`; an existing
repository is used as-is (its `main` must exist), a missing path becomes a new repository; default is
`workspace/runs/<run>/application/<name>`. Build + smoke tests and final QA always name both `main` heads.

## Per-story merge rule

A story reaches build + smoke tests only when **every branch in its plan** has a merged 5/5 pull
request - including branches that were deferred because of `depends_on` (factoryctl checks the plan,
not just the PRs opened so far). Later stories branch from the `main` that earlier stories merged into.
