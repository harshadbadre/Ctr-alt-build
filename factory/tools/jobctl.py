#!/usr/bin/env python3
"""
jobctl - the Ctrl+Alt+Build Orchestrator's job state engine for workflow v4 (stdlib only).

Workflow v4 (five stages, one job per requirement):
    Planner -> QA Analysis (analyser + reviewer loop) -> Builder -> Verification -> Ship

Only the Orchestrator (the Claude Code session running the `factory` skill) calls the write
commands. Agents never call this tool; factory/tools/guard.py blocks them if they try.

Every write command takes a per-job lock, verifies that state.json was not edited outside jobctl
(sha256 chain over events.jsonl), validates the transition, then writes
factory/jobs/<job>/state.json + events.jsonl and refreshes factory/board.json.

Phase 1 implements: job creation, the stage graph and its gates, agent invocation records,
the QA review loop (PASS / CHANGES_REQUIRED / BLOCKED, configurable round limit, immutable
review rounds), human unblock, cancel, interruption recovery and a deterministic next-action.
Later phases extend this file (worktrees, execution rounds, verification, approval, usage).
A missing artifact or missing reviewer response is NEVER treated as success.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factoryctl as fx  # noqa: E402  (shared deterministic helpers: lock, json io, clock)

FactoryError = fx.FactoryError
now, read_json, write_json, file_lock, csv = fx.now, fx.read_json, fx.write_json, fx.file_lock, fx.csv

SCHEMA = 4
STATUSES = ["PENDING", "RUNNING", "WAITING_FOR_REVIEW", "CHANGES_REQUIRED", "BLOCKED", "PASSED", "FAILED",
            "COMPLETED", "REJECTED", "CANCELLED"]
TERMINAL = ("COMPLETED", "REJECTED", "CANCELLED")
STAGES = [  # (id, label, agents)
    ("planner", "Planner", ["planner"]),
    ("qa_analysis", "QA Analysis", ["qa-analyser", "qa-reviewer"]),
    ("builder", "Builder", ["builder", "frontend-developer", "backend-developer",
                            "test-automation-developer", "documentation-developer"]),
    ("verification", "Verification", ["qa-execution", "verification"]),
    ("ship", "Ship", []),  # no agent: the Orchestrator's `ship` command merges and commits once Verification PASSED
]
STAGE_IDS = [s[0] for s in STAGES]
STAGE_LABEL = {s[0]: s[1] for s in STAGES}
AGENT_STAGE = {a: s[0] for s in STAGES for a in s[2]}
BRAIN = "self-learning-brain"  # runs outside the main flow, only on terminal jobs
AGENTS = list(AGENT_STAGE) + [BRAIN]
DEV_AGENTS = ("frontend-developer", "backend-developer", "test-automation-developer", "documentation-developer")
PREREQ = {"qa_analysis": "planner", "builder": "qa_analysis", "verification": "builder",
          "ship": "verification"}
QA_FILES = ["qa/qa-analysis.md", "qa/test-scenarios.md", "qa/test-cases.md", "qa/traceability-matrix.md"]
JOB_DIRS = ["tasks", "qa", "verification", "logs"]
JOB_RE = re.compile(r"^job-\d{3,}$")
BRANCH_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
EXEC_STATUSES = ("PASS", "FAIL", "BLOCKED", "NOT_EXECUTED")
SEVERITIES = ("critical", "high", "medium", "low")
FINAL_RE = re.compile(r"(?im)^\W*final decision\W*:\W*(PASS|FAILED|CHANGES_REQUIRED|BLOCKED)\b")
WT_OPEN = ("active", "completed", "conflict")   # worktrees that still hold unintegrated work
BUILD_HEADINGS = ["tasks completed", "agents used", "branches", "worktrees", "commits", "files changed",
                  "build results", "integration conflicts", "known issues", "deployment"]
VERDICTS = ("PASS", "CHANGES_REQUIRED", "BLOCKED")
DECISION_RE = re.compile(r"(?im)^\W*final decision\W*:\W*(PASS|CHANGES_REQUIRED|BLOCKED)\b")
# Agents allowed to (re)start while the stage is in these statuses.
START_OK = {"planner": ("PENDING", "FAILED", "CHANGES_REQUIRED"),
            "qa-analyser": ("PENDING", "RUNNING", "FAILED", "CHANGES_REQUIRED"),
            "qa-reviewer": ("WAITING_FOR_REVIEW", "RUNNING"),
            "builder": ("PENDING", "FAILED", "CHANGES_REQUIRED", "RUNNING"),
            "qa-execution": ("PENDING", "FAILED", "CHANGES_REQUIRED"),
            "verification": ("WAITING_FOR_REVIEW",)}
for _d in DEV_AGENTS:
    START_OK[_d] = ("RUNNING",)  # developers run only inside a Builder stage that is already running


class Paths:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.factory = self.root / "factory"
        self.jobs = self.factory / "jobs"
        self.board = self.factory / "board.json"
        self.models = self.factory / "config" / "job-models.json"
        self.settings = self.factory / "config" / "factory.json"


P = Paths(Path(os.environ.get("FACTORY_ROOT") or Path(__file__).resolve().parents[2]))


def set_root(root) -> None:
    global P
    P = Paths(Path(root))
    fx.set_root(root)


def settings() -> dict:
    s = {"retry_limit": 3, "qa_review_rounds": 3, "max_agent_attempts": 3}
    s.update(read_json(P.settings, {}))
    return s


# --------------------------------------------------------------------------- #
# State, integrity, transactions
# --------------------------------------------------------------------------- #
def job_dir(job: str) -> Path:
    if not JOB_RE.match(job or ""):
        raise FactoryError(f"invalid job id {job!r} (expected job-NNN)")
    d = P.jobs / job
    if not (d / "state.json").exists():
        raise FactoryError(f"unknown job {job}")
    return d


def new_state(job: str, requirement: str, limits: dict) -> dict:
    return {
        "schema": SCHEMA, "workflow_version": 4, "job_id": job, "requirement_summary": requirement[:200],
        "status": "RUNNING", "current_stage": "planner", "created_at": now(), "updated_at": now(),
        "event_seq": 0, "limits": limits,
        "stages": {sid: {"status": "PENDING", "started_at": None, "ended_at": None, "note": None}
                   for sid in STAGE_IDS},
        "invocations": [], "active_agents": [], "completed_agents": [],
        "qa_review": {"status": "not_started", "round": 0, "allowance": limits["qa_review_rounds"],
                      "limit": limits["qa_review_rounds"], "rounds": []},
        "tasks": [], "worktrees": [], "repos": {}, "builds": [], "integration_conflicts": [], "commits": [],
        "execution_rounds": [], "defects": [], "retests": [], "epoch": 0, "exceptions": [],
        "verification": {"allowance": limits.get("verification_rounds", 3), "verdicts": [], "fix_for_round": 0},
        "human": {"status": "not_requested", "history": []},  # only unblock/exception interventions
        "ship": None,
        "blocked": None, "token_usage": None,
    }


def integrity(d: Path) -> None:
    ev_path = d / "events.jsonl"
    last = None
    if ev_path.exists():
        for line in ev_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last = json.loads(line)
    if not last:
        raise FactoryError("events.jsonl is missing or empty")
    if last.get("state_sha256") != fx.sha256_file(d / "state.json"):
        raise FactoryError("state.json was changed outside jobctl (sha256 does not match the last event); "
                           "ask the human before re-baselining")


class Tx:
    def __init__(self, job, state, d):
        self.job, self.state, self.dir, self.events = job, state, d, []

    def event(self, type_: str, text: str, /, **data):
        self.events.append({"ts": now(), "type": type_, "job": self.job, "actor": "orchestrator",
                            "summary": text, "data": data})


def commit(d: Path, state: dict, events: list) -> None:
    state["updated_at"] = now()
    seq = state["event_seq"]
    for e in events:
        seq += 1
        e["seq"] = seq
    state["event_seq"] = seq
    write_json(d / "state.json", state)
    digest = fx.sha256_file(d / "state.json")
    with (d / "events.jsonl").open("a", encoding="utf-8") as f:
        for e in events:
            e["state_sha256"] = digest
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


@contextmanager
def transaction(job: str):
    d = job_dir(job)
    with file_lock(d / ".job.lock"):
        integrity(d)
        state = read_json(d / "state.json")
        tx = Tx(job, state, d)
        yield tx
        if tx.events:
            commit(d, tx.state, tx.events)
            refresh_board()


def refresh_board() -> None:
    jobs = []
    for sp in sorted(P.jobs.glob("job-*/state.json")):
        s = read_json(sp)
        jobs.append({"job_id": s["job_id"], "status": s["status"], "current_stage": s["current_stage"],
                     "stages": {k: v["status"] for k, v in s["stages"].items()},
                     "qa_review_round": s["qa_review"]["round"], "created_at": s["created_at"],
                     "updated_at": s["updated_at"], "requirement": s["requirement_summary"]})
    with file_lock(P.factory / ".board.lock"):
        write_json(P.board, {"schema": SCHEMA, "updated_at": now(), "jobs": jobs})


def stage_set(tx: Tx, sid: str, status: str, note: str | None = None) -> None:
    assert status in STATUSES, status
    st = tx.state["stages"][sid]
    prev = st["status"]
    if status == "RUNNING":
        st["started_at"] = st["started_at"] or now()
        st["ended_at"] = None
    if status in ("PASSED", "FAILED", "BLOCKED", "CANCELLED"):
        st["ended_at"] = now()
    st["status"], st["note"] = status, note
    tx.state["current_stage"] = sid
    if prev != status:
        tx.event("stage_changed", f"{STAGE_LABEL[sid]}: {prev} -> {status}", stage=sid, frm=prev, to=status,
                 note=note)


def sha(d: Path, rel_path: str) -> str:
    return hashlib.sha256((d / rel_path).read_bytes()).hexdigest()


def need_files(d: Path, paths: list[str], what: str) -> list[str]:
    bad = [p for p in paths if not (d / p).is_file() or (d / p).stat().st_size == 0]
    if bad:
        raise FactoryError(f"{what}: required artifact(s) missing or empty: {', '.join(bad)}")
    return paths


def live(state: dict) -> None:
    if state["status"] in TERMINAL:
        raise FactoryError(f"job {state['job_id']} is {state['status']}")
    if state["status"] == "BLOCKED":
        raise FactoryError(f"job is BLOCKED ({(state['blocked'] or {}).get('reason')}); a human must `unblock` it")


DEFAULT_FORBIDDEN = ("claude", "opus", "sonnet", "haiku", "fable", "anthropic")


def enforce_model_policy(agent: str, choice: dict) -> None:
    """Buildathon mode: after the reveal only free / open-weight models may run - never a Claude-family one."""
    mode = os.environ.get("FACTORY_RUNTIME_MODE") or settings().get("runtime_mode", "development")
    if mode != "buildathon":
        return
    pats = settings().get("forbidden_models") or DEFAULT_FORBIDDEN
    text = f"{choice['provider']}/{choice['model']}".lower()
    hit = next((x for x in pats if x in text), None)
    if hit:
        raise FactoryError(f"configuration error: {agent} is set to {choice['provider']}/{choice['model']}, which is "
                           f"not allowed in buildathon mode ('{hit}' is forbidden) - models are never switched silently")


def resolve_model(agent: str, profile: str | None = None) -> dict:
    cfg = read_json(P.models)
    profile = profile or os.environ.get("FACTORY_MODEL_PROFILE")
    if profile:
        prof = (cfg.get("profiles") or {}).get(profile)
        if not prof:
            raise FactoryError(f"configuration error: unknown model profile {profile}")
        model = (prof.get("agents") or {}).get(agent) or os.environ.get(prof.get("default_model_env") or "")
        if not model:
            raise FactoryError(f"configuration error: no model for {agent} in profile {profile} "
                               f"(set {prof.get('default_model_env')} or profiles.{profile}.agents.{agent})")
        choice = {"provider": prof["provider"], "model": model}
        enforce_model_policy(agent, choice)
        return choice
    choice = (cfg.get("agents") or {}).get(agent)
    if not choice:
        raise FactoryError(f"configuration error: no model configured for {agent} in factory/config/job-models.json "
                           "(models are never switched silently)")
    prov = cfg["providers"].get(choice["provider"])
    models = (prov or {}).get("models")
    if not prov or (models != "*" and choice["model"] not in [m["id"] for m in models]):
        raise FactoryError(f"configuration error: {agent} is set to {choice['provider']}/{choice['model']}, "
                           "which the provider does not offer")
    enforce_model_policy(agent, choice)
    return {"provider": choice["provider"], "model": choice["model"]}


def human_evidence(source: str | None, quote: str | None) -> dict:
    if source in ("chat", "dashboard") and (quote or "").strip():
        return {"source": source, "quote": quote}
    raise FactoryError("a human decision needs --source chat --quote '<their exact words>' "
                       "(or --source dashboard with the typed confirmation)")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Git Worktree Manager (deterministic - not an AI agent)
# --------------------------------------------------------------------------- #
def wt_root(job: str) -> Path:
    return P.root / "workspace" / "worktrees" / job


def git(path, *args, check=True):
    return fx.git(path, *args, check=check)


def dirty(path: str, untracked: bool = True) -> list[str]:
    """Uncommitted work in a working directory. `untracked=False` ignores files git does not track (build
    output such as __pycache__, node_modules, dist in the integration worktree); tracked edits always count."""
    args = ["status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])
    return [ln for ln in git(path, *args).stdout.splitlines() if ln.strip()]


def find_wt(st: dict, branch: str, repo: str | None = None) -> dict:
    hits = [w for w in st["worktrees"] if w["branch"] == branch and (not repo or w["repo"] == repo)
            and w["status"] != "removed"]
    if not hits:
        raise FactoryError(f"unknown worktree branch {branch}")
    if len(hits) > 1:
        raise FactoryError(f"branch {branch} exists in several repositories - pass --repo")
    return hits[0]


def track(wt: dict) -> None:
    """Record head, commits and changed files of a branch and whether it holds uncommitted work."""
    log = git(wt["path"], "log", "--format=%h%x09%s", f"{wt['base_sha']}..HEAD").stdout.strip()
    files = git(wt["path"], "diff", "--name-status", f"{wt['base_sha']}...HEAD").stdout.strip()
    wt["head"] = git(wt["path"], "rev-parse", "HEAD").stdout.strip()
    wt["commits"] = [ln.split("\t", 1) for ln in log.splitlines()] if log else []
    wt["files"] = [ln.split("\t", 1) for ln in files.splitlines()] if files else []
    wt["uncommitted"] = dirty(wt["path"])
    wt["tracked_at"] = now()


def repo_of(st: dict, name: str | None) -> tuple[str, dict]:
    repos = st["repos"]
    if not repos:
        raise FactoryError("no repository registered: `repo-add --job --name --path` first")
    if not name:
        if len(repos) > 1:
            raise FactoryError(f"several repositories ({', '.join(repos)}) - pass --repo")
        name = next(iter(repos))
    if name not in repos:
        raise FactoryError(f"unknown repository {name}")
    return name, repos[name]


def builder_running(st: dict) -> None:
    live(st)
    if st["stages"]["builder"]["status"] != "RUNNING":
        raise FactoryError(f"the Builder stage is {st['stages']['builder']['status']}, not RUNNING "
                           "(start the Builder first; it only starts after QA PASS)")


def cmd_repo_add(a):
    path = Path(a.path).resolve()
    if not path.is_dir():
        raise FactoryError(f"{path} is not a directory")
    git(path, "rev-parse", "--git-dir")
    target = a.target or settings().get("target_branch", "main")
    sha = git(path, "rev-parse", "--verify", f"{target}^{{commit}}").stdout.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", a.name):
        raise FactoryError("repository name must be lowercase letters, digits, - or _")
    with transaction(a.job) as tx:
        live(tx.state)
        if a.name in tx.state["repos"]:
            raise FactoryError(f"repository {a.name} is already registered")
        if tx.state["stages"]["builder"]["status"] not in ("PENDING", "RUNNING"):
            raise FactoryError("repositories can only be registered before/while the Builder runs")
        tx.state["repos"][a.name] = {"path": str(path), "target_branch": target, "target_sha": sha,
                                     "integration_branch": None, "integration_path": None, "integration_base": None}
        tx.event("repo_registered", f"Repository {a.name} registered ({target} @ {sha[:8]})", repo=a.name,
                 target=target)
    print(f"{a.name}: {path} (target {target} @ {sha[:8]})")


def cmd_integration_start(a):
    with transaction(a.job) as tx:
        st = tx.state
        builder_running(st)
        names = [a.repo] if a.repo else list(st["repos"])
        if not names:
            raise FactoryError("no repository registered")
        made = []
        for name in names:
            _, r = repo_of(st, name)
            if r["integration_branch"]:
                continue
            branch = f"{a.job}-integration"
            if git(r["path"], "rev-parse", "--verify", "--quiet", branch, check=False).returncode == 0:
                raise FactoryError(f"branch {branch} already exists in {name}; refusing to reuse it")
            wp = wt_root(a.job) / "integration" / name
            wp.parent.mkdir(parents=True, exist_ok=True)
            git(r["path"], "worktree", "add", "-b", branch, str(wp), r["target_branch"])
            r.update(integration_branch=branch, integration_path=str(wp),
                     integration_base=git(wp, "rev-parse", "HEAD").stdout.strip())
            made.append(name)
            tx.event("integration_branch_created", f"{name}: {branch} created from {r['target_branch']}",
                     repo=name, branch=branch)
    print(json.dumps({"created": made}))


def cmd_worktree_add(a):
    if a.agent not in DEV_AGENTS:
        raise FactoryError(f"worktrees are assigned to {', '.join(DEV_AGENTS)}")
    with transaction(a.job) as tx:
        st = tx.state
        builder_running(st)
        rname, r = repo_of(st, a.repo)
        if not r["integration_branch"]:
            raise FactoryError(f"{rname} has no integration branch yet: run `integration-start`")
        tf = next((f"{x}/{a.task}.md" for x in ("tasks", "build") if (tx.dir / x / f"{a.task}.md").is_file()), None)
        if not tf:
            raise FactoryError(f"worktree task: tasks/{a.task}.md (or build/{a.task}.md for fix tasks) is missing")
        slug = fx.slug(a.slug or a.agent.split("-")[0])
        branch = f"{a.task}-{slug}"
        if not BRANCH_RE.match(branch) or branch in (r["target_branch"], "main", "master", r["integration_branch"]):
            raise FactoryError(f"invalid branch name {branch}: agents never develop on main/master/integration")
        if not (a.task.startswith("task-") or a.task.startswith("fix-")):
            raise FactoryError("task ids look like task-NNN or fix-<round>-<n>")
        for w in st["worktrees"]:
            if w["status"] != "removed" and w["repo"] == rname and w["branch"] == branch:
                raise FactoryError(f"branch {rname}:{branch} already has a worktree")
            if w["status"] in WT_OPEN and w["task"] == a.task and w["agent"] == a.agent and w["repo"] == rname:
                raise FactoryError(f"task {a.task} is already assigned to {a.agent} ({w['branch']})")
        wp = wt_root(a.job) / branch / rname
        if wp.exists():
            raise FactoryError(f"{wp} already exists; no two agents may share a working directory")
        wp.parent.mkdir(parents=True, exist_ok=True)
        git(r["path"], "worktree", "add", "-b", branch, str(wp), r["integration_branch"])
        base = git(wp, "rev-parse", "HEAD").stdout.strip()
        wt = {"id": f"wt-{len(st['worktrees']) + 1:03d}", "repo": rname, "branch": branch, "path": str(wp),
              "task": a.task, "agent": a.agent, "base_sha": base, "head": base, "status": "active", "commits": [],
              "files": [], "uncommitted": [], "created_at": now(), "merge_commit": None,
              "epoch": st.get("epoch", 0)}
        st["worktrees"].append(wt)
        tx.event("worktree_created", f"{rname}:{branch} -> {a.agent} for {a.task}", worktree=wt["id"],
                 repo=rname, branch=branch, agent=a.agent, task=a.task)
    print(json.dumps({"worktree": wt["id"], "repo": rname, "branch": branch, "path": str(wp)}, indent=2))


def cmd_worktree_status(a):
    with transaction(a.job) as tx:
        for w in tx.state["worktrees"]:
            if w["status"] != "removed" and Path(w["path"]).is_dir():
                track(w)
        rows = [{k: w[k] for k in ("id", "repo", "branch", "task", "agent", "status", "head")}
                | {"commits": len(w["commits"]), "uncommitted": len(w["uncommitted"])}
                for w in tx.state["worktrees"]]
    print(json.dumps(rows, indent=2))


def cmd_worktree_reopen(a):
    """Conflict resolution / rework: the same developer continues on the same branch."""
    with transaction(a.job) as tx:
        wt = find_wt(tx.state, a.branch, a.repo)
        if wt["status"] not in ("conflict", "completed"):
            raise FactoryError(f"{wt['branch']} is {wt['status']}; only conflict/completed worktrees reopen")
        wt["status"] = "active"
        tx.event("worktree_reopened", f"{wt['repo']}:{wt['branch']} reopened: {a.reason}", branch=wt["branch"])
    print("reopened")


def cmd_worktree_abandon(a):
    with transaction(a.job) as tx:
        wt = find_wt(tx.state, a.branch, a.repo)
        wt["status"] = "abandoned"
        wt["note"] = a.reason
        tx.event("worktree_abandoned", f"{wt['repo']}:{wt['branch']} abandoned: {a.reason} (kept on disk)",
                 branch=wt["branch"])
    print("abandoned (worktree and branch preserved)")


def merge_env(path: str) -> dict:
    env = dict(os.environ)
    if not git(path, "config", "user.name", check=False).stdout.strip():  # only when none is configured
        env.update(GIT_COMMITTER_NAME="Ctrl+Alt+Build", GIT_COMMITTER_EMAIL="ctrl-alt-build@localhost",
                   GIT_AUTHOR_NAME="Ctrl+Alt+Build", GIT_AUTHOR_EMAIL="ctrl-alt-build@localhost")
    return env


def cmd_integrate(a):
    with transaction(a.job) as tx:
        st = tx.state
        builder_running(st)
        busy = [i["id"] for i in st["invocations"] if i["status"] == "running" and i["agent"] in DEV_AGENTS]
        if busy:
            raise FactoryError(f"wait for every developer subagent before integrating (running: {', '.join(busy)})")
        cands = [w for w in st["worktrees"] if w["status"] == "completed" and (not a.branch or w["branch"] == a.branch)]
        if not cands:
            raise FactoryError("no completed, unintegrated worktree to integrate")
        for w in cands:
            track(w)
            if w["uncommitted"]:
                raise FactoryError(f"{w['repo']}:{w['branch']} has uncommitted changes - not integrating; "
                                   "the developer must commit (worktree is preserved)")
            if not w["commits"]:
                raise FactoryError(f"{w['repo']}:{w['branch']} has no commits to integrate")
        for name in {w["repo"] for w in cands}:  # check everything before the first merge
            if dirty(st["repos"][name]["integration_path"], untracked=False):
                raise FactoryError(f"integration worktree of {name} has uncommitted changes to tracked files")
        result = []
        for w in cands:
            r = st["repos"][w["repo"]]
            ip = r["integration_path"]
            env = merge_env(ip)
            m = subprocess.run(["git", "-C", ip, "merge", "--no-ff", "-m", f"Integrate {w['branch']} ({w['task']})",
                                w["branch"]], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               env=env)
            if m.returncode != 0:
                files = git(ip, "diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
                if not files:  # not a content conflict: a real git failure must not be reported as one
                    git(ip, "merge", "--abort", check=False)
                    raise FactoryError(f"git merge of {w['branch']} failed: {(m.stderr or m.stdout).strip()}")
                git(ip, "merge", "--abort", check=False)
                w["status"] = "conflict"
                st["integration_conflicts"].append({"branch": w["branch"], "repo": w["repo"], "files": files,
                                                    "at": now(), "resolved": False})
                tx.event("integration_conflict", f"{w['repo']}:{w['branch']} conflicts in {', '.join(files) or '?'}",
                         branch=w["branch"], files=files)
                result.append({"branch": w["branch"], "result": "CONFLICT", "files": files})
            else:
                w["status"] = "integrated"
                w["merge_commit"] = git(ip, "rev-parse", "HEAD").stdout.strip()
                for c in st["integration_conflicts"]:
                    if c["branch"] == w["branch"] and c["repo"] == w["repo"]:
                        c["resolved"] = True
                st["commits"] += [{"repo": w["repo"], "branch": w["branch"], "sha": c[0], "subject": c[1]}
                                  for c in w["commits"]]
                tx.event("branch_integrated", f"{w['repo']}:{w['branch']} merged into {r['integration_branch']}",
                         branch=w["branch"], merge_commit=w["merge_commit"])
                result.append({"branch": w["branch"], "result": "MERGED", "merge_commit": w["merge_commit"][:10]})
    print(json.dumps(result, indent=2))


def cmd_build_check(a):
    failed = None
    with transaction(a.job) as tx:
        st = tx.state
        builder_running(st)
        rname, r = repo_of(st, a.repo)
        if not r["integration_path"]:
            raise FactoryError("no integration worktree to check")
        n = len(st["builds"]) + 1
        log_rel = f"logs/build-{n:03d}.log"
        t0 = time.time()
        try:
            c = subprocess.run(a.cmd, shell=True, cwd=r["integration_path"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=int(a.timeout))
            code, out = c.returncode, (c.stdout or "") + (c.stderr or "")
        except subprocess.TimeoutExpired:
            code, out = 124, f"TIMEOUT after {a.timeout}s"
        (tx.dir / log_rel).write_text(f"$ {a.cmd}\n(exit {code})\n\n{out}", encoding="utf-8")
        rec = {"n": n, "repo": rname, "cmd": a.cmd, "exit_code": code, "passed": code == 0, "log": log_rel,
               "head_sha": git(r["integration_path"], "rev-parse", "HEAD").stdout.strip(),
               "seconds": round(time.time() - t0, 1), "at": now()}
        st["builds"].append(rec)
        tx.event("build_check", f"{rname}: `{a.cmd}` -> {'PASS' if code == 0 else 'FAIL'} (exit {code})", **rec)
        failed = code
    print(json.dumps(rec, indent=2))
    if failed:  # the failure is recorded first, then reported
        raise FactoryError(f"build check failed (exit {failed}); see {log_rel}")


def cmd_builder_done(a):
    with transaction(a.job) as tx:
        st, d = tx.state, tx.dir
        builder_running(st)
        problems = []
        if any(i["status"] == "running" for i in st["invocations"]):
            problems.append("agents are still running")
        wts = [w for w in st["worktrees"] if w["status"] != "removed"]
        ep = st.get("epoch", 0)
        if not any(w["status"] in ("integrated",) and w.get("epoch", 0) == ep for w in wts):
            problems.append("nothing was integrated in this build round")
        problems += [f"{w['repo']}:{w['branch']} is {w['status']} (integrate, reopen or abandon it)"
                     for w in wts if w["status"] in WT_OPEN]
        problems += [f"unresolved merge conflict in {c['repo']}:{c['branch']}"
                     for c in st["integration_conflicts"] if not c["resolved"]]
        for name, r in st["repos"].items():
            if not any(w["repo"] == name and w["status"] == "integrated" and w.get("epoch", 0) == ep for w in wts):
                continue
            head = git(r["integration_path"], "rev-parse", "HEAD").stdout.strip()
            ok = [b for b in st["builds"] if b["repo"] == name and b["head_sha"] == head and b["passed"]]
            if not ok:
                problems.append(f"no passing build check of {name} on its current integration head {head[:8]}")
        if not any(i["agent"] == "builder" and i.get("task") == "report" and i["status"] == "completed"
                   and i.get("epoch", 0) == ep for i in st["invocations"]):
            problems.append("the Builder's completed 'report' invocation")
        if (d / "build.md").is_file() and (d / "build.md").stat().st_size:
            text = (d / "build.md").read_text(encoding="utf-8").lower()
            problems += [f"build.md section '{h}'" for h in BUILD_HEADINGS if h not in text]
            if ep > 0 and sha(d, "build.md") == st.get("build_md_sha"):
                problems.append("build.md is unchanged since the previous build round (update it for the fixes)")
        else:
            problems.append("build.md")
        if problems:
            raise FactoryError("Builder cannot be completed: " + "; ".join(problems))
        cleaned, kept = [], []
        for w in wts:
            if w["status"] == "integrated":
                rm = subprocess.run(["git", "-C", st["repos"][w["repo"]]["path"], "worktree", "remove", w["path"]],
                                    capture_output=True, text=True)
                if rm.returncode == 0:
                    w["status"] = "removed"
                    cleaned.append(w["branch"])
                else:
                    kept.append(w["branch"])  # e.g. uncommitted work: preserved, never forced
        st["build_md_sha"] = sha(d, "build.md")
        st["build_summary"] = {"integration_heads": {n: git(r["integration_path"], "rev-parse", "HEAD").stdout.strip()
                                                     for n, r in st["repos"].items() if r["integration_path"]},
                               "at": now()}
        stage_set(tx, "builder", "PASSED", "all tasks integrated, build checks green, build.md complete")
        tx.event("builder_done", "Builder stage passed", cleaned=cleaned, preserved=kept)
    print(json.dumps({"builder": "PASSED", "worktrees_cleaned": cleaned, "worktrees_preserved": kept}))


def cmd_init(a):
    text = (a.requirement or "").strip()
    if not text:
        raise FactoryError("a requirement is required")
    P.jobs.mkdir(parents=True, exist_ok=True)
    nums = [int(p.name.split("-")[1]) for p in P.jobs.glob("job-*") if JOB_RE.match(p.name)]
    job = a.job or f"job-{(max(nums) + 1 if nums else 1):03d}"
    if not JOB_RE.match(job):
        raise FactoryError("job id must look like job-NNN")
    d = P.jobs / job
    if d.exists():
        raise FactoryError(f"{job} already exists - jobs are never overwritten")
    for sub in JOB_DIRS:
        (d / sub).mkdir(parents=True)
    (d / "requirement.original.md").write_text(f"# Original requirement ({job})\n\n{text}\n", encoding="utf-8")
    s = settings()
    state = new_state(job, text, {"qa_review_rounds": int(s["qa_review_rounds"]),
                                  "max_agent_attempts": int(s["max_agent_attempts"]),
                                  "verification_rounds": int(s.get("verification_rounds", 3))})
    ev = {"ts": now(), "type": "job_created", "job": job, "actor": "orchestrator",
          "summary": f"Job {job} created", "data": {"requirement": text}}
    with file_lock(d / ".job.lock"):
        commit(d, state, [ev])
    refresh_board()
    print(json.dumps({"job_id": job, "job_dir": str(d), "next": "invoke the planner"}, indent=2))


def cmd_invoke_start(a):
    if a.agent not in AGENTS:
        raise FactoryError(f"unknown agent {a.agent}")
    with transaction(a.job) as tx:
        st = tx.state
        wt = None
        if a.agent == BRAIN:
            if st["status"] not in TERMINAL:
                raise FactoryError("the self-learning-brain runs only after the job reached a terminal state")
            sid = None
        else:
            live(st)
            sid = AGENT_STAGE[a.agent]
            pre = PREREQ.get(sid)
            if pre and st["stages"][pre]["status"] != "PASSED":
                raise FactoryError(f"cannot start {STAGE_LABEL[sid]}: {STAGE_LABEL[pre]} is "
                                   f"{st['stages'][pre]['status']}, not PASSED"
                                   + ("  (Builder never starts before QA Analysis receives PASS)" if sid == "builder" else ""))
            cur = st["stages"][sid]["status"]
            running = [i["id"] for i in st["invocations"] if i["agent"] == a.agent and i["status"] == "running"
                       and i.get("task") == a.task]
            if running:
                raise FactoryError(f"{a.agent} is already running ({running[0]}) - duplicate execution refused; "
                                   "run `recover` if that session died")
            stale = (a.agent in DEV_AGENTS and cur == "FAILED" and st["stages"][sid].get("note") == "interrupted - retry"
                     and any(i["agent"] == "builder" and i.get("task") == "plan" and i["status"] == "completed"
                             for i in st["invocations"]))  # marked failed only because a restart found it idle: resume it
            if cur not in START_OK[a.agent] and not stale:
                raise FactoryError(f"{a.agent} cannot start while {STAGE_LABEL[sid]} is {cur}")
            if a.agent == "builder" and cur == "RUNNING" and any(
                    i["agent"] == "builder" and i["status"] == "running" for i in st["invocations"]):
                raise FactoryError("the Builder is already running")
            if a.agent in DEV_AGENTS:
                if not any(i["agent"] == "builder" and i["status"] == "completed" for i in st["invocations"]):
                    raise FactoryError("developer subagents run from the Builder's completed plan")
                if not a.worktree:
                    raise FactoryError("developer agents need --worktree <branch>; they never work on main")
                wt = find_wt(st, a.worktree, a.repo)
                if wt["agent"] != a.agent:
                    raise FactoryError(f"{wt['branch']} is assigned to {wt['agent']}, not {a.agent}")
                if wt["status"] != "active":
                    raise FactoryError(f"worktree {wt['branch']} is {wt['status']}, not active")
                if any(i["status"] == "running" and i.get("worktree") == wt["branch"] and i.get("repo") == wt["repo"]
                       for i in st["invocations"]):
                    raise FactoryError(f"worktree {wt['branch']} is already in use by a running agent")
                a.task = a.task or wt["task"]
            if a.agent == "qa-analyser" and cur == "RUNNING":
                raise FactoryError("QA Analyser is already running")
            if a.agent == "qa-reviewer":
                last = [i for i in st["invocations"] if i["agent"] == "qa-analyser" and i["status"] == "completed"]
                if not last:
                    raise FactoryError("QA Reviewer needs a completed QA Analyser run to review")
                need_files(tx.dir, QA_FILES, "QA review")
                if st["qa_review"]["status"] == "passed":
                    raise FactoryError("QA review already passed")
            ver = st["verification"]
            if a.agent == "verification" and not st["execution_rounds"]:
                raise FactoryError("Verification needs completed QA Execution results")
            if a.agent == "verification" and len(ver["verdicts"]) >= len(st["execution_rounds"]):
                raise FactoryError("this execution round already has a verification verdict")
            if a.agent == "qa-execution" and cur == "CHANGES_REQUIRED" and ver["fix_for_round"] != len(st["execution_rounds"]):
                raise FactoryError("verification asked for fixes: run `fix-start`, let the Builder fix and `builder-done` "
                                   "before QA Execution retests")
        dup = [i for i in st["invocations"] if i["agent"] == a.agent and i["status"] == "running"
               and i.get("task") == a.task and i.get("worktree") == (wt["branch"] if wt else None)]
        if dup:
            raise FactoryError(f"{a.agent} is already running ({dup[0]['id']}) - duplicate execution refused; "
                               "run `recover` if that session died")
        # agent failures count; interrupted sessions and model-endpoint outages do not
        attempts = sum(1 for i in st["invocations"] if i["agent"] == a.agent and i.get("task") == a.task
                       and i["status"] == "failed" and not str(i.get("error") or "").startswith("model endpoint"))
        if attempts >= st["limits"]["max_agent_attempts"]:
            raise FactoryError(f"{a.agent} already failed {attempts} times for this task - escalate to the human")
        model = resolve_model(a.agent, getattr(a, "profile", None))
        inv_id = f"inv-{len(st['invocations']) + 1:03d}"
        inv = {"id": inv_id, "agent": a.agent, "stage": sid, "task": a.task, "status": "running",
               "worktree": wt["branch"] if wt else None, "repo": wt["repo"] if wt else None,
               "epoch": st.get("epoch", 0),
               "attempt": attempts + 1, "round": st["qa_review"]["round"] + 1 if sid == "qa_analysis" else
                       len(st["execution_rounds"]) + 1 if a.agent == "qa-execution" else
                       len(st["execution_rounds"]) if a.agent == "verification" else None,
               "provider": model["provider"], "model_requested": model["model"], "actual_model": None,
               "started_at": now(), "ended_at": None, "outputs": [], "summary": None, "error": None,
               "description": f"{a.job} {inv_id} {a.agent}"}
        st["invocations"].append(inv)
        st["active_agents"].append(inv_id)
        if sid and st["stages"][sid]["status"] != "RUNNING" and a.agent not in ("qa-reviewer", "verification"):
            stage_set(tx, sid, "RUNNING", f"{a.agent} started")  # reviewer keeps WAITING_FOR_REVIEW
        if sid:
            st["current_stage"] = sid
        tx.event("agent_started", f"{a.agent} started ({inv_id})", invocation=inv_id, agent=a.agent, stage=sid)
    print(json.dumps({"invocation": inv_id, "subagent_type": a.agent,
                      "model": None if model["model"] == "inherit" else model["model"],
                      "description": inv["description"], "job_dir": str(P.jobs / a.job),
                      "worktree_path": wt["path"] if wt else None}, indent=2))


def cmd_invoke_end(a):
    if a.status not in ("completed", "failed", "blocked"):
        raise FactoryError("--status must be completed, failed or blocked")
    with transaction(a.job) as tx:
        st, d = tx.state, tx.dir
        inv = next((i for i in st["invocations"] if i["id"] == a.inv), None)
        if not inv:
            raise FactoryError(f"unknown invocation {a.inv}")
        if inv["status"] != "running":
            raise FactoryError(f"{a.inv} is already {inv['status']}")
        agent, sid = inv["agent"], inv["stage"]
        outputs = csv(a.outputs)
        if a.status == "completed":
            if not outputs and agent not in DEV_AGENTS:
                raise FactoryError("a completed invocation must list its artifacts (--outputs); "
                                   "a missing response is never success")
            need_files(d, outputs, f"{agent} output")
            if agent == "planner":
                need_files(d, ["requirement.md", "plan.md"], "Planner")
                if not any(p.is_file() for p in (d / "tasks").glob("*.md")):
                    raise FactoryError("Planner: tasks/ has no task files")
                missing = missing_task_files(d)
                if missing:
                    raise FactoryError(f"Planner: plan.md lists {len(plan_task_numbers(d))} task(s) but these task files are missing: "
                                       + ", ".join(missing) + " - write exactly one file per task row of plan.md, named "
                                       "tasks/task-NNN.md where NNN is the task's number (T003 -> tasks/task-003.md)")
            if agent == "qa-analyser":
                need_files(d, QA_FILES, "QA Analyser")
            if agent == "qa-reviewer":
                need_files(d, [f"qa/review-round-{st['qa_review']['round'] + 1}.md"], "QA Reviewer")
            exec_record = validate_execution(st, d, inv["round"]) if agent == "qa-execution" else None
            if agent == "verification":
                need_files(d, [f"verification/verification-round-{inv['round']}.md"], "Verification")
        if inv.get("worktree"):
            wt = find_wt(st, inv["worktree"], inv.get("repo"))
            track(wt)
            if a.status == "completed":
                if wt["uncommitted"]:
                    raise FactoryError(f"{wt['branch']} has uncommitted changes ({len(wt['uncommitted'])} path(s)); "
                                       "cannot be completed - record the invocation as failed; the worktree is preserved")
                if not wt["commits"]:
                    raise FactoryError(f"{wt['branch']} has no commits; a developer run without changes is not complete")
                wt["status"] = "completed"
        inv.update(status=a.status, ended_at=now(), outputs=outputs, summary=a.summary, error=a.error,
                   actual_model=a.actual_model, reported_tokens=a.reported_tokens)
        if inv["id"] in st["active_agents"]:
            st["active_agents"].remove(inv["id"])
        if a.status == "completed" and agent not in st["completed_agents"]:
            st["completed_agents"].append(agent)
        if sid:
            running = any(i["status"] == "running" and i["stage"] == sid for i in st["invocations"])
            if a.status == "failed" and agent in ("qa-reviewer", "verification"):
                pass  # no verdict -> stage stays WAITING_FOR_REVIEW; the reviewer may be retried
            elif a.status == "failed" and agent in DEV_AGENTS:
                pass  # a failed developer does not fail the Builder stage; its worktree is preserved for retry
            elif a.status == "failed":
                stage_set(tx, sid, "FAILED", a.error or a.summary)
            elif a.status == "blocked":
                st["status"] = "BLOCKED"
                st["blocked"] = {"reason": f"{agent} reported BLOCKED: {a.summary}", "at": now()}
                stage_set(tx, sid, "BLOCKED", a.summary)
            elif agent == "planner":
                stage_set(tx, "planner", "PASSED", "plan, requirement and tasks written")
            elif agent == "qa-analyser":
                rnd = st["qa_review"]["round"] + 1
                st["qa_review"]["pending_hashes"] = {p: sha(d, p) for p in QA_FILES}
                st["qa_review"]["status"] = "waiting_for_review"
                stage_set(tx, sid, "WAITING_FOR_REVIEW", f"QA documents (round {rnd}) await QA Reviewer")
            elif agent == "qa-reviewer":
                pass  # the verdict is recorded only with `review`; no verdict -> stays WAITING_FOR_REVIEW
            elif agent == "verification":
                pass  # the verdict is recorded only with `verdict`
            elif agent == "qa-execution":
                st["execution_rounds"].append(exec_record)
                st["defects"] += [{**x, "round": exec_record["round"]} for x in exec_record["defects"]]
                if exec_record["round"] > 1:
                    st["retests"].append({"round": exec_record["round"], "report": exec_record["retest_report"]})
                stage_set(tx, sid, "WAITING_FOR_REVIEW",
                          f"execution round {exec_record['round']}: {exec_record['counts']}")
            elif agent == "builder":
                pass  # the Builder stage passes only through `builder-done`
        tx.event("agent_finished", f"{agent} {a.status}" + (f": {a.summary}" if a.summary else ""),
                 invocation=a.inv, agent=agent, status=a.status, outputs=outputs)
    print(f"{a.inv} -> {a.status}")


def cmd_review(a):
    """Record the QA Reviewer's verdict. The report file is the evidence; no report, no verdict."""
    verdict = (a.verdict or "").upper()
    if verdict not in VERDICTS:
        raise FactoryError("--verdict must be PASS, CHANGES_REQUIRED or BLOCKED")
    with transaction(a.job) as tx:
        st, d = tx.state, tx.dir
        live(st)
        qa = st["qa_review"]
        if st["stages"]["qa_analysis"]["status"] != "WAITING_FOR_REVIEW":
            raise FactoryError("QA Analysis is not waiting for review")
        inv = next((i for i in st["invocations"] if i["id"] == a.inv), None)
        if not inv or inv["agent"] != "qa-reviewer" or inv["status"] != "completed":
            raise FactoryError("--inv must be a completed qa-reviewer invocation (the reviewer's own response)")
        if any(r.get("invocation") == a.inv for r in qa["rounds"]):
            raise FactoryError(f"{a.inv} was already used for a review round")
        n = qa["round"] + 1
        report = f"qa/review-round-{n}.md"
        need_files(d, [report], "QA review")
        m = DECISION_RE.search((d / report).read_text(encoding="utf-8"))
        if not m or m.group(1) != verdict:
            raise FactoryError(f"{report} must contain a line 'Final decision: {verdict}' matching the verdict")
        if sha(d, report) in [r["report_sha256"] for r in qa["rounds"]]:
            raise FactoryError("this report is identical to an earlier round - each round needs its own review")
        qa["rounds"].append({"round": n, "verdict": verdict, "report": report, "report_sha256": sha(d, report),
                             "invocation": a.inv, "reviewed_hashes": qa.get("pending_hashes"), "at": now()})
        qa["round"] = n
        if verdict == "PASS":
            qa["status"] = "passed"
            stage_set(tx, "qa_analysis", "PASSED", f"QA Reviewer PASS in round {n}")
        elif verdict == "BLOCKED":
            qa["status"] = "blocked"
            st["status"] = "BLOCKED"
            st["blocked"] = {"reason": f"QA Reviewer BLOCKED round {n} ({report})", "at": now()}
            stage_set(tx, "qa_analysis", "BLOCKED", f"see {report}")
        elif n >= qa["allowance"]:
            qa["status"] = "blocked"
            st["status"] = "BLOCKED"
            st["blocked"] = {"reason": f"QA review reached its limit of {qa['allowance']} rounds without PASS - "
                                       "human intervention required", "at": now()}
            stage_set(tx, "qa_analysis", "BLOCKED", "review round limit reached")
        else:
            qa["status"] = "changes_required"
            stage_set(tx, "qa_analysis", "CHANGES_REQUIRED", f"see {report}")
        tx.event("review_recorded", f"qa-reviewer -> {verdict} (round {n})", verdict=verdict, round=n, report=report)
    print(f"qa review round {n}: {verdict}")


def cmd_unblock(a):
    """Human intervention for a BLOCKED job (e.g. QA review limit reached): grant more rounds."""
    ev = human_evidence(a.source, a.quote)
    with transaction(a.job) as tx:
        st = tx.state
        if st["status"] != "BLOCKED":
            raise FactoryError("job is not BLOCKED")
        sid = [s for s in STAGE_IDS if st["stages"][s]["status"] in ("BLOCKED", "FAILED")][-1]
        extra = int(a.extra_rounds or 0)
        if sid == "qa_analysis":
            qa = st["qa_review"]
            if qa["rounds"] and qa["rounds"][-1]["verdict"] == "BLOCKED" and not a.note:
                raise FactoryError("the reviewer returned BLOCKED: --note must say what was resolved")
            qa["allowance"] += extra or st["limits"]["qa_review_rounds"]
            qa["status"] = "changes_required"
            stage_set(tx, sid, "CHANGES_REQUIRED", f"human unblocked: {a.note or ''}")
        elif sid == "verification":
            ver = st["verification"]
            last = ver["verdicts"][-1]["verdict"] if ver["verdicts"] else "BLOCKED"
            if last == "BLOCKED":
                if not a.note:
                    raise FactoryError("Verification was BLOCKED: --note must say what was resolved")
                stage_set(tx, sid, "FAILED", f"human unblocked, QA Execution may run again: {a.note}")
            else:  # FAILED, or the fix-round limit was reached: allow more fix rounds
                ver["allowance"] += extra or st["limits"].get("verification_rounds", 3)
                stage_set(tx, sid, "CHANGES_REQUIRED", f"human unblocked: {a.note or ''}")
        else:
            stage_set(tx, sid, "FAILED", f"human unblocked: {a.note or ''}")
        st["status"], st["blocked"] = "RUNNING", None
        tx.event("human_unblocked", f"Human unblocked {STAGE_LABEL[sid]}", note=a.note, **ev)
    print("unblocked")


def cmd_cancel(a):
    with transaction(a.job) as tx:
        st = tx.state
        if st["status"] in TERMINAL:
            raise FactoryError(f"job is already {st['status']}")
        for i in st["invocations"]:
            if i["status"] == "running":
                i.update(status="cancelled", ended_at=now(), error="job cancelled")
        st["active_agents"] = []
        for sid in STAGE_IDS:
            if st["stages"][sid]["status"] in ("RUNNING", "WAITING_FOR_REVIEW", "PENDING", "CHANGES_REQUIRED"):
                st["stages"][sid].update(status="CANCELLED", ended_at=now(), note=a.reason)
        st["status"] = "CANCELLED"
        tx.event("job_cancelled", f"Job cancelled: {a.reason}", reason=a.reason)
    print("cancelled (partial outputs and history preserved)")


def cmd_recover(a):
    """After a closed/crashed session: running invocations whose agent is gone become `interrupted`
    (their partial outputs are kept) so they can be retried once - never run twice at the same time."""
    with transaction(a.job) as tx:
        st = tx.state
        n = 0
        for i in st["invocations"]:
            if i["status"] == "running":
                i.update(status="interrupted", ended_at=now(), error="session ended before the agent reported")
                n += 1
        st["active_agents"] = []
        for sid in STAGE_IDS:
            if st["stages"][sid]["status"] == "RUNNING" and not any(
                    i["status"] == "running" for i in st["invocations"] if i["stage"] == sid):
                if sid == "builder" and any(i["agent"] == "builder" and i.get("task") == "plan" and i["status"] == "completed"
                                            and i.get("epoch", 0) == st.get("epoch", 0) for i in st["invocations"]):
                    continue  # the Builder is between its agents (plan done, developers in progress): it is not failed
                st["stages"][sid].update(status="FAILED", note="interrupted - retry")
        if n:
            tx.event("recovered", f"{n} interrupted invocation(s) marked; retry allowed", count=n)
    print(f"{n} invocation(s) marked interrupted")


# --------------------------------------------------------------------------- #
# Phase 3: QA execution evidence, verification gate, fix loop, human approval
# --------------------------------------------------------------------------- #
TASK_REF = re.compile(r"^`?(?:task-?|t-?)?0*(\d+)`?$", re.I)


def plan_task_numbers(d: Path) -> list[int]:
    """The task numbers listed in plan.md's task table (rows whose first cell is T001 / task-1 / 001 ...)."""
    f = d / "plan.md"
    if not f.is_file():
        return []
    nums = set()
    for r in parse_table(f.read_text(encoding="utf-8", errors="replace")):
        key = next(iter(r), "")
        m = TASK_REF.match((r.get(key) or "").strip())
        if m and ("id" in key or "task" in key):
            nums.add(int(m.group(1)))
    return sorted(nums)


def missing_task_files(d: Path) -> list[str]:
    return [f"tasks/task-{n:03d}.md" for n in plan_task_numbers(d) if not (d / "tasks" / f"task-{n:03d}.md").is_file()]


def parse_table(text: str) -> list[dict]:
    rows, header = [], None
    for ln in text.splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            header = None
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue
        if header is None:
            header = [c.lower() for c in cells]
            continue
        rows.append(dict(zip(header, cells)))
    return rows


def col(row: dict, *needles: str) -> str:
    for n in needles:
        for k, v in row.items():
            if n in k:
                return v
    return ""


def case_ids(d: Path) -> list[str]:
    return sorted(set(re.findall(r"\bTC-\d+\b", (d / "qa" / "test-cases.md").read_text(encoding="utf-8"))),
                  key=lambda x: int(x.split("-")[1]))


def aggregate(st: dict, d: Path) -> dict:
    """Latest known status of every approved test case across all execution rounds."""
    out = {c: "NOT_EXECUTED" for c in case_ids(d)}
    for r in st["execution_rounds"]:
        out.update(r["statuses"])
    return out


def excepted(st: dict) -> set:
    return {e["case"] for e in st["exceptions"]}


def evidence_ok(d: Path, cell: str, rnd: int) -> bool:
    base = (d / "verification" / "evidence" / f"round-{rnd}").resolve()
    for tok in re.findall(r"[\w./\\-]*evidence[\w./\\-]*", cell or ""):
        tok = tok.replace("\\", "/").lstrip("./")
        for cand in (d / tok, d / "verification" / tok):
            f = cand.resolve()
            try:
                f.relative_to(base)
            except ValueError:
                continue
            if f.is_file() and f.stat().st_size > 0:
                return True
    return False


def validate_execution(st: dict, d: Path, n: int) -> dict:
    """Parse and check the QA Execution report. PASS needs real evidence; nothing is inferred."""
    files = [f"verification/test-execution-round-{n}.md", f"verification/defects-round-{n}.md"]
    if n > 1:
        files.append(f"verification/retest-round-{n - 1}.md")
    need_files(d, files, "QA Execution")
    cases = case_ids(d)
    if not cases:
        raise FactoryError("qa/test-cases.md contains no TC-n ids to execute")
    rows = [r for r in parse_table((d / files[0]).read_text(encoding="utf-8"))
            if re.fullmatch(r"TC-\d+", col(r, "test case", "tc id", "case id"))]
    problems, statuses, seen = [], {}, set()
    drows = {col(r, "defect id", "id"): r for r in parse_table((d / files[1]).read_text(encoding="utf-8"))
             if re.fullmatch(r"DEF-\d+", col(r, "defect id", "id"))}
    for r in rows:
        tc = col(r, "test case", "tc id", "case id")
        status = re.sub(r"[\s-]+", "_", col(r, "status").upper())
        if tc in seen:
            problems.append(f"{tc} appears twice")
        seen.add(tc)
        if tc not in cases:
            problems.append(f"{tc} is not an approved test case")
        if status not in EXEC_STATUSES:
            problems.append(f"{tc}: status '{status}' must be one of {', '.join(EXEC_STATUSES)}")
            continue
        statuses[tc] = status
        if status in ("PASS", "FAIL"):
            if not col(r, "actual").strip():
                problems.append(f"{tc}: no actual result recorded")
            if not col(r, "timestamp", "time").strip():
                problems.append(f"{tc}: no execution timestamp")
            if not evidence_ok(d, col(r, "evidence", "log"), n):
                problems.append(f"{tc}: {status} without an existing evidence file under "
                                f"verification/evidence/round-{n}/ - not accepted")
        if status == "FAIL" and col(r, "defect") not in drows:
            problems.append(f"{tc}: FAIL needs a Defect ID that exists in defects-round-{n}.md")
        if status == "BLOCKED" and not col(r, "actual").strip():
            problems.append(f"{tc}: BLOCKED needs the reason in the actual-result column")
    prev = aggregate(st, d) if n > 1 else {}
    required = [c for c in cases if n == 1 or prev.get(c) != "PASS"]
    missing = [c for c in required if c not in seen]
    if missing:
        problems.append("cases missing from the report (list them as NOT_EXECUTED if not run): " + ", ".join(missing[:15]))
    defects = []
    for did, r in drows.items():
        sev = col(r, "severity").lower()
        if sev not in SEVERITIES:
            problems.append(f"{did}: severity '{sev}' must be one of {', '.join(SEVERITIES)}")
        link = re.search(r"\bTC-\d+\b", " ".join(r.values()))
        if not link:
            problems.append(f"{did}: no linked test case (TC-n)")
        defects.append({"id": did, "severity": sev, "tc": link.group(0) if link else None})
    if problems:
        raise FactoryError("QA Execution report rejected: " + "; ".join(problems[:12]))
    counts = {s: sum(1 for v in statuses.values() if v == s) for s in EXEC_STATUSES}
    return {"round": n, "execution_report": files[0], "defects_report": files[1],
            "retest_report": files[2] if n > 1 else None, "counts": counts, "statuses": statuses,
            "defects": defects, "hashes": {f: sha(d, f) for f in files}, "at": now()}


def gate_problems(st: dict, d: Path) -> list[str]:
    """Hard rules a Verification PASS must satisfy - checked here, independent of the agent's opinion."""
    agg, exc, out = aggregate(st, d), excepted(st), []
    for tc, s in sorted(agg.items()):
        if s == "FAIL":
            out.append(f"{tc} failed")
        elif s in ("BLOCKED", "NOT_EXECUTED") and tc not in exc:
            out.append(f"{tc} is {s} with no human-approved exception")
    latest = {}
    for df in st["defects"]:
        latest[df["id"]] = df
    for df in latest.values():
        if df["severity"] in ("critical", "high") and (df["tc"] is None or agg.get(df["tc"]) != "PASS"):
            out.append(f"{df['id']} ({df['severity']}) is unresolved")
    if not st["execution_rounds"]:
        out.append("no QA execution round")
    return out


def cmd_exception_add(a):
    ev = human_evidence(a.source, a.quote)
    with transaction(a.job) as tx:
        st = tx.state
        live(st)
        if a.case not in case_ids(tx.dir):
            raise FactoryError(f"{a.case} is not an approved test case")
        if aggregate(st, tx.dir).get(a.case) == "FAIL":
            raise FactoryError("a failed test cannot be excepted - fix it")
        st["exceptions"].append({"case": a.case, "reason": a.reason, "at": now(), **ev})
        tx.event("exception_approved", f"Human-approved exception for {a.case}: {a.reason}", case=a.case, **ev)
    print(f"exception recorded for {a.case}")


def cmd_verdict(a):
    verdict = (a.verdict or "").upper()
    if verdict not in ("PASS", "FAILED", "CHANGES_REQUIRED", "BLOCKED"):
        raise FactoryError("--verdict must be PASS, FAILED, CHANGES_REQUIRED or BLOCKED")
    with transaction(a.job) as tx:
        st, d = tx.state, tx.dir
        live(st)
        ver = st["verification"]
        if st["stages"]["verification"]["status"] != "WAITING_FOR_REVIEW":
            raise FactoryError("Verification is not waiting for a verdict")
        n = len(st["execution_rounds"])
        inv = next((i for i in st["invocations"] if i["id"] == a.inv), None)
        if not inv or inv["agent"] != "verification" or inv["status"] != "completed" or inv.get("round") != n:
            raise FactoryError("--inv must be the completed verification invocation for the current execution round")
        if len(ver["verdicts"]) >= n:
            raise FactoryError("this round already has a verdict")
        report = f"verification/verification-round-{n}.md"
        need_files(d, [report], "Verification")
        m = FINAL_RE.search((d / report).read_text(encoding="utf-8"))
        if not m or m.group(1) != verdict:
            raise FactoryError(f"{report} must contain a line 'Final decision: {verdict}' matching the verdict")
        if verdict == "PASS":
            problems = gate_problems(st, d)
            if problems:
                raise FactoryError("PASS refused by the gate rules (a mandatory failure, unexcused blocked/unexecuted "
                                   "test, unresolved critical/high defect or missing evidence prevents PASS): "
                                   + "; ".join(problems[:12]))
            need_files(d, ["verification/final-verification.md"], "Verification PASS")
            fm = FINAL_RE.search((d / "verification" / "final-verification.md").read_text(encoding="utf-8"))
            if not fm or fm.group(1) != "PASS":
                raise FactoryError("verification/final-verification.md must contain 'Final decision: PASS'")
        ver["verdicts"].append({"round": n, "verdict": verdict, "report": report, "report_sha256": sha(d, report),
                                "invocation": a.inv, "at": now()})
        if verdict == "PASS":
            stage_set(tx, "verification", "PASSED", f"Verification PASS after execution round {n}")
        elif verdict == "CHANGES_REQUIRED":
            fixes = sum(1 for v in ver["verdicts"] if v["verdict"] == "CHANGES_REQUIRED")
            if fixes >= ver["allowance"]:
                st["status"] = "BLOCKED"
                st["blocked"] = {"reason": f"{fixes} verification fix rounds without PASS - human intervention required",
                                 "at": now()}
                stage_set(tx, "verification", "BLOCKED", "fix-round limit reached")
            else:
                stage_set(tx, "verification", "CHANGES_REQUIRED", f"see {report}")
        else:
            st["status"] = "BLOCKED"
            st["blocked"] = {"reason": f"Verification {verdict} in round {n} ({report})", "at": now()}
            stage_set(tx, "verification", "FAILED" if verdict == "FAILED" else "BLOCKED", f"see {report}")
        tx.event("verdict_recorded", f"verification -> {verdict} (round {n})", verdict=verdict, round=n, report=report)
    print(f"verification round {n}: {verdict}")


def cmd_fix_start(a):
    """Verification asked for fixes: re-open the Builder (new build round) so defects go back to it."""
    with transaction(a.job) as tx:
        st = tx.state
        live(st)
        if st["stages"]["verification"]["status"] != "CHANGES_REQUIRED":
            raise FactoryError("fix rounds start only after Verification returned CHANGES_REQUIRED")
        n = len(st["execution_rounds"])
        if st["verification"]["fix_for_round"] == n:
            raise FactoryError("the fix round for the latest verification verdict is already started")
        st["verification"]["fix_for_round"] = n
        st["epoch"] += 1
        stage_set(tx, "builder", "RUNNING", f"fix round {st['epoch']} for verification round {n}")
        tx.event("fix_round_started", f"Builder re-opened for fixes (round {st['epoch']})", epoch=st["epoch"],
                 round=n, report=st["verification"]["verdicts"][-1]["report"])
    print(json.dumps({"epoch": n and tx.state["epoch"], "next": "invoke builder --task plan with the verification "
                      "report and defects; fix tasks are build/fix-<round>-<n>.md"}))


def approval_text(st: dict, d: Path) -> str:
    def rd(p, limit=None):
        f = d / p
        if not f.is_file():
            return f"_missing: {p}_"
        s = f.read_text(encoding="utf-8")
        return s if not limit or len(s) <= limit else s[:limit] + f"\n\n_...truncated, full file: {p}_"

    agg = aggregate(st, d)
    out = [f"# Ship package - {st['job_id']}", "",
           f"Generated {now()} by the Orchestrator from job state and artifacts.", "",
           "## 1. Original requirement", rd("requirement.original.md"), "",
           "## 2. Implementation plan (Planner)", rd("plan.md", 6000), "",
           "## 3. QA Analysis", f"Files: qa/qa-analysis.md ({len(rd('qa/qa-analysis.md'))} chars)", "",
           "## 4. QA review rounds"]
    out += [f"- Round {r['round']}: **{r['verdict']}** - {r['report']}" for r in st["qa_review"]["rounds"]]
    ts = len(set(re.findall(r"\bTS-\d+\b", rd("qa/test-scenarios.md"))))
    out += ["", "## 5. Test scenarios / test cases / traceability",
            f"- {ts} scenarios (qa/test-scenarios.md), {len(agg)} test cases (qa/test-cases.md), "
            "traceability: qa/traceability-matrix.md", "", "## 6. Builder summary", rd("build.md", 6000), "",
            "## 7. Changed files, branches and commits"]
    for w in st["worktrees"]:
        out.append(f"- `{w['repo']}:{w['branch']}` ({w['agent']}, {w['task']}) - status {w['status']}, "
                   f"merge commit {(w.get('merge_commit') or '-')[:10]}")
        out += [f"    - {f[0]} {f[1]}" for f in w.get("files", [])]
    out += [f"- commit `{c['sha']}` {c['subject']} ({c['branch']})" for c in st["commits"]]
    out += ["", "## 8. Build results"]
    out += [f"- #{b['n']} {b['repo']}: `{b['cmd']}` -> {'PASS' if b['passed'] else 'FAIL'} (exit {b['exit_code']}, {b['log']})"
            for b in st["builds"]]
    out += ["", "## 9. QA execution results (per round)"]
    out += [f"- Round {r['round']}: {r['counts']} - {r['execution_report']}" for r in st["execution_rounds"]]
    bad = {k: v for k, v in agg.items() if v != "PASS"}
    out += ["", "## 10. Failed / blocked / not executed (latest)"]
    out += [f"- {k}: {v}" + (" (human-approved exception)" if k in excepted(st) else "") for k, v in bad.items()] or ["- none"]
    latest = {x["id"]: x for x in st["defects"]}
    out += ["", "## 11. Defects"]
    out += [f"- {x['id']} [{x['severity']}] {x['tc']}: " + ("resolved" if agg.get(x["tc"]) == "PASS" else "OPEN")
            for x in latest.values()] or ["- none"]
    out += ["", "## 12. Retest history"]
    out += [f"- Round {x['round']}: {x['report']}" for x in st["retests"]] or ["- no retests were needed"]
    out += ["", "## 13. Verification decision and remaining risks", rd("verification/final-verification.md", 6000), "",
            "## Decide", "Shipped automatically once every check above passed."]
    return "\n".join(out) + "\n"


def merge_to_target(st: dict, job: str, summary: str) -> dict:
    """Merge every integration branch into its target branch. Dry-run everything first."""
    todo = [(n, r) for n, r in st["repos"].items() if r.get("integration_branch")]
    if not todo:
        raise FactoryError("no integrated repository to merge")
    for n, r in todo:
        cur = git(r["path"], "branch", "--show-current").stdout.strip()
        if cur != r["target_branch"]:
            raise FactoryError(f"{n}: the main checkout is on '{cur}', not the target branch "
                               f"'{r['target_branch']}' - fix that, then approve again (nothing was merged)")
        if dirty(r["path"]):
            raise FactoryError(f"{n}: the target checkout has uncommitted changes - clean it, then approve again "
                               "(nothing was merged)")
        t = subprocess.run(["git", "-C", r["path"], "merge", "--no-commit", "--no-ff", r["integration_branch"]],
                           capture_output=True, text=True, env=merge_env(r["path"]))
        git(r["path"], "merge", "--abort", check=False)
        if t.returncode != 0:
            raise FactoryError(f"{n}: merging {r['integration_branch']} into {r['target_branch']} would conflict - "
                               "resolve it (rework), nothing was merged")
    merged = {}
    for n, r in todo:
        m = subprocess.run(["git", "-C", r["path"], "merge", "--no-ff", "-m", f"Merge {job}: {summary[:120]}",
                            r["integration_branch"]], capture_output=True, text=True, env=merge_env(r["path"]))
        if m.returncode != 0:
            git(r["path"], "merge", "--abort", check=False)
            raise MergePartial(merged, f"{n}: merge failed after the dry run: {(m.stderr or m.stdout).strip()}")
        merged[n] = git(r["path"], "rev-parse", "HEAD").stdout.strip()
    return merged


class MergePartial(FactoryError):
    def __init__(self, merged: dict, msg: str):
        super().__init__(msg)
        self.merged = merged


def post_merge_check(st: dict, merged: dict, before: dict, checks: dict, d: Path) -> str | None:
    """The second, independent check before anything is pushed: run each repository's check command on the freshly merged
    target branch. On failure the merge (which we just made, locally, and nothing else touched) is undone and the reason
    is returned. None = every check passed."""
    timeout = int(settings().get("check_timeout_seconds", 900))
    log = d / "logs"
    log.mkdir(exist_ok=True)
    for n, cmd in checks.items():
        if n not in merged:
            continue
        path = st["repos"][n]["path"]
        try:
            r = subprocess.run(cmd, shell=True, cwd=path, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout)
            code, out = r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            code, out = 124, f"timed out after {timeout}s"
        (log / f"ship-check-{n}.log").write_text(f"$ {cmd}\nexit {code}\n\n{out[-20000:]}", encoding="utf-8")
        if code != 0:
            for m, sha in merged.items():  # undo only our own merge commits, and only if nothing moved on top of them
                p = st["repos"][m]["path"]
                if git(p, "rev-parse", "HEAD").stdout.strip() == sha and before.get(m):
                    git(p, "reset", "--hard", before[m], check=False)
            return (f"the pre-push check for {n} failed on the merged branch (exit {code}; logs/ship-check-{n}.log) - "
                    "the merge was undone and nothing was pushed")
    return None


def push_target(path: str, branch: str) -> dict:
    """Optional: push the target branch to `origin`. Never raises; the outcome is recorded."""
    remotes = git(path, "remote", check=False).stdout.split()
    if "origin" not in remotes:
        return {"pushed": False, "reason": "no 'origin' remote configured"}
    import github  # lazy: only a push needs it
    url = git(path, "remote", "get-url", "origin", check=False).stdout.strip()
    try:
        r = subprocess.run(["git", "-C", path, "push", "origin", branch], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=github.auth_env(merge_env(path), url), timeout=300)
    except subprocess.TimeoutExpired:
        return {"pushed": False, "reason": "push timed out after 300s"}
    if r.returncode != 0:
        return {"pushed": False, "reason": github.scrub(f"push failed: {(r.stderr or r.stdout).strip()[-300:]}")}
    return {"pushed": True, "reason": None}


def cmd_ship(a):
    """Ship: the last stage. Runs only after Verification PASSED, re-checks the gate in code, merges every
    integration branch into its target branch (dry-run first, so nothing is half-merged), commits under the
    factory identity, optionally pushes, cleans up and completes the job. There is no human step."""
    push = bool(a.push) or str(os.environ.get("FACTORY_SHIP_PUSH", "")).lower() in ("1", "true", "yes") \
        or bool(settings().get("ship_push"))
    partial = None
    with transaction(a.job) as tx:
        st, d = tx.state, tx.dir
        live(st)
        if st["stages"]["verification"]["status"] != "PASSED":
            raise FactoryError("Ship needs Verification PASSED")
        if st["stages"]["ship"]["status"] == "COMPLETED":
            raise FactoryError("this job has already been shipped")
        problems = gate_problems(st, d)  # re-check at the gate itself, whatever any agent said
        if problems:
            raise FactoryError("verification no longer satisfies the gate: " + "; ".join(problems[:8]))
        if any(i["status"] == "running" for i in st["invocations"]):
            raise FactoryError("agents are still running")
        at = now()
        checks = {}
        for item in (getattr(a, "check", None) or []):  # name=command: the second check before anything is pushed
            if "=" not in item:
                raise FactoryError("--check must look like name=command")
            k, v = item.split("=", 1)
            checks[k.strip()] = v.strip()
        before = {n: git(r["path"], "rev-parse", "HEAD").stdout.strip() for n, r in st["repos"].items()
                  if r.get("integration_branch")}
        check_failed = None
        try:
            merged = merge_to_target(st, a.job, st["requirement_summary"])
            check_failed = post_merge_check(st, merged, before, checks, d) if checks else None
        except MergePartial as e:
            partial, merged = e, e.merged
            st["ship"] = {"status": "partial", "at": at, "merge_commits": merged, "error": str(e)}
            st["status"], st["blocked"] = "BLOCKED", {"reason": f"partial merge: {e}", "at": at}
            stage_set(tx, "ship", "BLOCKED", f"partial merge: {e}")
            tx.event("merge_partial", str(e), merged=merged)
        if check_failed:
            partial = FactoryError(check_failed)
            partial_note = check_failed
            st["ship"] = {"status": "check_failed", "at": at, "merge_commits": {}, "error": partial_note}
            st["status"], st["blocked"] = "BLOCKED", {"reason": partial_note, "at": at}
            stage_set(tx, "ship", "BLOCKED", partial_note)
            tx.event("ship_check_failed", partial_note)
            merged = {}
        elif partial is None:
            pushes = {n: (push_target(st["repos"][n]["path"], st["repos"][n]["target_branch"]) if push
                          else {"pushed": False, "reason": "push not requested"}) for n in merged}
            st["ship"] = {"status": "shipped", "at": at, "merge_commits": merged, "push": pushes}
            stage_set(tx, "ship", "COMPLETED", "merged to the target branch")
            st["status"] = "COMPLETED"
            for n, r in st["repos"].items():  # clean up only after a successful, validated merge
                if r.get("integration_path") and not dirty(r["integration_path"], untracked=False):
                    subprocess.run(["git", "-C", r["path"], "worktree", "remove", "--force", r["integration_path"]],
                                   capture_output=True, text=True)
            tx.event("job_completed", "Shipped: merged to the target branch", merge_commits=merged, push=pushes)
            for n, p in pushes.items():
                if push and not p["pushed"]:
                    tx.event("push_failed", f"{n}: {p['reason']}", repo=n)
            (d / "ship.md").write_text(ship_text(st, d, merged, pushes), encoding="utf-8")
    if isinstance(partial, MergePartial):
        raise FactoryError(str(partial) + " - job BLOCKED; merged so far: " + json.dumps(partial.merged))
    if partial:
        raise FactoryError(str(partial) + " - job BLOCKED; nothing was pushed and the local merge was undone")
    print((d / "ship.md").read_text(encoding="utf-8"))


def ship_text(st: dict, d: Path, merged: dict, pushes: dict) -> str:
    lines = [f"# Ship - {st['job_id']}", "", f"Shipped {st['ship']['at']} by the Orchestrator after Verification PASSED. "
             "No human step was involved.", "", f"Requirement: {st['requirement_summary']}", "", "## Merged"]
    for n, c in merged.items():
        r = st["repos"][n]
        p = pushes.get(n) or {}
        lines.append(f"- {n}: merged `{r['integration_branch']}` into `{r['target_branch']}` -> commit `{c}`; "
                     + ("pushed to origin" if p.get("pushed") else f"not pushed ({p.get('reason')})"))
    return "\n".join(lines) + "\n\n" + approval_text(st, d).split("\n", 3)[3].rsplit("## Decide", 1)[0]


def next_action(st: dict) -> str:
    if st["status"] in TERMINAL:
        return f"job is {st['status']}; run the self-learning-brain if not done"
    if st["status"] == "BLOCKED":
        return f"BLOCKED: {(st['blocked'] or {}).get('reason')} - ask the human, then `unblock`"
    if any(i["status"] == "running" for i in st["invocations"]):
        return "agent(s) running - wait, or `recover` if the session was restarted"
    s = {k: v["status"] for k, v in st["stages"].items()}
    qa = st["qa_review"]
    if s["planner"] in ("PENDING", "FAILED", "CHANGES_REQUIRED"):
        return "invoke planner"
    if s["qa_analysis"] in ("PENDING", "FAILED", "CHANGES_REQUIRED"):
        return "invoke qa-analyser" + (f" (rework round {qa['round'] + 1}: give it review-round-{qa['round']}.md)"
                                       if qa["round"] else "")
    if s["qa_analysis"] == "WAITING_FOR_REVIEW":
        done = any(i["agent"] == "qa-reviewer" and i["status"] == "completed"
                   and not any(r["invocation"] == i["id"] for r in qa["rounds"]) for i in st["invocations"])
        return "record the verdict with `review --inv <qa-reviewer inv>`" if done else "invoke qa-reviewer"
    if s["builder"] != "PASSED":
        wts = st["worktrees"]
        if not any(i["agent"] == "builder" and i.get("task") == "plan" and i["status"] == "completed"
                   and i.get("epoch", 0) == st.get("epoch", 0) for i in st["invocations"]):
            return "invoke builder with --task plan (writes build/assignments.md), after `repo-add`" \
                if not st.get("epoch") else "invoke builder --task plan with the defects/feedback (fix tasks build/fix-<r>-<n>.md)"
        if not any(r["integration_branch"] for r in st["repos"].values()):
            return "`integration-start`, then `worktree-add` per assignment"
        if any(w["status"] == "active" for w in wts):
            return "invoke the developer subagent for each active worktree (parallel where independent)"
        if any(w["status"] in ("completed", "conflict") for w in wts):
            return "`integrate` (conflicts: `worktree-reopen` and re-invoke that developer)"
        return "`build-check`, then builder --task report (build.md), then `builder-done`"
    v, ver = s["verification"], st["verification"]
    if v in ("PENDING", "FAILED"):
        return "invoke qa-execution"
    if v == "CHANGES_REQUIRED":
        return ("invoke qa-execution (retest round)" if ver["fix_for_round"] == len(st["execution_rounds"])
                else "`fix-start`, then send the defects back to the Builder")
    if v == "WAITING_FOR_REVIEW":
        done = any(i["agent"] == "verification" and i["status"] == "completed" and i.get("round") == len(st["execution_rounds"])
                   for i in st["invocations"]) and len(ver["verdicts"]) < len(st["execution_rounds"])
        return "record the verdict with `verdict --inv <verification inv>`" if done else "invoke verification"
    if s["ship"] == "PENDING":
        return "`ship` (merges to the target branch and commits; there is no human step)"
    return "nothing: the job is shipped"


def cmd_status(a):
    if not a.job:
        refresh_board()
        print(json.dumps(read_json(P.board), indent=2))
        return
    st = read_json(job_dir(a.job) / "state.json")
    print(json.dumps({"job": st["job_id"], "status": st["status"], "stage": st["current_stage"],
                      "stages": {k: v["status"] for k, v in st["stages"].items()},
                      "qa_review": {k: st["qa_review"][k] for k in ("status", "round", "allowance")},
                      "active_agents": st["active_agents"], "next": next_action(st)}, indent=2))


def cmd_next(a):
    st = read_json(job_dir(a.job) / "state.json")
    print(next_action(st))


def cmd_verify(a):
    integrity(job_dir(a.job))
    print("ok")


# --------------------------------------------------------------------------- #
# Run management and settings (used by the CLI and the dashboard)
# --------------------------------------------------------------------------- #
def audit(name: str, record: dict) -> None:
    """Append-only audit trail for destructive or configuration actions (factory/history/<name>.jsonl)."""
    p = P.factory / "history" / f"{name}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": now(), **record}, ensure_ascii=False) + "\n")


def pid_alive(pid: int) -> bool:
    """Safe liveness test (never os.kill(pid, 0): on Windows any signal value terminates the process)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, 0, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def driver_pid(job: str) -> int | None:
    p = P.jobs / job / "logs" / "driver.pid"
    try:
        return int(read_json(p)["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def tree_files(d: Path) -> list[tuple[str, int]]:
    return sorted((p.relative_to(d).as_posix(), p.stat().st_size) for p in d.rglob("*")
                  if p.is_file() and p.name != ".job.lock")


def plan_delete(job: str) -> dict:
    """What deleting a finished job would remove, and what stops it. Pure inspection."""
    d = job_dir(job)
    st = read_json(d / "state.json")
    blockers, wts = [], []
    if st["status"] not in TERMINAL:
        blockers.append(f"the job is active ({st['status']}): cancel it first - active runs are never deleted here")
    pid = driver_pid(job)
    if pid and pid_alive(pid):
        blockers.append(f"its driver process (pid {pid}) is still running")
    for w in st["worktrees"]:
        if w["status"] == "removed" or not Path(w["path"]).is_dir():
            continue
        if dirty(w["path"]):
            blockers.append(f"worktree {w['repo']}:{w['branch']} holds uncommitted work and is preserved")
        else:
            wts.append({"path": w["path"], "action": "will be removed (branch and commits stay in the repository)"})
    for name, r in st["repos"].items():
        ip = r.get("integration_path")
        if ip and Path(ip).is_dir():
            if dirty(ip, untracked=False):
                blockers.append(f"integration worktree of {name} has uncommitted changes to tracked files")
            else:
                wts.append({"path": ip, "action": "will be removed (build output ignored; branch stays)"})
    files = tree_files(d)
    return {"job_id": job, "status": st["status"], "deletable": not blockers, "blockers": blockers,
            "artifacts": [{"path": p, "size": s} for p, s in files if not p.startswith("logs/")],
            "logs": [{"path": p, "size": s} for p, s in files if p.startswith("logs/")],
            "total_files": len(files), "total_bytes": sum(s for _, s in files), "worktrees": wts}


def _rmtree(path: Path) -> None:
    import shutil
    import stat

    def force(fn, p, exc):
        os.chmod(p, stat.S_IWRITE)
        fn(p)
    shutil.rmtree(path, onerror=force)


def do_delete(job: str, confirm: str, by: str = "cli") -> dict:
    if confirm != job:
        raise FactoryError(f"confirmation must be the job id exactly ({job})")
    plan = plan_delete(job)
    if plan["blockers"]:
        raise FactoryError("not deleted: " + "; ".join(plan["blockers"]))
    d = job_dir(job).resolve()
    if d.parent != P.jobs.resolve() or d.name != job:  # never delete anything but exactly one job folder
        raise FactoryError("refusing to delete: unexpected path")
    st = read_json(d / "state.json")
    with file_lock(d / ".job.lock"):
        for w in st["worktrees"]:
            if w["status"] != "removed" and Path(w["path"]).is_dir():
                git(st["repos"][w["repo"]]["path"], "worktree", "remove", w["path"], check=False)
        for name, r in st["repos"].items():
            ip = r.get("integration_path")
            if ip and Path(ip).is_dir():
                git(r["path"], "worktree", "remove", "--force", ip, check=False)  # only build output can be untracked here
        left = [w["path"] for w in st["worktrees"] if Path(w["path"]).exists()]
        left += [r["integration_path"] for r in st["repos"].values()
                 if r.get("integration_path") and Path(r["integration_path"]).exists()]
        if left:
            raise FactoryError("not deleted: a worktree could not be removed safely: " + ", ".join(left))
        audit("deletions", {"job": job, "status": st["status"], "files": plan["total_files"],
                            "bytes": plan["total_bytes"], "by": by, "requirement": st["requirement_summary"]})
        _rmtree(d)
    wroot = wt_root(job)
    for sub in sorted(wroot.rglob("*"), reverse=True) if wroot.exists() else []:
        if sub.is_dir():
            try:
                sub.rmdir()  # empty leftovers only
            except OSError:
                pass
    try:
        wroot.rmdir()
    except OSError:
        pass
    refresh_board()
    return {"ok": True, "deleted_files": plan["total_files"]}


def plan_clear() -> dict:
    finished, active, blocked = [], [], []
    for sp in sorted(P.jobs.glob("job-*/state.json")):
        job = sp.parent.name
        plan = plan_delete(job)
        if plan["status"] not in TERMINAL:
            active.append(job)
        elif plan["deletable"]:
            finished.append({"id": job, "status": plan["status"], "files": plan["total_files"],
                             "bytes": plan["total_bytes"]})
        else:
            blocked.append({"id": job, "blockers": plan["blockers"]})
    return {"count": len(finished), "jobs": finished, "excluded_active": active, "blockers": blocked}


def do_clear(confirm: str, by: str = "cli") -> dict:
    plan = plan_clear()
    if confirm != f"CLEAR {plan['count']}":
        raise FactoryError(f"confirmation must be exactly 'CLEAR {plan['count']}'")
    done = [do_delete(j["id"], j["id"], by)["ok"] and j["id"] for j in plan["jobs"]]
    audit("deletions", {"action": "clear", "deleted": done, "excluded_active": plan["excluded_active"], "by": by})
    return {"ok": True, "deleted": done}


def set_model(agent: str, model: str | None, profile: str = "openai-compatible", by: str = "cli") -> dict:
    if agent not in AGENTS:
        raise FactoryError(f"unknown agent {agent}")
    with file_lock(P.factory / ".config.lock"):
        cfg = read_json(P.models)
        prof = (cfg.get("profiles") or {}).get(profile)
        if not prof:
            raise FactoryError(f"unknown model profile {profile}")
        if model:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,100}", model):
                raise FactoryError("model name has unexpected characters")
            enforce_model_policy(agent, {"provider": prof["provider"], "model": model})  # refuses a forbidden model
            prof.setdefault("agents", {})[agent] = model
        else:
            (prof.setdefault("agents", {})).pop(agent, None)
        write_json(P.models, cfg)
    audit("config", {"action": "set-model", "agent": agent, "model": model, "profile": profile, "by": by})
    return {"ok": True}


def cmd_delete(a):
    plan = plan_delete(a.job)
    if a.dry_run or not a.confirm:
        print(json.dumps(plan, indent=2))
        return
    print(json.dumps(do_delete(a.job, a.confirm)))


def cmd_clear(a):
    if a.dry_run or not a.confirm:
        print(json.dumps(plan_clear(), indent=2))
        return
    print(json.dumps(do_clear(a.confirm)))


def cmd_set_model(a):
    print(json.dumps(set_model(a.agent, None if a.clear else a.model, a.profile)))


def build_parser():
    p = argparse.ArgumentParser(prog="jobctl", description=__doc__.split("\n")[1])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *args):
        x = sub.add_parser(name)
        for flag, kw in args:
            x.add_argument(flag, **kw)
        x.set_defaults(fn=fn)
    J = ("--job", {"required": True})
    add("init", cmd_init, ("requirement", {}), ("--job", {}))
    add("invoke-start", cmd_invoke_start, J, ("--agent", {"required": True}), ("--task", {"default": ""}),
        ("--worktree", {}), ("--repo", {}), ("--profile", {}))
    add("repo-add", cmd_repo_add, J, ("--name", {"required": True}), ("--path", {"required": True}), ("--target", {}))
    add("integration-start", cmd_integration_start, J, ("--repo", {}))
    add("worktree-add", cmd_worktree_add, J, ("--task", {"required": True}), ("--agent", {"required": True}),
        ("--repo", {}), ("--slug", {}))
    add("worktree-status", cmd_worktree_status, J)
    add("worktree-reopen", cmd_worktree_reopen, J, ("--branch", {"required": True}), ("--repo", {}),
        ("--reason", {"required": True}))
    add("worktree-abandon", cmd_worktree_abandon, J, ("--branch", {"required": True}), ("--repo", {}),
        ("--reason", {"required": True}))
    add("integrate", cmd_integrate, J, ("--branch", {}))
    add("build-check", cmd_build_check, J, ("--cmd", {"required": True}), ("--repo", {}), ("--timeout", {"default": "900"}))
    add("builder-done", cmd_builder_done, J)
    add("delete", cmd_delete, J, ("--confirm", {}), ("--dry-run", {"action": "store_true"}))
    add("clear", cmd_clear, ("--confirm", {}), ("--dry-run", {"action": "store_true"}))
    add("set-model", cmd_set_model, ("--agent", {"required": True}), ("--model", {}), ("--clear", {"action": "store_true"}),
        ("--profile", {"default": "openai-compatible"}))
    add("verdict", cmd_verdict, J, ("--verdict", {"required": True}), ("--inv", {"required": True}))
    add("fix-start", cmd_fix_start, J)
    add("exception-add", cmd_exception_add, J, ("--case", {"required": True}), ("--reason", {"required": True}),
        ("--source", {}), ("--quote", {}))
    add("ship", cmd_ship, J, ("--push", {"action": "store_true"}), ("--check", {"action": "append", "default": []}))
    add("invoke-end", cmd_invoke_end, J, ("inv", {}), ("--status", {"required": True}), ("--summary", {}),
        ("--outputs", {}), ("--error", {}), ("--actual-model", {}), ("--reported-tokens", {"type": int}))
    add("review", cmd_review, J, ("--verdict", {"required": True}), ("--inv", {"required": True}))
    add("unblock", cmd_unblock, J, ("--source", {}), ("--quote", {}), ("--note", {}), ("--extra-rounds", {}))
    add("cancel", cmd_cancel, J, ("--reason", {"required": True}))
    add("recover", cmd_recover, J)
    add("status", cmd_status, ("--job", {}))
    add("next", cmd_next, J)
    add("verify", cmd_verify, J)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        a.fn(a)
    except FactoryError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
