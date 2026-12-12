#!/usr/bin/env python3
"""
factoryctl - the Ctrl+Alt+Build Orchestrator's state engine (stdlib only).

Only the Orchestrator (the Claude Code session running the `software-factory`
skill) calls the write commands. Specialist agents never call this tool; the
guard hook (factory/tools/guard.py) blocks them if they try.

Every write command:
  1. takes a per-run lock,
  2. checks that state.json was not edited outside factoryctl (sha256 chain),
  3. validates the transition (prerequisites, human evidence, review rules, 5/5 merge rule),
  4. writes workspace/runs/<run>/state.json and appends events.jsonl.

Workflow v3 (2026-12-12): discovery -> requirements -> design + QA preparation run once per
run; then each story is executed on the human's command ("work on next story"):
task decomposition -> FE/BE development, review, 5/5 PR review -> merge + build/smoke ->
final QA of that story -> human delivery approval. Learning runs after deliveries.

Also hosts two deterministic (non-AI) capabilities: the Git Worktree Manager and the
knowledge base of the Factory Memory & Learning Agent. Runs created with earlier workflow
versions stay readable but are read-only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# --------------------------------------------------------------------------- #
# Factory vocabulary (single source of truth, also read by the dashboard)
# --------------------------------------------------------------------------- #
WORKFLOW_VERSION = 3
AGENTS = ["product-discovery", "business-analyst", "ui-ux", "product-ux-reviewer", "qa", "builder",
          "frontend-developer", "backend-developer", "frontend-reviewer", "backend-reviewer",
          "pull-request-reviewer", "learning-agent"]
DISCOVERY_SPECIALISTS = ["requirement-discovery", "user-persona-discovery", "business-rule-discovery",
                         "technical-discovery", "scope-dependency-discovery"]  # retired in v3 (archived runs only)
DEVELOPERS = {"frontend-developer": "frontend-reviewer", "backend-developer": "backend-reviewer"}
DEV_STAGE = {"frontend-developer": "frontend_development", "backend-developer": "backend_development"}
REVIEW_STAGE = {"frontend-developer": "frontend_review", "backend-developer": "backend_review"}
REPOS = ("frontend", "backend")
DEV_REPO = {"frontend-developer": "frontend", "backend-developer": "backend"}

# (id, label, phase, owner, parallel track)
STAGES = [
    ("product_discovery", "Product Discovery", "P1", "product-discovery", None),
    ("brd_preparation", "BRD Preparation", "P2", "business-analyst", None),
    ("user_stories", "User Story Creation", "P2", "business-analyst", None),
    ("uiux_design", "UI/UX Design", "P3", "ui-ux", "A"),
    ("design_review", "Product & UX Review", "P3", "product-ux-reviewer", "A"),
    ("qa_analysis", "QA Preparation", "P3", "qa", "B"),
    ("story_selection", "Next Story Selection", "P4", "orchestrator", None),
    ("task_decomposition", "Task Decomposition", "P4", "builder", None),
    ("worktree_creation", "Git Worktree Creation", "P4", "orchestrator", None),
    ("frontend_development", "Frontend Development", "P4", "frontend-developer", "FE"),
    ("backend_development", "Backend Development", "P4", "backend-developer", "BE"),
    ("frontend_review", "Frontend Review", "P4", "frontend-reviewer", "FE"),
    ("backend_review", "Backend Review", "P4", "backend-reviewer", "BE"),
    ("pr_review", "Pull Request Review (5/5)", "P4", "pull-request-reviewer", None),
    ("merge_to_main", "Merge FE + BE into Main", "P5", "orchestrator", None),
    ("integration_verification", "Build + Smoke Tests", "P5", "orchestrator", None),
    ("final_qa", "Final QA (acceptance criteria)", "P6", "qa", None),
    ("human_final_approval", "Story Delivery Approval", "P7", "human", None),
    ("knowledge_capture", "Learning & Knowledge Capture", "P8", "learning-agent", None),
]
STORY_STAGES = [s[0] for s in STAGES[6:18]]  # reset at every "work on next story"
# Earlier workflows - kept only to display archived runs.
STAGES_V2 = [
    ("product_discovery", "Product Discovery", "P1", "product-discovery", None),
    ("brd_preparation", "BRD Preparation", "P1", "business-analyst", None),
    ("user_stories", "User Story Creation", "P1", "business-analyst", None),
    ("story_selection", "Story Selection & Scope", "P2", "human", None),
    ("uiux_design", "UI/UX Design", "P3", "ui-ux", "A"),
    ("design_review", "Product & UX Review", "P3", "product-ux-reviewer", "A"),
    ("qa_analysis", "QA Analysis", "P3", "qa", "B"),
    ("task_decomposition", "Task Decomposition", "P4", "builder", None),
    ("worktree_creation", "Git Worktree Creation", "P4", "orchestrator", None),
    ("frontend_development", "Frontend Development", "P5", "frontend-developer", "FE"),
    ("backend_development", "Backend Development", "P5", "backend-developer", "BE"),
    ("frontend_review", "Frontend Review", "P6", "frontend-reviewer", "FE"),
    ("backend_review", "Backend Review", "P6", "backend-reviewer", "BE"),
    ("pr_review", "Pull Request Review", "P7", "pull-request-reviewer", None),
    ("pr_score_approval", "PR Score Approval (5/5)", "P7", "orchestrator", None),
    ("merge_to_main", "Merge into Main", "P7", "orchestrator", None),
    ("integration_verification", "Integration Verification", "P8", "orchestrator", None),
    ("final_qa", "Final QA Verification", "P9", "qa", None),
    ("human_final_approval", "Human Final Approval", "P10", "human", None),
    ("knowledge_capture", "Learning & Knowledge Capture", "P11", "learning-agent", None),
]
STAGES_V1 = [
    ("requirement_collection", "Requirement Collection", "P1", "product-manager", None),
    ("brd_preparation", "BRD Preparation", "P1", "business-analyst", None),
    ("user_stories", "User Story Creation", "P1", "business-analyst", None),
    ("uiux_design", "UI/UX Design", "P2", "ui-ux", "A"),
    ("ba_design_review", "BA Design Review", "P2", "business-analyst", "A"),
    ("po_design_review", "Product Owner Review", "P2", "product-owner", "A"),
    ("qa_analysis", "QA Analysis", "P2", "qa", "B"),
    ("human_design_approval", "Human Design Approval", "P3", "human", None),
    *[s for s in STAGES_V2 if s[0] in ("task_decomposition", "worktree_creation", "frontend_development",
                                       "backend_development", "frontend_review", "backend_review", "pr_review",
                                       "pr_score_approval", "merge_to_main", "integration_verification",
                                       "final_qa", "human_final_approval")],
]
STAGE_IDS = [s[0] for s in STAGES]
STAGE_LABEL = {s[0]: s[1] for s in STAGES_V1 + STAGES_V2 + STAGES}  # current labels win
STAGE_OWNER = {s[0]: s[3] for s in STAGES}
STAGE_STATUSES = ["not_started", "in_progress", "completed", "failed", "blocked",
                  "waiting_for_approval", "rework_required", "not_applicable"]
DONE = ("completed", "not_applicable")
REVIEW_STAGES = {"design_review", "frontend_review", "backend_review", "pr_review", "final_qa"}
NON_AGENT_STAGES = {"story_selection", "human_final_approval"}  # set by story-start / gate-decide
MANUAL_COMPLETE = ("worktree_creation",)
STORY_WORK_STAGES = ("task_decomposition", "worktree_creation", "frontend_development", "backend_development",
                     "frontend_review", "backend_review", "pr_review", "merge_to_main")

PREREQS = {
    "brd_preparation": ["product_discovery"],
    "user_stories": ["product_discovery"],
    "uiux_design": ["user_stories"],
    "qa_analysis": ["user_stories"],
    "design_review": ["uiux_design"],
    "task_decomposition": ["story_selection"],
    "worktree_creation": ["task_decomposition"],
    "frontend_development": ["task_decomposition"],
    "backend_development": ["task_decomposition"],
    "integration_verification": ["merge_to_main"],
    "final_qa": ["integration_verification"],
    "human_final_approval": ["final_qa"],
}
HUMAN_GATES = ("story_delivery",)
DECISIONS = ("approve", "reject", "changes")
PRIORITY_RANK = {"must": 0, "should": 1, "could": 2}
RUBRIC = ("requirements", "quality", "correctness", "testing", "security")
RUBRIC_LABEL = {
    "requirements": "Requirements and acceptance criteria",
    "quality": "Code quality and maintainability",
    "correctness": "Functional correctness",
    "testing": "Automated testing and evidence",
    "security": "Security and reliability",
}
RUN_DIRS = ["requirements", "discovery", "brd", "stories", "designs", "qa", "implementation", "reviews",
            "pull-requests", "reports", "learning"]
RUN_ID_RE = re.compile(r"^factory-run-\d{3,}$")
DESC_RE = re.compile(r"(factory-run-\d{3,})\s+(inv-\d{3,})")

KB_CATEGORIES = {
    "requirement_analysis": "Requirement analysis lessons",
    "business_analysis": "Business analysis patterns",
    "ui_ux": "UI/UX lessons",
    "development": "Development lessons",
    "qa_coverage": "QA and test coverage lessons",
    "code_review": "Code review lessons",
    "architecture_integration": "Architecture and integration lessons",
    "model_performance": "Model performance observations",
    "cost_optimization": "Cost optimization opportunities",
    "execution_failures": "Common execution failures",
}
KB_CONFIRM = "CLEAR KNOWLEDGE BASE"
KB_CONFIDENCE = {"high": 1.0, "medium": 0.6, "low": 0.3}
VERIFYING_DIRS = ("reviews/", "pull-requests/", "qa/execution/", "reports/integration/")
SECRET_RE = re.compile(
    r"(sk-ant-[A-Za-z0-9_\-]{10,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?i:(?:api[_-]?key|secret|password|passwd|auth[_-]?token)\s*[:=]\s*['\"]?)[^\s'\"]{8,})")
PII_RE = re.compile(r"([\w.+-]+@[\w-]+\.[\w.-]+|\+?\d[\d\s().-]{9,}\d)")
STOPWORDS = set("the a an and or of to for in on with is are be as by it this that from at into must should "
                "can will when then than not all any each its use used using have has".split())


class FactoryError(Exception):
    """A refused command. The message tells the Orchestrator what to do instead."""


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
class Paths:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.runs = self.root / "workspace" / "runs"
        self.archive = self.root / "workspace" / "archive"
        self.control = self.root / "workspace" / "control"
        self.inbox = self.control / "inbox"
        self.processed = self.control / "processed"
        self.knowledge = self.root / "workspace" / "knowledge"
        self.kb_file = self.knowledge / "lessons.json"
        self.kb_history = self.knowledge / "history.jsonl"
        self.config = self.root / "factory" / "config"
        self.models = self.config / "models.json"
        self.pricing = self.config / "pricing.json"
        self.settings = self.config / "factory.json"
        self.agents_dir = self.root / "factory" / "retired-agents" / "v3"  # v3 agent definitions (archived 2026-12-12)
        self.transcripts = Path(os.environ.get("FACTORY_TRANSCRIPTS_DIR")
                                or Path.home() / ".claude" / "projects")


P = Paths(Path(os.environ.get("FACTORY_ROOT") or Path(__file__).resolve().parents[2]))


def set_root(root) -> None:
    global P
    P = Paths(Path(root))


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_ts(ts: str | None):
    if not ts:
        return None
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def retry_io(fn, *args, attempts=25, delay=0.08):
    """Windows refuses to replace/delete a file another process (e.g. the dashboard) has open
    for a moment. Retry briefly instead of failing the Orchestrator's command."""
    for i in range(attempts):
        try:
            return fn(*args)
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    retry_io(os.replace, tmp, path)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40] or "default"


def settings() -> dict:
    s = {"retry_limit": 3, "main_branch": "main", "check_timeout_seconds": 900, "lessons_per_invocation": 5,
         "repositories": {r: {"path": None, "main_branch": "main"} for r in REPOS}}
    s.update(read_json(P.settings, {}))
    return s


def git(repo, *args, check=True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise FactoryError(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def rel(run_dir: Path, path: str) -> str:
    """Normalise an artifact path to run-relative form and make sure it exists inside the run."""
    p = Path(path)
    full = (p if p.is_absolute() else run_dir / p).resolve()
    try:
        r = full.relative_to(run_dir.resolve())
    except ValueError:
        raise FactoryError(f"artifact {path} is outside the run folder {run_dir}")
    if not full.exists():
        raise FactoryError(f"artifact {path} does not exist - an unverified output cannot be recorded")
    return r.as_posix()


@contextmanager
def file_lock(lock: Path, timeout=30):
    lock.parent.mkdir(parents=True, exist_ok=True)
    start = time.time()
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 120:  # stale lock from a crashed process
                    lock.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.time() - start > timeout:
                raise FactoryError(f"locked by another factoryctl process ({lock})")
            time.sleep(0.2)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def human_evidence(request: str | None, source: str | None, quote: str | None) -> dict:
    if request:
        return {"source": "dashboard", "request": request}
    if source == "chat" and (quote or "").strip():
        return {"source": "chat", "quote": quote}
    raise FactoryError("a human decision needs --request <dashboard request id> or --source chat --quote '...'")


# --------------------------------------------------------------------------- #
# Run state + transactions
# --------------------------------------------------------------------------- #
def run_dir(run_id: str) -> Path:
    if not RUN_ID_RE.match(run_id or ""):
        raise FactoryError(f"invalid run id {run_id!r} (expected factory-run-NNN)")
    d = P.runs / run_id
    if not (d / "state.json").exists():
        raise FactoryError(f"unknown run {run_id}")
    return d


def stage_defs(state: dict) -> list[tuple]:
    v = state.get("workflow_version", 1)
    return STAGES if v >= 3 else STAGES_V2 if v == 2 else STAGES_V1


def last_event(events: Path) -> dict | None:
    if not events.exists():
        return None
    last = None
    with events.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                last = line
    return json.loads(last) if last else None


def integrity(d: Path) -> tuple[bool, str]:
    ev = last_event(d / "events.jsonl")
    actual = sha256_file(d / "state.json")
    if not ev:
        return False, "events.jsonl is missing or empty"
    if ev.get("state_sha256") != actual:
        return False, (f"state.json sha256 {actual[:12]} does not match the last event "
                       f"(seq {ev.get('seq')}, {str(ev.get('state_sha256'))[:12]}): "
                       "state.json was changed outside factoryctl")
    return True, "ok"


class Tx:
    def __init__(self, run_id: str, state: dict, d: Path):
        self.run_id, self.state, self.dir = run_id, state, d
        self.events: list[dict] = []

    def event(self, type_: str, text: str, /, **data):
        self.events.append({"ts": now(), "type": type_, "run": self.run_id,
                            "actor": "orchestrator", "summary": text, "data": data})


def _commit(d: Path, state: dict, events: list[dict]) -> None:
    state["updated_at"] = now()
    seq = state.get("event_seq", 0)
    for e in events:
        seq += 1
        e["seq"] = seq
    state["event_seq"] = seq
    write_json(d / "state.json", state)
    digest = sha256_file(d / "state.json")
    with (d / "events.jsonl").open("a", encoding="utf-8") as f:
        for e in events:
            e["state_sha256"] = digest
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


@contextmanager
def transaction(run_id: str):
    d = run_dir(run_id)
    with file_lock(d / ".factory.lock"):
        ok, why = integrity(d)
        if not ok:
            raise FactoryError(why + ". Run `factoryctl verify` and ask the human before re-baselining.")
        state = read_json(d / "state.json")
        if state.get("workflow_version", 1) < WORKFLOW_VERSION:
            raise FactoryError(f"{run_id} was created with workflow v{state.get('workflow_version', 1)} "
                               "(before the current factory workflow) and is read-only; start a new run")
        tx = Tx(run_id, state, d)
        yield tx
        if tx.events:
            _commit(d, tx.state, tx.events)


# --------------------------------------------------------------------------- #
# Domain helpers
# --------------------------------------------------------------------------- #
def new_state(run_id, problem, project, repos, main_branch, retry_limit):
    return {
        "schema": 3,
        "workflow_version": WORKFLOW_VERSION,
        "run_id": run_id,
        "project": project,
        "problem_statement": problem,
        "status": "in_progress",
        "current_phase": "P1",
        "waiting": None,
        "created_at": now(),
        "updated_at": now(),
        "event_seq": 0,
        "settings": {"retry_limit": retry_limit},
        "design_version": 0,
        "stories": {},
        "story_order": [],
        "current_story": None,
        "stages": {sid: {"status": "not_started", "started_at": None, "ended_at": None,
                         "note": None} for sid in STAGE_IDS},
        "invocations": [],
        "loops": {},
        "approvals": {
            "design": {"status": "pending", "design_version": None, "report": None, "at": None},
            "final_qa": {"status": "pending", "story": None, "tested_commits": None, "at": None},
            "story_delivery": {"status": "not_requested", "story": None, "requested_at": None, "artifacts": [],
                               "summary": None, "history": []},
        },
        "feedback": [],
        "git": {"main_branch": main_branch, "repos": repos, "worktrees": [], "pull_requests": [], "integration": []},
        "qa": None,
        "knowledge": {"lessons_used": [], "ingested": None},
        "usage_totals": None,
    }


def stage_set(tx: Tx, sid: str, status: str, note: str | None = None, check=True):
    if sid not in STAGE_IDS:
        raise FactoryError(f"unknown stage {sid}")
    if status not in STAGE_STATUSES:
        raise FactoryError(f"unknown stage status {status}")
    st = tx.state["stages"][sid]
    if status == "in_progress" and check:
        missing = unmet(tx.state, sid)
        if missing:
            raise FactoryError(f"cannot start {STAGE_LABEL[sid]}: prerequisites not met: {', '.join(missing)}")
    prev = st["status"]
    if status == "in_progress":
        st["started_at"] = st["started_at"] or now()
        st["ended_at"] = None
    if status in ("completed", "failed", "not_applicable"):
        st["ended_at"] = now()
    if status == "not_started":
        st["started_at"] = st["ended_at"] = None
    st["status"] = status
    if note is not None:
        st["note"] = note
    tx.state["current_phase"] = current_phase(tx.state)
    if prev != status:
        story = tx.state.get("current_story")
        tx.event("stage_changed", f"{STAGE_LABEL[sid]}: {prev.replace('_', ' ')} -> {status.replace('_', ' ')}"
                 + (f" [{story}]" if story and sid in STORY_STAGES else ""),
                 stage=sid, frm=prev, to=status, note=note, story=story if sid in STORY_STAGES else None)


def design_ready_problems(state: dict) -> list[str]:
    out = [STAGE_LABEL[s] for s in ("product_discovery", "brd_preparation", "user_stories", "qa_analysis")
           if state["stages"][s]["status"] not in DONE]
    ap = state["approvals"]["design"]
    if ap["status"] != "approved" or ap["design_version"] != state["design_version"]:
        out.append("Product & UX Reviewer PASS on the current design version")
    return out


def unmet(state: dict, sid: str) -> list[str]:
    out = [STAGE_LABEL[r] for r in PREREQS.get(sid, []) if state["stages"][r]["status"] not in DONE]
    if sid in STORY_WORK_STAGES and not state.get("current_story"):
        out.append('a story in progress (the human\'s "work on next story" command)')
    if sid == "final_qa":
        out += integration_problems(state)
    if sid == "human_final_approval" and state["approvals"]["final_qa"]["status"] != "approved":
        out.append("final QA approval of the current story")
    return out


def current_phase(state: dict) -> str:
    phase = "P1"
    for sid, _, ph, _, _ in stage_defs(state):
        if sid == "knowledge_capture":
            continue
        if state["stages"].get(sid, {}).get("status") not in (None, "not_started", "not_applicable"):
            phase = ph
    return phase


def repo_info(state: dict, name: str) -> dict:
    r = state["git"]["repos"].get(name)
    if not r:
        raise FactoryError(f"unknown repository {name} (expected one of {', '.join(state['git']['repos'])})")
    return r


def repo_head(state: dict, name: str) -> str:
    r = repo_info(state, name)
    return git(r["path"], "rev-parse", r["main_branch"]).stdout.strip()


def repo_heads(state: dict) -> dict:
    return {name: repo_head(state, name) for name in state["git"]["repos"]}


def find_worktree(state: dict, branch: str, repo: str | None = None) -> dict:
    hits = [w for w in state["git"]["worktrees"] if w["branch"] == branch and (repo is None or w["repo"] == repo)]
    if not hits:
        raise FactoryError(f"no worktree recorded for branch {branch}" + (f" in {repo}" if repo else ""))
    if len(hits) > 1:
        raise FactoryError(f"branch {branch} exists in several repositories - pass --repo")
    return hits[0]


def find_pr(state: dict, pr_id: str) -> dict:
    for pr in state["git"]["pull_requests"]:
        if pr["id"] == pr_id:
            return pr
    raise FactoryError(f"unknown pull request {pr_id}")


def branch_head(state: dict, wt: dict) -> str:
    return git(repo_info(state, wt["repo"])["path"], "rev-parse", wt["branch"]).stdout.strip()


def impl_loop_id(wt: dict) -> str:
    return f"impl:{wt['repo']}:{wt['branch']}"


def resolve_impl_loop(state: dict, loop_id: str) -> tuple[str, dict]:
    """Accept impl:<repo>:<branch> or the shorthand impl:<branch> when unambiguous."""
    rest = loop_id[5:]
    repo, branch = (rest.split(":", 1) if ":" in rest else (None, rest))
    wt = find_worktree(state, branch, repo)
    return impl_loop_id(wt), wt


def plan_unmerged(state: dict) -> list[str]:
    """Branches in the current story's Builder plan that have no merged pull request yet
    (including deferred branches whose worktree does not exist yet)."""
    story = state.get("current_story")
    if not story:
        return []
    try:
        plan = read_json(P.runs / state["run_id"] / "implementation" / story / "tasks.json")
    except (FileNotFoundError, ValueError):
        return []
    merged = {(p.get("repo"), p["branch"]) for p in state["git"]["pull_requests"] if p["status"] == "merged"}
    branches = (plan.get("branches") or []) if isinstance(plan, dict) else []
    out = []
    for b in branches:
        repo = b.get("repo") or DEV_REPO.get(b.get("agent"))
        if (repo, b.get("branch")) not in merged:
            out.append(f"{repo}:{b.get('branch')}")
    return out


def integration_problems(state: dict) -> list[str]:
    g = state["git"]
    story = state.get("current_story")
    out = []
    prs = [p for p in g["pull_requests"] if p["status"] != "closed" and p.get("story") == story]
    if not prs:
        out.append(f"at least one merged pull request for {story or 'the current story'}")
    unmerged = [p["id"] for p in g["pull_requests"] if p["status"] not in ("merged", "closed")]
    if unmerged:
        out.append("merge of " + ", ".join(unmerged))
    left = plan_unmerged(state)
    if left:
        out.append("merge of the planned branches " + ", ".join(left))
    runs = [r for r in g["integration"] if r.get("story") == story]
    last = runs[-1] if runs else None
    if not last or not last["passed"]:
        out.append("a passing build + smoke run for this story")
    elif last["main_shas"] != repo_heads(state):
        out.append("a build + smoke run on the current main heads (a main branch changed since the last run)")
    return out


def loop_spec(state: dict, loop_id: str) -> dict:
    if loop_id == "design":
        return dict(reviewer="product-ux-reviewer", author="ui-ux", review_stage="design_review",
                    author_stage="uiux_design")
    if loop_id.startswith("impl:"):
        _, wt = resolve_impl_loop(state, loop_id)
        author = wt["agent"]
        return dict(reviewer=DEVELOPERS[author], author=author, review_stage=REVIEW_STAGE[author],
                    author_stage=DEV_STAGE[author])
    if loop_id.startswith("pr:"):
        author = find_pr(state, loop_id[3:])["author"]
        return dict(reviewer="pull-request-reviewer", author=author, review_stage="pr_review",
                    author_stage=DEV_STAGE[author])
    if loop_id.startswith("integration"):
        return dict(reviewer="orchestrator", author=None, review_stage="integration_verification",
                    author_stage=None)
    if loop_id.startswith("qa-final"):
        return dict(reviewer="qa", author=None, review_stage="final_qa", author_stage=None)
    raise FactoryError(f"unknown review loop {loop_id}")


def get_loop(state: dict, loop_id: str) -> dict:
    loops = state["loops"]
    if loop_id not in loops:
        spec = loop_spec(state, loop_id)
        limit = state["settings"]["retry_limit"]
        loops[loop_id] = {**spec, "limit": limit, "allowance": limit, "fails": 0,
                          "status": "open", "attempts": [], "story": state.get("current_story")}
    return loops[loop_id]


def record_attempt(tx: Tx, loop_id: str, verdict: str, **info) -> dict:
    loop = get_loop(tx.state, loop_id)
    if loop["status"] == "escalated":
        raise FactoryError(f"loop {loop_id} is escalated; record the human decision first "
                           f"(gate-decide escalation:{loop_id})")
    attempt = {"n": len(loop["attempts"]) + 1, "verdict": verdict, "at": now(), **info}
    loop["attempts"].append(attempt)
    if verdict == "PASS":
        loop["status"] = "passed"
    else:
        loop["fails"] += 1
        loop["status"] = "rework"
        if loop["fails"] >= loop["allowance"]:
            loop["status"] = "escalated"
            gate = f"escalation:{loop_id}"
            tx.state["approvals"][gate] = {"status": "waiting", "requested_at": now(), "artifacts": [],
                                           "summary": f"{loop_id} failed {loop['fails']} times "
                                                      f"(retry limit {loop['limit']})", "history": []}
            tx.state["status"] = "waiting_for_human"
            tx.state["waiting"] = {"kind": "escalation", "gate": gate,
                                   "reason": f"Review loop {loop_id} reached its retry limit", "since": now()}
            tx.event("loop_escalated", f"{loop_id} hit the retry limit ({loop['fails']} failures) - escalated to the Orchestrator for a human decision",
                     loop=loop_id, fails=loop["fails"])
    return attempt


def resolve_model(agent: str) -> dict:
    cfg = read_json(P.models)
    choice = (cfg.get("agents") or {}).get(agent) or cfg["default"]
    provider = cfg["providers"].get(choice["provider"])
    if not provider:
        raise FactoryError(f"model config for {agent}: unknown provider {choice['provider']}")
    ids = [m["id"] for m in provider["models"]]
    if choice["model"] not in ids:
        raise FactoryError(f"model config for {agent}: {choice['model']} is not offered by {choice['provider']}")
    source = "agent override" if (cfg.get("agents") or {}).get(agent) else "global default"
    return {"provider": choice["provider"], "model": choice["model"], "source": source}


def provider_status(provider: dict) -> tuple[bool, str]:
    need = provider.get("requires", {})
    if need.get("command") and not shutil.which(need["command"]):
        return False, f"command '{need['command']}' not found on PATH"
    for var in need.get("env", []):
        if not os.environ.get(var):
            return False, f"environment variable {var} is not set"
    return True, "ready"


def learning_allowed(state: dict) -> bool:
    """Learning happens outside the main flow: after the run ends, or between stories once
    at least one story was delivered (never while a story is in progress)."""
    if state.get("status") in ("complete", "failed"):
        return True
    return not state.get("current_story") and any(s["status"] in ("delivered", "rejected")
                                                  for s in (state.get("stories") or {}).values())


# --------------------------------------------------------------------------- #
# Commands: run lifecycle
# --------------------------------------------------------------------------- #
def next_run_id() -> str:
    # Numbering continues from the active runs only, so archiving every run resets the count.
    # Reusing an id is safe: transcripts are matched to invocations by description AND start time.
    nums = [int(p.name.rsplit("-", 1)[1]) for p in P.runs.glob("factory-run-*") if RUN_ID_RE.match(p.name)]
    return f"factory-run-{(max(nums) + 1 if nums else 1):03d}"


def init_repo(path: Path, name: str, run_id: str, main: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", main)
    if not git(path, "config", "user.email", check=False).stdout.strip():
        git(path, "config", "user.name", "Ctrl+Alt+Build Orchestrator")
        git(path, "config", "user.email", "orchestrator@ctrl-alt-build.local")
    (path / "README.md").write_text(
        f"# {name.title()} application ({run_id})\n\nCreated by Ctrl+Alt+Build. Code reaches `{main}` only through "
        "reviewed feature branches that scored 5/5.\n", encoding="utf-8")
    git(path, "add", "README.md")
    git(path, "commit", "-m", f"chore: initialise {name} repository for {run_id}")


def setup_repos(d: Path, run_id: str, overrides: dict, s: dict) -> dict:
    repos = {}
    for name in REPOS:
        cfg = (s.get("repositories") or {}).get(name) or {}
        main = cfg.get("main_branch") or s["main_branch"]
        configured = overrides.get(name) or cfg.get("path")
        path = Path(str(configured).replace("{run_id}", run_id)).resolve() if configured else d / "application" / name
        if path.exists() and git(path, "rev-parse", "--is-inside-work-tree", check=False).returncode == 0:
            git(path, "rev-parse", "--verify", main)
            target = "existing"
        else:
            if path.exists() and any(path.iterdir()):
                raise FactoryError(f"{name} repository path {path} exists but is not a git repository")
            init_repo(path, name, run_id, main)
            target = "new"
        remote = git(path, "remote", "get-url", "origin", check=False).stdout.strip() or None
        if remote and "github.com" in remote and shutil.which("gh"):
            pr_mode, blocker = "github", None
        else:
            pr_mode = "local"
            blocker = (f"{name}: no hosted GitHub remote + gh CLI, so pull requests are LOCAL review requests "
                       "(LR-n): real branches, reviews and local merges, but no hosted PR.")
        repos[name] = {"path": str(path), "main_branch": main, "target": target, "remote": remote,
                       "pr_mode": pr_mode, "blocker": blocker}
    return repos


def cmd_init(a):
    problem = (a.problem or "").strip()
    if not problem:
        raise FactoryError("a problem statement is required")
    s = settings()
    P.runs.mkdir(parents=True, exist_ok=True)
    run_id = a.run_id or next_run_id()
    if not RUN_ID_RE.match(run_id):
        raise FactoryError("run id must look like factory-run-NNN")
    d = P.runs / run_id
    if d.exists():
        raise FactoryError(f"{run_id} already exists - runs are never overwritten")
    for sub in RUN_DIRS:
        (d / sub).mkdir(parents=True, exist_ok=True)
    (d / "worktrees").mkdir(exist_ok=True)
    repos = setup_repos(d, run_id, {"frontend": a.frontend_repo, "backend": a.backend_repo}, s)
    (d / "requirements" / "problem-statement.md").write_text(f"# Problem statement\n\n{problem}\n", encoding="utf-8")
    shutil.copyfile(P.models, d / "config.snapshot.json")
    project = slug(a.project) if a.project else "default"
    state = new_state(run_id, problem, project, repos, s["main_branch"], s["retry_limit"])
    ev = {"ts": now(), "type": "run_created", "run": run_id, "actor": "orchestrator",
          "summary": f"Run {run_id} created (project {project})",
          "data": {"problem": problem, "project": project, "repos": {k: v["path"] for k, v in repos.items()}}}
    with file_lock(d / ".factory.lock"):
        _commit(d, state, [ev])
    out({"run_id": run_id, "run_dir": str(d), "project": project,
         "repos": {k: {"path": v["path"], "target": v["target"], "pr_mode": v["pr_mode"]} for k, v in repos.items()},
         "blockers": [v["blocker"] for v in repos.values() if v["blocker"]]})


def cmd_stage(a):
    with transaction(a.run) as tx:
        if a.status == "not_applicable" and not a.note:
            raise FactoryError("not_applicable requires --note explaining why")
        if a.status == "completed" and a.stage not in MANUAL_COMPLETE:
            raise FactoryError(
                f"{STAGE_LABEL[a.stage]} cannot be completed by hand - it completes from its evidence: "
                "agent stages via `invoke-end`, reviews via `review` / `pr-review`, merges via `pr-merge`, "
                "build + smoke via `integrate`, final QA via `qa-ingest`, the next story via `story-start`, "
                "delivery via `gate-decide`")
        stage_set(tx, a.stage, a.status, a.note)
    print(f"{a.stage} -> {a.status}")


# --------------------------------------------------------------------------- #
# Stories: "work on next story"
# --------------------------------------------------------------------------- #
def load_backlog(d: Path) -> list[dict]:
    data = read_json(d / "stories" / "stories.json", None) if (d / "stories" / "stories.json").exists() else None
    if isinstance(data, dict):
        data = data.get("stories")
    if not isinstance(data, list):
        raise FactoryError("stories/stories.json is missing or not a list - the Business Analyst writes it")
    return [s for s in data if isinstance(s, dict) and s.get("id")]


def sync_stories(st: dict, d: Path) -> None:
    for s in load_backlog(d):
        rec = st["stories"].setdefault(s["id"], {"id": s["id"], "status": "pending", "started_at": None,
                                                 "delivered_at": None, "cycle": 0, "history": []})
        rec.update(title=s.get("title"), priority=(s.get("priority") or "").lower() or None,
                   depends_on=s.get("depends_on") or [], type=s.get("type"), epic=s.get("epic"))
        if s["id"] not in st["story_order"]:
            st["story_order"].append(s["id"])


def eligible_stories(st: dict) -> list[str]:
    delivered = {k for k, v in st["stories"].items() if v["status"] == "delivered"}
    cands = [sid for sid in st["story_order"] if st["stories"][sid]["status"] == "pending"
             and set(st["stories"][sid]["depends_on"]) <= delivered]
    return sorted(cands, key=lambda sid: (PRIORITY_RANK.get(st["stories"][sid]["priority"], 3),
                                          st["story_order"].index(sid)))


def cmd_story_start(a):
    """The human's "work on next story" command: pick the next eligible story and open its cycle."""
    req_path = req = None
    if a.request:
        req_path, req = find_request(a.request)
        if req.get("type") != "story_next" or req.get("run") != a.run:
            raise FactoryError("the dashboard request is not a 'work on next story' request for this run")
        evidence = {"source": "dashboard", "request": a.request}
        story_arg = a.story or req.get("story")
    else:
        evidence = human_evidence(None, a.source, a.quote)
        story_arg = a.story
    with transaction(a.run) as tx:
        st = tx.state
        if st["status"] in ("complete", "failed"):
            raise FactoryError(f"run is {st['status']}")
        w = st.get("waiting")
        if w and w.get("kind") != "next_story":
            raise FactoryError(f"run is waiting for a human ({w['reason']}); resolve that first")
        if st.get("current_story"):
            raise FactoryError(f"{st['current_story']} is still in progress - deliver it (or reject it) first")
        if any(i["status"] == "running" for i in st["invocations"]):
            raise FactoryError("agents are still running")
        problems = design_ready_problems(st)
        if problems:
            raise FactoryError("story execution needs the backlog to be ready: " + ", ".join(problems))
        sync_stories(st, tx.dir)
        eligible = eligible_stories(st)
        if story_arg:
            rec = st["stories"].get(story_arg)
            if not rec:
                raise FactoryError(f"unknown story {story_arg}")
            if rec["status"] != "pending":
                raise FactoryError(f"{story_arg} is {rec['status']}")
            if story_arg not in eligible:
                waits = [x for x in rec["depends_on"] if st["stories"].get(x, {}).get("status") != "delivered"]
                raise FactoryError(f"{story_arg} depends on stories not delivered yet: {', '.join(waits)}")
            chosen = story_arg
        else:
            if not eligible:
                pending = [k for k, v in st["stories"].items() if v["status"] == "pending"]
                raise FactoryError("no eligible story: " + ("every story is delivered or rejected" if not pending
                                   else f"{', '.join(pending)} wait for undelivered dependencies"))
            chosen = eligible[0]
        rec = st["stories"][chosen]
        rec.update(status="in_progress", started_at=now(), cycle=rec.get("cycle", 0) + 1)
        st["current_story"] = chosen
        st["waiting"] = None
        st["status"] = "in_progress"
        for sid in STORY_STAGES:
            st["stages"][sid].update(status="not_started", started_at=None, ended_at=None, note=None)
        st["approvals"]["final_qa"] = {"status": "pending", "story": chosen, "tested_commits": None, "at": None}
        st["approvals"]["story_delivery"].update(status="not_requested", story=chosen, requested_at=None,
                                                 artifacts=[], summary=None)
        stage_set(tx, "story_selection", "completed",
                  f"{chosen} selected ({rec.get('priority') or 'no'} priority) on the human's command", check=False)
        tx.event("story_started", f"Working on {chosen}: {rec.get('title') or ''}", story=chosen, **evidence,
                 eligible=eligible)
    if req_path:
        archive_request(req_path, req, "applied", f"started {chosen}")
    out({"story": chosen, "title": rec.get("title"), "priority": rec.get("priority"), "depends_on": rec["depends_on"],
         "tasks_file": f"implementation/{chosen}/tasks.json", "plan_file": f"implementation/{chosen}/plan.md",
         "remaining_after": [x for x in eligible if x != chosen]})


def cmd_run_close(a):
    ev = human_evidence(a.request, a.source, a.quote)
    with transaction(a.run) as tx:
        st = tx.state
        if st["status"] in ("complete", "failed"):
            raise FactoryError(f"run is already {st['status']}")
        if any(i["status"] == "running" for i in st["invocations"]):
            raise FactoryError("agents are still running")
        if st.get("current_story"):
            raise FactoryError(f"{st['current_story']} is in progress - deliver or reject it before closing the run")
        left = [k for k, v in st["stories"].items() if v["status"] == "pending"]
        st["status"] = "complete"
        st["waiting"] = None
        tx.event("run_completed", f"Run {a.run} closed by the human" + (f" ({len(left)} stories not built)" if left else ""),
                 **ev, not_built=left)
    print("complete")


def cmd_invoke_start(a):
    if a.agent not in AGENTS:
        raise FactoryError(f"unknown agent {a.agent}")
    stages = csv(a.stages)
    if not stages:
        raise FactoryError("--stages is required")
    with transaction(a.run) as tx:
        st = tx.state
        if a.agent == "learning-agent":
            if stages != ["knowledge_capture"]:
                raise FactoryError("the learning-agent only runs the knowledge_capture stage")
            if not learning_allowed(st):
                raise FactoryError("learning runs after a story delivery (between stories) or after the run ends - "
                                   "not while a story is in progress")
            if any(i["status"] == "running" for i in st["invocations"]):
                raise FactoryError("agents are still running")
        else:
            if "knowledge_capture" in stages:
                raise FactoryError("knowledge_capture belongs to the learning-agent")
            if st["status"] in ("complete", "failed"):
                raise FactoryError(f"run is {st['status']}")
            if st["status"] == "waiting_for_human":
                raise FactoryError(f"run is waiting for a human ({st['waiting']['reason']}); resolve that first")
        wt_path = wt = None
        if a.agent in DEVELOPERS:
            if not a.worktree:
                raise FactoryError("developer agents must be given --worktree <branch>; they never work on main")
            wt = find_worktree(st, a.worktree, a.repo)
            if wt["agent"] != a.agent:
                raise FactoryError(f"worktree {a.worktree} is assigned to {wt['agent']}, not {a.agent}")
            if wt["status"] != "active":
                raise FactoryError(f"worktree {a.worktree} is {wt['status']}")
            busy = [i["id"] for i in st["invocations"] if i["status"] == "running" and i.get("worktree") == wt["branch"]
                    and i.get("repo") == wt["repo"]]
            if busy:
                raise FactoryError(f"worktree {wt['repo']}:{wt['branch']} is already in use by {', '.join(busy)}")
            wt_path = wt["path"]
        for s in stages:
            if s not in STAGE_IDS:
                raise FactoryError(f"unknown stage {s}")
            if s in NON_AGENT_STAGES:
                raise FactoryError(f"{STAGE_LABEL[s]} is set by the Orchestrator from the human's command, not by an agent")
            stage_set(tx, s, "in_progress")
        if "uiux_design" in stages:
            st["design_version"] += 1
            if st["approvals"]["design"]["status"] != "pending":
                st["approvals"]["design"] = {"status": "pending", "design_version": None, "report": None, "at": None}
            if st["stages"]["design_review"]["status"] != "not_started":
                stage_set(tx, "design_review", "not_started", f"awaiting review of design v{st['design_version']}",
                          check=False)
            lp = st["loops"].get("design")
            if lp and lp["status"] == "passed":
                lp["status"] = "open"
        if "user_stories" in stages and st["stages"]["qa_analysis"]["status"] in ("in_progress", "completed"):
            stage_set(tx, "qa_analysis", "rework_required",
                      "stories are being updated - QA must refresh affected test cases", check=False)
        model = resolve_model(a.agent)
        inv_id = f"inv-{len(st['invocations']) + 1:03d}"
        attempt = 1 + sum(1 for i in st["invocations"] if i["agent"] == a.agent and set(i["stages"]) == set(stages)
                          and i.get("worktree") == a.worktree and i.get("story") == st.get("current_story"))
        lessons = []
        if a.with_lessons:
            lessons = kb_select(st, a.agent, stages, a.task or "", settings()["lessons_per_invocation"])
        story = st.get("current_story") if set(stages) & set(STORY_STAGES) else None
        inv = {"id": inv_id, "agent": a.agent, "stages": stages, "task": a.task, "attempt": attempt,
               "loop": a.loop, "worktree": a.worktree, "repo": wt["repo"] if wt else None, "story": story,
               "inputs": csv(a.inputs), "outputs": [],
               "provider": model["provider"], "model_requested": model["model"],
               "model_source": model["source"], "status": "running", "started_at": now(),
               "ended_at": None, "claude_agent_id": None, "reported": None, "summary": None,
               "error": None, "usage": None, "lessons": [x["id"] for x in lessons],
               "description": f"{a.run} {inv_id} {a.agent}"}
        st["invocations"].append(inv)
        if lessons:
            st["knowledge"]["lessons_used"].append({"invocation": inv_id, "agent": a.agent, "lessons": inv["lessons"]})
        tx.event("agent_started", f"{a.agent} started ({', '.join(STAGE_LABEL[s] for s in stages)})"
                 + (f" [{story}]" if story else "")
                 + (f" - attempt {attempt}" if attempt > 1 else "")
                 + (f" - {len(lessons)} lesson(s) from past runs" if lessons else ""),
                 invocation=inv_id, agent=a.agent, stages=stages, model=model["model"], lessons=inv["lessons"],
                 story=story)
    if lessons:
        kb_mark_used(a.run, inv_id, [x["id"] for x in lessons])
    out({"invocation": inv_id, "subagent_type": a.agent,
         "model": None if model["model"] == "inherit" else model["model"],
         "model_note": f"{model['model']} ({model['source']})", "story": story,
         "description": inv["description"], "run_dir": str(P.runs / a.run), "worktree_path": wt_path,
         "lessons": [{k: x[k] for k in ("id", "category", "kind", "confidence", "title", "description")} for x in lessons]})


def track_worktree(st: dict, wt: dict) -> None:
    """Git Worktree Manager: record commits and changed files of a branch (deterministic)."""
    path = repo_info(st, wt["repo"])["path"]
    log = git(path, "log", "--format=%h%x09%s", f"{wt['base_sha']}..{wt['branch']}", check=False).stdout.strip()
    files = git(path, "diff", "--name-status", f"{wt['base_sha']}...{wt['branch']}", check=False).stdout.strip()
    wt["head"] = git(path, "rev-parse", wt["branch"]).stdout.strip()
    wt["commits"] = [ln.split("\t", 1) for ln in log.splitlines()] if log else []
    wt["changed_files"] = [ln.split("\t", 1) for ln in files.splitlines()] if files else []
    wt["tracked_at"] = now()


def cmd_invoke_end(a):
    with transaction(a.run) as tx:
        st = tx.state
        inv = next((i for i in st["invocations"] if i["id"] == a.inv), None)
        if not inv:
            raise FactoryError(f"unknown invocation {a.inv}")
        if inv["status"] != "running":
            raise FactoryError(f"{a.inv} is already {inv['status']}")
        outputs = [rel(tx.dir, o) for o in csv(a.outputs)] if inv["worktree"] is None else csv(a.outputs)
        if a.status == "completed" and inv["worktree"] is None and not outputs:
            raise FactoryError("a completed invocation must list the artifacts it produced (--outputs)")
        inv.update(status=a.status, ended_at=now(), outputs=outputs, summary=a.summary, error=a.error,
                   claude_agent_id=a.claude_agent_id)
        if a.reported_tokens is not None or a.duration_ms is not None:
            inv["reported"] = {"total_tokens": a.reported_tokens, "tool_uses": a.tool_uses,
                               "duration_ms": a.duration_ms, "source": "Claude Code Agent result"}
        if inv["worktree"]:
            track_worktree(st, find_worktree(st, inv["worktree"], inv.get("repo")))
        target = a.stage_status or ("completed" if a.status == "completed" else "failed")
        for s in inv["stages"]:
            if s in REVIEW_STAGES and target == "completed":
                continue  # decided by `review` / `pr-review` / `qa-ingest`
            if target == "completed" and STAGE_OWNER.get(s) != inv["agent"]:
                continue  # only the stage owner completes a stage
            stage_set(tx, s, target, a.summary, check=False)
        tx.event("agent_finished", f"{inv['agent']} {a.status}" + (f": {a.summary}" if a.summary else ""),
                 invocation=a.inv, agent=inv["agent"], status=a.status, outputs=outputs, story=inv.get("story"))
    try:
        collect_usage(a.run, quiet=True)
    except FactoryError as e:
        print(f"note: usage not collected yet: {e}", file=sys.stderr)
    print(f"{a.inv} -> {a.status}")


def cmd_review(a):
    verdict = {"PASS": "PASS", "FAIL": "FAIL", "CHANGES_REQUIRED": "CHANGES_REQUIRED"}.get((a.verdict or "").upper())
    if not verdict:
        raise FactoryError("--verdict must be PASS, CHANGES_REQUIRED or FAIL")
    if not (a.loop == "design" or a.loop.startswith("impl:")):
        raise FactoryError("use `pr-review` for PR loops, `integrate` for build + smoke, `qa-ingest` for final QA")
    with transaction(a.run) as tx:
        st = tx.state
        loop_id = a.loop
        info_extra = {}
        if loop_id.startswith("impl:"):
            loop_id, wt = resolve_impl_loop(st, loop_id)
            info_extra = {"sha": branch_head(st, wt)}
        spec = loop_spec(st, loop_id)
        if a.reviewer != spec["reviewer"]:
            raise FactoryError(f"{loop_id} must be reviewed by {spec['reviewer']}, not {a.reviewer}")
        if a.reviewer == spec["author"]:
            raise FactoryError("an agent may never review its own work")
        report = rel(tx.dir, a.report)
        info = {"reviewer": a.reviewer, "report": report, "invocation": a.inv, "summary": a.summary, **info_extra}
        if loop_id == "design":
            if st["design_version"] < 1 or st["stages"]["uiux_design"]["status"] != "completed":
                raise FactoryError("there is no completed design submission to review")
            info["subject"] = f"design v{st['design_version']}"
        else:
            info["subject"] = info["sha"]
        record_attempt(tx, loop_id, verdict, **info)
        if verdict == "PASS":
            stage_set(tx, spec["review_stage"], "completed", f"PASS ({info['subject'][:12]})", check=False)
            if loop_id == "design":
                st["approvals"]["design"] = {"status": "approved", "design_version": st["design_version"],
                                             "report": report, "at": now()}
        else:
            stage_set(tx, spec["review_stage"], "rework_required", f"{verdict} - see {report}", check=False)
            stage_set(tx, spec["author_stage"], "rework_required", f"{a.reviewer} requested changes", check=False)
        tx.event("review_recorded", f"{a.reviewer} -> {verdict} on {loop_id} (attempt {len(st['loops'][loop_id]['attempts'])})",
                 loop=loop_id, verdict=verdict, reviewer=a.reviewer, report=report)
    print(f"{loop_id}: {verdict}")


def cmd_feedback(a):
    for ag in (a.frm, a.to):
        if ag not in AGENTS + ["human"]:
            raise FactoryError(f"unknown party {ag}")
    with transaction(a.run) as tx:
        report = rel(tx.dir, a.report)
        item = {"n": len(tx.state["feedback"]) + 1, "from": a.frm, "to": a.to, "topic": a.topic,
                "report": report, "at": now(), "status": "open"}
        tx.state["feedback"].append(item)
        tx.event("feedback_routed", f"{a.frm} -> {a.to}: {a.topic}", **item)
    print(f"feedback #{item['n']} routed")


def cmd_feedback_close(a):
    with transaction(a.run) as tx:
        for f in tx.state["feedback"]:
            if f["n"] == a.n:
                f["status"], f["resolution"] = "resolved", a.note
                tx.event("feedback_resolved", f"feedback #{a.n} resolved: {a.note}", n=a.n)
                break
        else:
            raise FactoryError(f"no feedback #{a.n}")
    print("resolved")


def cmd_gate_request(a):
    if a.gate not in HUMAN_GATES:
        raise FactoryError("escalation gates open automatically; the only requested gate is story_delivery")
    with transaction(a.run) as tx:
        st = tx.state
        story = st.get("current_story")
        if not story:
            raise FactoryError("no story is in progress")
        problems = unmet(st, "human_final_approval")
        fq = st["approvals"]["final_qa"]
        if fq["status"] == "approved" and (fq.get("story") != story or fq["tested_commits"] != repo_heads(st)):
            problems.append("final QA of this story on the current main heads")
        if problems:
            raise FactoryError(f"cannot request delivery approval: missing {', '.join(problems)}")
        if any(i["status"] == "running" for i in st["invocations"]):
            raise FactoryError("agents are still running; wait for them before stopping at a gate")
        arts = [rel(tx.dir, x) for x in csv(a.artifacts)]
        if not arts:
            raise FactoryError("a gate request must list the artifacts presented to the human (--artifacts)")
        st["approvals"]["story_delivery"].update(status="waiting", story=story, requested_at=now(), artifacts=arts,
                                                 summary=a.summary)
        stage_set(tx, "human_final_approval", "waiting_for_approval", f"waiting for your approval of {story}", check=False)
        st["status"] = "waiting_for_human"
        st["waiting"] = {"kind": "approval", "gate": "story_delivery", "reason": f"Delivery approval for {story}",
                         "since": now()}
        tx.event("gate_requested", f"Human decision required: delivery of {story}", gate="story_delivery", story=story)
    print("story_delivery: waiting for human")


def find_request(req_id: str) -> tuple[Path, dict]:
    path = P.inbox / f"{req_id}.json"
    if not path.exists():
        raise FactoryError(f"no pending dashboard request {req_id}")
    return path, read_json(path)


def archive_request(path: Path, req: dict, outcome: str, note: str | None = None):
    req.update(processed_at=now(), outcome=outcome, outcome_note=note)
    write_json(P.processed / path.name, req)
    retry_io(path.unlink)


def close_story(tx: Tx, status: str, decision: dict) -> None:
    st = tx.state
    story = st["current_story"]
    rec = st["stories"][story]
    rec["status"] = status
    rec["delivered_at" if status == "delivered" else "closed_at"] = now()
    rec["history"].append({"cycle": rec.get("cycle"), "outcome": status, "at": now(), **decision,
                           "stages": {sid: dict(st["stages"][sid]) for sid in STORY_STAGES},
                           "prs": [p["id"] for p in st["git"]["pull_requests"] if p.get("story") == story],
                           "qa": (st.get("qa") or {}).get("summary") if (st.get("qa") or {}).get("story") == story else None})
    st["current_story"] = None
    left = [k for k, v in st["stories"].items() if v["status"] == "pending"]
    if not left:
        st["status"] = "complete"
        st["waiting"] = None
        tx.event("run_completed", f"Run {tx.run_id} COMPLETE - every story delivered or rejected. Next: learning.")
    else:
        st["status"] = "waiting_for_human"
        st["waiting"] = {"kind": "next_story", "gate": None, "since": now(),
                         "reason": f'Waiting for your command: "work on next story" ({len(left)} left)'}


def cmd_gate_decide(a):
    if a.decision not in DECISIONS:
        raise FactoryError(f"--decision must be one of {DECISIONS}")
    req_path = req = None
    if a.request:
        req_path, req = find_request(a.request)
        if req.get("type") != "approval" or req.get("run") != a.run or req.get("gate") != a.gate \
                or req.get("decision") != a.decision:
            raise FactoryError("the dashboard request does not match this run/gate/decision")
        evidence = {"source": "dashboard", "request": a.request, "comment": req.get("comment")}
    else:
        evidence = human_evidence(None, a.source, a.quote)
    source = evidence["source"]
    comment = a.comment or (req or {}).get("comment") or a.quote
    if a.decision != "approve" and not (comment or "").strip():
        raise FactoryError("reject / request changes must carry feedback (--comment)")
    with transaction(a.run) as tx:
        st = tx.state
        ap = st["approvals"].get(a.gate)
        if not ap:
            raise FactoryError(f"unknown gate {a.gate}")
        if ap["status"] != "waiting":
            raise FactoryError(f"{a.gate} is not waiting for a decision (status {ap['status']})")
        decision = {"decision": a.decision, "by": "human", "at": now(), "comment": comment, **evidence}
        ap["history"].append({**decision, "story": st.get("current_story")})
        st["waiting"] = None
        st["status"] = "in_progress"
        if a.gate.startswith("escalation:"):
            loop = st["loops"][a.gate.split(":", 1)[1]]
            if a.decision == "reject":
                ap["status"] = "rejected"
                st["status"] = "failed"
                tx.event("run_failed", f"Human stopped the run at {a.gate}", gate=a.gate, comment=comment)
            else:
                ap["status"] = "approved"
                loop["allowance"] += loop["limit"]
                loop["status"] = "rework"
                tx.event("gate_decided", f"Human granted {loop['limit']} more attempts for {a.gate[11:]}",
                         gate=a.gate, decision=a.decision, comment=comment)
        else:
            story = st["current_story"]
            ap["status"] = {"approve": "approved", "reject": "rejected", "changes": "changes_requested"}[a.decision]
            if a.decision == "approve":
                stage_set(tx, "human_final_approval", "completed", f"{story} approved by human via {source}", check=False)
                tx.event("gate_decided", f"{story} DELIVERED - approved by the human via {source}",
                         gate=a.gate, decision="approve", story=story, comment=comment)
                close_story(tx, "delivered", decision)
            elif a.decision == "reject":
                stage_set(tx, "human_final_approval", "failed", f"{story} rejected: {comment}", check=False)
                tx.event("gate_decided", f"{story} rejected by the human (its merged code stays on main - a fix "
                         "or revert story may be needed)", gate=a.gate, decision="reject", story=story, comment=comment)
                close_story(tx, "rejected", decision)
            else:
                stage_set(tx, "human_final_approval", "rework_required", comment, check=False)
                for s in csv(a.route):
                    stage_set(tx, s, "rework_required", f"human: {comment}", check=False)
                tx.event("gate_decided", f"Human requested changes to {story}", gate=a.gate, decision="changes",
                         story=story, comment=comment, route=csv(a.route))
    if req_path:
        archive_request(req_path, req, "applied")
    print(f"{a.gate}: {a.decision}")


def cmd_await(a):
    with transaction(a.run) as tx:
        tx.state["status"] = "waiting_for_human"
        tx.state["waiting"] = {"kind": a.kind, "gate": None, "reason": a.reason, "since": now()}
        tx.event("waiting_for_human", f"Waiting for human: {a.reason}", kind=a.kind)
    print("waiting")


def cmd_resume(a):
    with transaction(a.run) as tx:
        w = tx.state.get("waiting")
        if not w:
            raise FactoryError("run is not waiting")
        if w.get("gate"):
            raise FactoryError(f"run is waiting on gate {w['gate']}; use `gate-decide`")
        if w.get("kind") == "next_story":
            raise FactoryError('run is waiting for the human\'s "work on next story" command; use `story-start`')
        tx.state["waiting"] = None
        tx.state["status"] = "in_progress"
        tx.event("resumed", f"Resumed: {a.note}", note=a.note)
    print("resumed")


# --------------------------------------------------------------------------- #
# Git Worktree Manager (deterministic, Orchestrator-controlled)
# --------------------------------------------------------------------------- #
def add_worktree(tx: Tx, branch: str, agent: str, repo: str | None, stories: list, tasks: list, files: list,
                 serialize_after: str | None) -> dict:
    st = tx.state
    if agent not in DEVELOPERS:
        raise FactoryError("worktrees are assigned to frontend-developer or backend-developer")
    repo = repo or DEV_REPO[agent]
    if repo != DEV_REPO[agent]:
        raise FactoryError(f"{agent} works in the {DEV_REPO[agent]} repository, not {repo}")
    if not re.match(r"^(feature|fix)/[a-z0-9][a-z0-9._-]*$", branch):
        raise FactoryError("branch must look like feature/<slug> or fix/<slug>")
    story = st.get("current_story")
    if not story:
        raise FactoryError('worktrees are created only for the story in progress (after "work on next story")')
    if st["stages"]["task_decomposition"]["status"] != "completed":
        raise FactoryError("worktrees are created only from a completed task decomposition of the current story")
    if any(w["branch"] == branch and w["repo"] == repo for w in st["git"]["worktrees"]):
        raise FactoryError(f"{repo}:{branch} already exists")
    clashes = []
    for w in st["git"]["worktrees"]:
        if w["status"] == "active" and w["repo"] == repo:
            overlap = sorted(set(files) & set(w.get("files", [])))
            if overlap:
                clashes.append(f"{w['branch']}: {', '.join(overlap)}")
    if clashes and not serialize_after:
        raise FactoryError("planned files overlap with active worktrees -> coordinate ownership or pass "
                           f"--serialize-after <branch>: {'; '.join(clashes)}")
    r = repo_info(st, repo)
    base = git(r["path"], "rev-parse", r["main_branch"]).stdout.strip()
    path = (tx.dir / "worktrees" / repo / branch.replace("/", "-")).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    git(r["path"], "worktree", "add", "-b", branch, str(path), r["main_branch"])
    wt = {"branch": branch, "repo": repo, "path": str(path), "agent": agent, "story": story,
          "stories": stories or [story], "tasks": tasks, "files": files, "base_sha": base, "created_at": now(),
          "status": "active", "serialize_after": serialize_after, "head": base, "commits": [], "changed_files": []}
    st["git"]["worktrees"].append(wt)
    if st["stages"]["worktree_creation"]["status"] == "not_started":
        stage_set(tx, "worktree_creation", "in_progress")
    tx.event("worktree_created", f"Worktree {repo}:{branch} -> {agent} ({story})",
             branch=branch, repo=repo, agent=agent, path=str(path), story=story, tasks=tasks)
    return wt


def cmd_worktree_add(a):
    with transaction(a.run) as tx:
        wt = add_worktree(tx, a.branch, a.agent, a.repo, csv(a.stories), csv(a.tasks), csv(a.files),
                          a.serialize_after)
    out(wt)


def cmd_worktree_plan(a):
    """Create every worktree the Builder's plan for the current story needs whose dependencies are merged."""
    with transaction(a.run) as tx:
        st = tx.state
        story = st.get("current_story")
        if not story:
            raise FactoryError('no story in progress - the human starts one with "work on next story"')
        plan = read_json(tx.dir / rel(tx.dir, a.file or f"implementation/{story}/tasks.json"))
        branches = plan.get("branches") or []
        if not branches:
            raise FactoryError("the plan has no branches")
        merged = {p["branch"] for p in st["git"]["pull_requests"] if p["status"] == "merged"}
        existing = {(w["repo"], w["branch"]) for w in st["git"]["worktrees"]}
        report = {"story": story, "created": [], "existing": [], "deferred": [], "refused": []}
        for b in branches:
            agent = b.get("agent")
            repo = b.get("repo") or DEV_REPO.get(agent)
            name = b.get("branch")
            if (repo, name) in existing:
                report["existing"].append(name)
                continue
            waits = [x for x in b.get("depends_on") or [] if x not in merged]
            if waits:
                report["deferred"].append({"branch": name, "waits_for": waits})
                continue
            try:
                add_worktree(tx, name, agent, repo, b.get("stories") or [story],
                             [t if isinstance(t, str) else t.get("id") for t in b.get("tasks") or []],
                             b.get("owned_files") or b.get("files") or [], None)
                report["created"].append(f"{repo}:{name}")
            except FactoryError as e:
                report["refused"].append({"branch": name, "reason": str(e)})
        tx.event("worktree_plan_applied", f"Worktree plan for {story}: {len(report['created'])} created, "
                 f"{len(report['deferred'])} deferred, {len(report['refused'])} refused", **report)
    out(report)


def cmd_worktree_remove(a):
    with transaction(a.run) as tx:
        st = tx.state
        wt = find_worktree(st, a.branch, a.repo)
        if wt["status"] != "active":
            raise FactoryError(f"{a.branch} is already {wt['status']}")
        if any(i["status"] == "running" and i.get("worktree") == wt["branch"] and i.get("repo") == wt["repo"]
               for i in st["invocations"]):
            raise FactoryError("an agent is still working in this worktree")
        r = repo_info(st, wt["repo"])
        if git(wt["path"], "status", "--porcelain", check=False).stdout.strip():
            raise FactoryError("the worktree has uncommitted changes - not safe to remove")
        merged = git(r["path"], "merge-base", "--is-ancestor", wt["branch"], r["main_branch"], check=False).returncode == 0
        if not merged:
            if not a.abandon:
                raise FactoryError(f"{wt['branch']} is not merged into {r['main_branch']} - not safe to remove "
                                   "(pass --abandon with --quote of the human's instruction to discard it)")
            human_evidence(None, "chat", a.quote)
        track_worktree(st, wt)
        git(r["path"], "worktree", "remove", wt["path"])
        wt["status"] = "removed" if merged else "abandoned"
        wt["removed_at"] = now()
        tx.event("worktree_removed", f"Worktree {wt['repo']}:{a.branch} removed ({'merged' if merged else 'abandoned by human'})",
                 branch=a.branch, repo=wt["repo"], merged=merged)
    print(wt["status"])


# --------------------------------------------------------------------------- #
# Pull requests, merge, build + smoke, final QA
# --------------------------------------------------------------------------- #
def cmd_pr_open(a):
    with transaction(a.run) as tx:
        st = tx.state
        wt = find_worktree(st, a.branch, a.repo)
        r = repo_info(st, wt["repo"])
        head = branch_head(st, wt)
        if head == wt["base_sha"]:
            raise FactoryError(f"{a.branch} has no commits")
        loop = st["loops"].get(impl_loop_id(wt))
        if not loop or loop["status"] != "passed" or loop["attempts"][-1].get("sha") != head:
            raise FactoryError(f"{a.branch} needs a PASS implementation review on its current head before a PR")
        if any(p["branch"] == a.branch and p["repo"] == wt["repo"] and p["status"] not in ("merged", "closed")
               for p in st["git"]["pull_requests"]):
            raise FactoryError(f"{a.branch} already has an open pull request")
        body = rel(tx.dir, a.body_file) if a.body_file else None
        if r["pr_mode"] == "github":
            git(r["path"], "push", "-u", "origin", a.branch)
            cmd = ["gh", "pr", "create", "--base", r["main_branch"], "--head", a.branch, "--title", a.title,
                   *(["--body-file", str(tx.dir / body)] if body else ["--body", ""])]
            res = subprocess.run(cmd, cwd=r["path"], capture_output=True, text=True)
            if res.returncode != 0:
                raise FactoryError(f"gh pr create failed: {res.stderr.strip()}")
            url = res.stdout.strip().splitlines()[-1]
            pr_id, kind = f"{wt['repo']}#" + url.rstrip("/").rsplit("/", 1)[-1], "github"
        else:
            n = 1 + sum(1 for p in st["git"]["pull_requests"] if p["kind"] == "local")
            pr_id, kind, url = f"LR-{n}", "local", None
        pr = {"id": pr_id, "kind": kind, "url": url, "repo": wt["repo"], "branch": a.branch, "base": r["main_branch"],
              "author": wt["agent"], "story": wt.get("story"), "stories": wt["stories"], "tasks": wt.get("tasks", []),
              "title": a.title, "body": body, "status": "open", "head_sha": head, "opened_at": now(), "checks": [],
              "reviews": [], "merged_sha": None, "merged_at": None}
        st["git"]["pull_requests"].append(pr)
        get_loop(st, f"pr:{pr_id}")
        stage_set(tx, "pr_review", "in_progress")
        label = "Pull request" if kind == "github" else "Local review request (not a hosted PR)"
        tx.event("pr_opened", f"{label} {pr_id} opened for {wt['repo']}:{a.branch} ({pr['story']})", pr=pr_id,
                 repo=wt["repo"], branch=a.branch, kind=kind, url=url, story=pr["story"])
    out(pr)


def pr_worktree(st: dict, pr: dict) -> dict:
    return find_worktree(st, pr["branch"], pr["repo"])


def cmd_pr_check(a):
    s = settings()
    with transaction(a.run) as tx:
        st = tx.state
        pr = find_pr(st, a.pr)
        wt = pr_worktree(st, pr)
        head = branch_head(st, wt)
        logdir = tx.dir / "pull-requests" / re.sub(r"[^A-Za-z0-9_-]", "-", a.pr) / "checks"
        logdir.mkdir(parents=True, exist_ok=True)
        log = logdir / f"{re.sub(r'[^a-z0-9_-]', '-', a.name.lower())}-{head[:7]}.log"
        started = time.time()
        try:
            r = subprocess.run(a.cmd, shell=True, cwd=wt["path"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=s["check_timeout_seconds"])
            code, output = r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            code, output = -1, "TIMEOUT"
        log.write_text(f"$ {a.cmd}\n# cwd: {wt['path']}\n# commit: {head}\n# exit: {code}\n\n{output}", encoding="utf-8")
        check = {"name": a.name, "cmd": a.cmd, "sha": head, "exit_code": code, "passed": code == 0,
                 "log": log.relative_to(tx.dir).as_posix(), "duration_s": round(time.time() - started, 1), "at": now()}
        pr["checks"].append(check)
        tx.event("check_ran", f"{a.pr} check '{a.name}' {'passed' if code == 0 else 'FAILED'} on {head[:7]}",
                 pr=a.pr, name=a.name, passed=code == 0, log=check["log"])
    print(f"{a.name}: {'PASS' if code == 0 else 'FAIL'} (log {check['log']})")
    if code != 0:
        sys.exit(1)


def parse_scores(raw: str) -> dict:
    scores = {}
    for part in csv(raw):
        if "=" not in part:
            raise FactoryError(f"bad score '{part}' - use category=0|1")
        k, v = (x.strip() for x in part.split("=", 1))
        if k not in RUBRIC:
            raise FactoryError(f"unknown rubric category {k}; categories: {', '.join(RUBRIC)}")
        if v not in ("0", "1"):
            raise FactoryError(f"{k}={v}: each category scores exactly 0 or 1 (no partial or rounded scores)")
        scores[k] = int(v)
    missing = [k for k in RUBRIC if k not in scores]
    if missing:
        raise FactoryError(f"missing rubric categories: {', '.join(missing)}")
    return scores


def cmd_pr_review(a):
    scores = parse_scores(a.scores)
    with transaction(a.run) as tx:
        st = tx.state
        pr = find_pr(st, a.pr)
        if pr["status"] in ("merged", "closed"):
            raise FactoryError(f"{a.pr} is {pr['status']}")
        if a.reviewer != "pull-request-reviewer":
            raise FactoryError("only the pull-request-reviewer agent scores pull requests")
        if a.reviewer == pr["author"]:
            raise FactoryError("developers can never approve their own pull requests")
        wt = pr_worktree(st, pr)
        head = branch_head(st, wt)
        impl = st["loops"].get(impl_loop_id(wt))
        if not impl or impl["status"] != "passed" or impl["attempts"][-1].get("sha") != head:
            raise FactoryError(f"{pr['branch']} changed since its implementation review - re-run the "
                               f"{DEVELOPERS[pr['author']]} first")
        report = rel(tx.dir, a.report)
        checks = [c for c in pr["checks"] if c["sha"] == head]
        checks_ok = bool(checks) and all(c["passed"] for c in checks)
        total = sum(scores.values())
        reasons = []
        if total != 5:
            reasons.append(f"score {total}/5")
        if a.open_high:
            reasons.append(f"{a.open_high} unresolved critical/high finding(s)")
        if a.unresolved:
            reasons.append(f"{a.unresolved} unresolved review comment(s)")
        if not checks:
            reasons.append("no automated checks recorded on this commit")
        elif not checks_ok:
            reasons.append("failing automated checks")
        verdict = "PASS" if not reasons else "FAIL"
        pr["head_sha"] = head
        review = {"attempt": len(pr["reviews"]) + 1, "sha": head, "scores": scores, "total": total,
                  "open_high": a.open_high, "unresolved": a.unresolved, "checks_ok": checks_ok,
                  "verdict": verdict, "reasons": reasons, "report": report, "reviewer": a.reviewer,
                  "invocation": a.inv, "at": now()}
        pr["reviews"].append(review)
        record_attempt(tx, f"pr:{a.pr}", verdict, sha=head, score=total, report=report,
                       reviewer=a.reviewer, invocation=a.inv)
        if verdict == "PASS":
            pr["status"] = "approved"
            pr["approved_sha"] = head
            stage_set(tx, "pr_review", "completed", f"{a.pr} scored 5/5 at {head[:7]}", check=False)
        else:
            pr["status"] = "changes_requested"
            stage_set(tx, "pr_review", "rework_required", f"{a.pr}: {', '.join(reasons)}", check=False)
            stage_set(tx, DEV_STAGE[pr["author"]], "rework_required", f"{a.pr} rework: {', '.join(reasons)}", check=False)
        if pr["kind"] == "github":
            subprocess.run(["gh", "pr", "comment", pr["id"].split("#")[-1], "--body-file", str(tx.dir / report)],
                           cwd=repo_info(st, pr["repo"])["path"], capture_output=True, text=True)
        tx.event("pr_reviewed", f"{a.pr} scored {total}/5 -> {verdict}" + (f" ({'; '.join(reasons)})" if reasons else ""),
                 pr=a.pr, score=total, verdict=verdict, scores=scores, report=report)
    print(f"{a.pr}: {total}/5 {verdict}" + (f" - {'; '.join(reasons)}" if reasons else ""))


def cmd_pr_merge(a):
    with transaction(a.run) as tx:
        st = tx.state
        pr = find_pr(st, a.pr)
        r = repo_info(st, pr["repo"])
        repo, main = r["path"], r["main_branch"]
        if pr["status"] != "approved":
            raise FactoryError(f"{a.pr} is {pr['status']} - only a 5/5 approved PR can be merged")
        if pr["base"] != main:
            raise FactoryError(f"{a.pr} targets {pr['base']}, not {main}")
        last = pr["reviews"][-1]
        head = branch_head(st, pr_worktree(st, pr))
        if last["verdict"] != "PASS" or last["total"] != 5 or any(v != 1 for v in last["scores"].values()):
            raise FactoryError("latest review is not a 5/5 PASS")
        if head != last["sha"]:
            raise FactoryError(f"new commits since approval ({last['sha'][:7]} -> {head[:7]}) - re-review required")
        checks = [c for c in pr["checks"] if c["sha"] == head]
        if not checks or not all(c["passed"] for c in checks):
            raise FactoryError("mandatory checks are missing or failing on the approved commit")
        if last["open_high"] or last["unresolved"]:
            raise FactoryError("unresolved findings remain")
        if pr["kind"] == "github":
            num = pr["id"].split("#")[-1]
            v = subprocess.run(["gh", "pr", "view", num, "--json", "baseRefName,headRefOid,mergeable,state"],
                               cwd=repo, capture_output=True, text=True)
            if v.returncode != 0:
                raise FactoryError(f"gh pr view failed: {v.stderr.strip()}")
            info = json.loads(v.stdout)
            if info["headRefOid"] != head or info["baseRefName"] != main or info["mergeable"] != "MERGEABLE":
                raise FactoryError(f"hosted PR not mergeable as approved: {info}")
            m = subprocess.run(["gh", "pr", "merge", num, "--merge", "--match-head-commit", head],
                               cwd=repo, capture_output=True, text=True)
            if m.returncode != 0:
                raise FactoryError(f"gh pr merge refused (branch protection or checks?): {m.stderr.strip()}")
            v = json.loads(subprocess.run(["gh", "pr", "view", num, "--json", "state,mergeCommit"],
                                          cwd=repo, capture_output=True, text=True).stdout)
            if v.get("state") != "MERGED":
                raise FactoryError("GitHub does not report the PR as merged - not recording a merge")
            git(repo, "checkout", main)
            git(repo, "pull", "--ff-only", "origin", main)
            merged_sha = v["mergeCommit"]["oid"]
        else:
            if git(repo, "status", "--porcelain").stdout.strip():
                raise FactoryError(f"the main checkout {repo} has uncommitted changes")
            current = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            if current != main:
                raise FactoryError(f"the main checkout is on {current}, expected {main}")
            probe = git(repo, "merge-tree", "--write-tree", main, pr["branch"], check=False)
            if probe.returncode != 0:
                raise FactoryError(f"{pr['branch']} conflicts with {main} - developer must merge {main} into the branch, "
                                   "then implementation review and PR review run again")
            git(repo, "merge", "--no-ff", pr["branch"], "-m", f"Merge {a.pr}: {pr['title']} ({pr['branch']})")
            merged_sha = git(repo, "rev-parse", main).stdout.strip()
        if git(repo, "merge-base", "--is-ancestor", head, main, check=False).returncode != 0:
            raise FactoryError("merge could not be verified on main")
        pr.update(status="merged", merged_sha=merged_sha, merged_at=now())
        remaining = [p["id"] for p in st["git"]["pull_requests"] if p["status"] not in ("merged", "closed")]
        planned = plan_unmerged(st)
        stage_set(tx, "merge_to_main", "in_progress", check=False)
        if not remaining and not planned:
            stage_set(tx, "merge_to_main", "completed", "every planned branch of the story is merged", check=False)
        elif planned:
            st["stages"]["merge_to_main"]["note"] = "waiting for " + ", ".join(planned)
        if st["stages"]["integration_verification"]["status"] in ("completed", "failed"):
            stage_set(tx, "integration_verification", "rework_required", "a main branch changed - re-run build + smoke",
                      check=False)
        tx.event("pr_merged", f"{a.pr} merged into {pr['repo']}/{main} at {merged_sha[:7]}"
                 + ("" if pr["kind"] == "github" else " (local merge)"),
                 pr=a.pr, repo=pr["repo"], merged_sha=merged_sha, remaining=remaining, story=pr.get("story"))
    print(f"{a.pr} merged ({merged_sha[:7]})")


def parse_check(raw: str) -> tuple[str, str, str]:
    """[repo:]name=command -> (repo|application, name, command)."""
    if "=" not in raw:
        raise FactoryError("--check must look like [frontend:|backend:]name=command")
    left, cmd = (x.strip() for x in raw.split("=", 1))
    repo, name = (left.split(":", 1) if ":" in left else ("application", left))
    if repo not in (*REPOS, "application"):
        raise FactoryError(f"unknown check location {repo} (use frontend, backend or application)")
    return repo, name, cmd


def cmd_integrate(a):
    s = settings()
    checks = [parse_check(c) for c in a.check or []]
    if not checks:
        raise FactoryError("at least one --check [repo:]name=command is required")
    with transaction(a.run) as tx:
        st = tx.state
        story = st.get("current_story")
        if not story:
            raise FactoryError("no story is in progress")
        prs = [p for p in st["git"]["pull_requests"] if p["status"] != "closed"]
        if not [p for p in prs if p.get("story") == story] or any(p["status"] != "merged" for p in prs):
            raise FactoryError("every pull request of the story must be merged into main before build + smoke")
        left = plan_unmerged(st)
        if left:
            raise FactoryError("every planned branch of the story must be merged before build + smoke - still "
                               "missing " + ", ".join(left) + " (run `worktree-plan` for deferred branches)")
        loop_id = f"integration:{story}"
        if st["loops"].get(loop_id, {}).get("status") == "escalated":
            raise FactoryError("build + smoke loop is escalated - human decision required")
        stage_set(tx, "integration_verification", "in_progress", check=False)
        shas = repo_heads(st)
        n = len(st["git"]["integration"]) + 1
        logdir = tx.dir / "reports" / "integration"
        logdir.mkdir(parents=True, exist_ok=True)
        app_root = tx.dir / "application"
        app_root.mkdir(exist_ok=True)
        env = {**os.environ, "FX_RUN_DIR": str(tx.dir), "FX_STORY": story,
               **{f"FX_{k.upper()}_DIR": v["path"] for k, v in st["git"]["repos"].items()}}
        results = []
        for repo, name, cmd in checks:
            cwd = repo_info(st, repo)["path"] if repo in REPOS else str(app_root)
            try:
                r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=s["check_timeout_seconds"], env=env)
                code, output = r.returncode, (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired:
                code, output = -1, "TIMEOUT"
            log = logdir / f"run{n}-{repo}-{re.sub(r'[^a-z0-9_-]', '-', name.lower())}.log"
            log.write_text(f"$ {cmd}\n# cwd: {cwd}\n# story: {story}\n# main heads: {json.dumps(shas)}\n# exit: {code}\n\n{output}",
                           encoding="utf-8")
            results.append({"repo": repo, "name": name, "cmd": cmd, "exit_code": code, "passed": code == 0,
                            "log": log.relative_to(tx.dir).as_posix()})
        passed = all(r["passed"] for r in results)
        st["git"]["integration"].append({"n": n, "story": story, "main_shas": shas, "checks": results,
                                         "passed": passed, "at": now()})
        record_attempt(tx, loop_id, "PASS" if passed else "FAIL", shas=shas)
        stage_set(tx, "integration_verification", "completed" if passed else "failed",
                  f"run {n}: " + ", ".join(f"{r['repo']}:{r['name']} {'ok' if r['passed'] else 'FAILED'}" for r in results),
                  check=False)
        tx.event("integration_ran", f"Build + smoke run {n} for {story}: {'PASS' if passed else 'FAIL'}",
                 n=n, passed=passed, checks=results, story=story)
    print(f"build + smoke run {n}: {'PASS' if passed else 'FAIL'}")
    if not passed:
        sys.exit(1)


def cmd_qa_ingest(a):
    with transaction(a.run) as tx:
        st = tx.state
        story = st.get("current_story")
        if not story:
            raise FactoryError("no story is in progress")
        if st["stages"]["final_qa"]["status"] != "in_progress":
            raise FactoryError("final QA results can only be ingested while Final QA is in progress")
        problems = integration_problems(st)
        if problems:
            raise FactoryError("QA results refused - build + smoke not verified: " + "; ".join(problems))
        path = rel(tx.dir, a.file)
        data = read_json(tx.dir / path)
        if data.get("story") != story:
            raise FactoryError(f"results.story ({data.get('story') or 'missing'}) is not the story in progress ({story})")
        tested = data.get("tested_commits") or {}
        heads = repo_heads(st)
        for repo, head in heads.items():
            t = str(tested.get(repo) or "")
            if len(t) < 7 or not head.startswith(t):
                raise FactoryError(f"results.tested_commits.{repo} ({t or 'missing'}) is not the current {repo} main "
                                   f"head {head[:7]} - QA must test the integrated main branches")
        cases = data.get("test_cases") or []
        if not cases:
            raise FactoryError("results contain no executed test cases")
        counts = {k: 0 for k in ("pass", "fail", "blocked", "skipped")}
        for c in cases:
            status = c.get("status")
            if status not in counts:
                raise FactoryError(f"{c.get('id')}: status must be pass|fail|blocked|skipped")
            counts[status] += 1
            if status == "pass":
                ev = c.get("evidence") or []
                if not ev:
                    raise FactoryError(f"{c.get('id')} is marked pass without execution evidence")
                for e in ev:
                    rel(tx.dir, e)
        defects = data.get("defects") or []
        open_blocking = [d["id"] for d in defects if d.get("status") in ("open", "reopened")
                         and d.get("severity") in ("critical", "high")]
        verdict = data.get("verdict")
        if verdict not in ("PASS", "FAIL"):
            raise FactoryError("results.verdict must be PASS or FAIL")
        if verdict == "PASS" and (counts["fail"] or counts["blocked"] or open_blocking):
            raise FactoryError(f"QA cannot PASS with {counts['fail']} failed, {counts['blocked']} blocked, "
                               f"open critical/high defects {open_blocking}")
        total = len(cases)
        executed = total - counts["skipped"]
        summary = {"total": total, "passed": counts["pass"], "failed": counts["fail"], "blocked": counts["blocked"],
                   "skipped": counts["skipped"],
                   "pass_pct": round(100 * counts["pass"] / executed, 1) if executed else None,
                   "defects": len(defects),
                   "defects_open": sum(1 for d in defects if d.get("status") == "open"),
                   "defects_fixed": sum(1 for d in defects if d.get("status") in ("fixed", "closed")),
                   "defects_reopened": sum(1 for d in defects if d.get("status") == "reopened")}
        record = {"story": story, "verdict": verdict, "results_file": path,
                  "report": rel(tx.dir, a.report) if a.report else None, "tested_commits": heads, "summary": summary,
                  "requirements_covered": sorted({c.get("requirement") for c in cases if c.get("requirement")}),
                  "at": now()}
        st["qa"] = {**record, "history": ((st.get("qa") or {}).get("history") or []) + [record]}
        st["stories"][story]["qa"] = record
        record_attempt(tx, f"qa-final:{story}", verdict, shas=heads, report=path)
        st["approvals"]["final_qa"] = {"status": "approved" if verdict == "PASS" else "rejected", "story": story,
                                       "tested_commits": heads, "at": now()}
        if verdict == "PASS":
            stage_set(tx, "final_qa", "completed", f"{story}: {counts['pass']}/{total} passed", check=False)
        else:
            stage_set(tx, "final_qa", "failed", f"{story}: {counts['fail']} failed, {counts['blocked']} blocked", check=False)
        tx.event("qa_ingested", f"Final QA {verdict} for {story}: {counts['pass']} passed, {counts['fail']} failed, "
                 f"{counts['blocked']} blocked, {counts['skipped']} skipped", verdict=verdict, summary=summary, story=story)
    print(f"final QA ({story}): {verdict}")


# --------------------------------------------------------------------------- #
# Knowledge base (Factory Memory & Learning Agent) - written only through factoryctl
# --------------------------------------------------------------------------- #
def kb_load() -> dict:
    kb = read_json(P.kb_file, {"version": 0, "updated_at": None, "lessons": [], "proposals": []})
    kb.setdefault("proposals", [])
    return kb


def kb_save(kb: dict, action: str, actor: str, detail: dict) -> None:
    P.knowledge.mkdir(parents=True, exist_ok=True)
    if P.kb_file.exists():
        (P.knowledge / "versions").mkdir(exist_ok=True)
        shutil.copyfile(P.kb_file, P.knowledge / "versions" / f"v{kb['version']:04d}.json")
    kb["version"] += 1
    kb["updated_at"] = now()
    write_json(P.kb_file, kb)
    with P.kb_history.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), "version": kb["version"], "action": action, "actor": actor,
                            **detail}, ensure_ascii=False) + "\n")


@contextmanager
def kb_tx():
    with file_lock(P.knowledge / ".kb.lock"):
        yield kb_load()


def kb_find(kb: dict, lesson_id: str) -> dict:
    for l in kb["lessons"]:
        if l["id"] == lesson_id:
            return l
    raise FactoryError(f"unknown lesson {lesson_id}")


def tokens(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in STOPWORDS}


def kb_select(state: dict, agent: str, stages: list, task: str, limit: int) -> list[dict]:
    """Only approved, applicable lessons - never the whole knowledge base."""
    ctx = tokens(state.get("problem_statement", "") + " " + task)
    scored = []
    for l in kb_load()["lessons"]:
        if l["status"] != "approved":
            continue
        if l["scope"] == "project" and l.get("project") != state.get("project"):
            continue
        ap = l.get("applies_to") or {}
        agents, lstages = ap.get("agents") or [], ap.get("stages") or []
        if (agents or lstages) and agent not in agents and not set(stages) & set(lstages):
            continue
        o = l.get("outcomes") or {}
        if o.get("harmful", 0) >= 2 and o.get("harmful", 0) > o.get("helped", 0):
            continue
        overlap = len(ctx & tokens(" ".join([l["title"], l["description"], " ".join(l.get("tags", []))])))
        score = overlap + 2 * KB_CONFIDENCE.get(l["confidence"], 0.3) + 0.5 * (o.get("helped", 0) - o.get("harmful", 0)) \
            + (1 if agent in agents else 0) + (0.5 if l["kind"] == "verified" else 0)
        scored.append((score, l))
    scored.sort(key=lambda x: -x[0])
    return [l for _, l in scored[:limit]]


def kb_mark_used(run_id: str, inv_id: str, ids: list) -> None:
    with kb_tx() as kb:
        for i in ids:
            l = kb_find(kb, i)
            l["reuse_count"] = l.get("reuse_count", 0) + 1
            l.setdefault("used_in", []).append({"run": run_id, "invocation": inv_id, "at": now()})
        kb_save(kb, "used", "orchestrator", {"run": run_id, "invocation": inv_id, "lessons": ids})


def lesson_problems(item: dict, d: Path, run_id: str) -> tuple[list[str], list[dict]]:
    problems = []
    for k in ("category", "title", "description", "kind", "confidence", "scope"):
        if not item.get(k):
            problems.append(f"missing {k}")
    if item.get("category") and item["category"] not in KB_CATEGORIES:
        problems.append(f"unknown category {item['category']}")
    if item.get("kind") and item["kind"] not in ("verified", "hypothesis"):
        problems.append("kind must be verified or hypothesis")
    if item.get("confidence") and item["confidence"] not in KB_CONFIDENCE:
        problems.append("confidence must be high, medium or low")
    if item.get("scope") and item["scope"] not in ("general", "project"):
        problems.append("scope must be general or project")
    ap = item.get("applies_to") or {}
    bad = [x for x in ap.get("agents") or [] if x not in AGENTS] + [x for x in ap.get("stages") or [] if x not in STAGE_IDS]
    if bad:
        problems.append(f"unknown agents/stages in applies_to: {', '.join(bad)}")
    blob = json.dumps(item, ensure_ascii=False)
    if SECRET_RE.search(blob):
        problems.append("contains what looks like a secret or credential")
    if PII_RE.search(blob):
        problems.append("contains what looks like personal data (email or phone number)")
    evidence = []
    for e in item.get("evidence") or []:
        art = e.get("artifact") if isinstance(e, dict) else None
        try:
            evidence.append({"run": run_id, "artifact": rel(d, art), "detail": (e.get("detail") or "")[:400]})
        except (FactoryError, TypeError):
            problems.append(f"evidence artifact {art!r} does not exist in {run_id}")
    if not evidence:
        problems.append("no supporting evidence from the run")
    return problems, evidence


def cmd_kb_ingest(a):
    d = run_dir(a.run)
    st = read_json(d / "state.json")
    if not learning_allowed(st):
        raise FactoryError("lessons are learned after a story delivery (between stories) or after the run ends")
    path = rel(d, a.file)
    data = read_json(d / path)
    result = {"created": [], "merged": [], "rejected": [], "downgraded": [], "feedback": [], "proposals": 0}
    used = {i for u in (st.get("knowledge") or {}).get("lessons_used", []) for i in u["lessons"]}
    with kb_tx() as kb:
        next_n = 1 + max([int(l["id"].split("-")[1]) for l in kb["lessons"]] or [0])
        for item in data.get("lessons") or []:
            problems, evidence = lesson_problems(item, d, a.run)
            if problems:
                result["rejected"].append({"title": item.get("title"), "reasons": problems})
                continue
            kind = item["kind"]
            if kind == "verified" and not any(e["artifact"].startswith(VERIFYING_DIRS) for e in evidence):
                kind = "hypothesis"  # not backed by a review, QA, check or integration record
                result["downgraded"].append(item["title"])
            norm = (item["title"] + " " + item["description"]).lower()
            dup = next((l for l in kb["lessons"] if l["category"] == item["category"] and l["status"] != "deleted"
                        and difflib.SequenceMatcher(None, norm, (l["title"] + " " + l["description"]).lower()).ratio() >= 0.82),
                       None)
            if dup:
                dup["evidence"].extend(evidence)
                dup["last_validated_at"] = now()
                if a.run not in dup["runs"]:
                    dup["runs"].append(a.run)
                if kind == "verified" and dup["kind"] == "hypothesis":
                    dup["kind"] = "verified"
                dup["revision"] = dup.get("revision", 1) + 1
                result["merged"].append(dup["id"])
                continue
            lesson = {"id": f"LSN-{next_n:04d}", "category": item["category"], "scope": item["scope"],
                      "project": st.get("project") if item["scope"] == "project" else None,
                      "title": item["title"].strip()[:160], "description": item["description"].strip()[:2000],
                      "applies_to": {"agents": (item.get("applies_to") or {}).get("agents") or [],
                                     "stages": (item.get("applies_to") or {}).get("stages") or []},
                      "tags": [str(t)[:40] for t in item.get("tags") or []][:10],
                      "kind": kind, "confidence": item["confidence"], "status": "proposed",
                      "evidence": evidence, "origin_run": a.run, "runs": [a.run], "created_at": now(),
                      "last_validated_at": now(), "reuse_count": 0,
                      "outcomes": {"helped": 0, "no_effect": 0, "harmful": 0}, "revision": 1,
                      "proposed_by": "learning-agent", "approved_by": None, "approved_at": None}
            kb["lessons"].append(lesson)
            next_n += 1
            result["created"].append(lesson["id"])
        for fb in data.get("lesson_feedback") or []:
            lid, outcome = fb.get("lesson"), fb.get("outcome")
            if lid not in used or outcome not in ("helped", "no_effect", "harmful"):
                result["rejected"].append({"title": f"feedback {lid}", "reasons": ["lesson was not used in this run or bad outcome"]})
                continue
            l = kb_find(kb, lid)
            l["outcomes"][outcome] = l["outcomes"].get(outcome, 0) + 1
            if outcome == "helped":
                l["last_validated_at"] = now()
            l.setdefault("feedback", []).append({"run": a.run, "outcome": outcome, "detail": (fb.get("detail") or "")[:400]})
            result["feedback"].append(f"{lid}:{outcome}")
        for p in data.get("improvement_proposals") or []:
            blob = json.dumps(p)
            if SECRET_RE.search(blob) or PII_RE.search(blob):
                continue
            kb["proposals"].append({"id": f"PRP-{len(kb['proposals']) + 1:04d}", "run": a.run, "status": "open",
                                    "target": p.get("target"), "name": p.get("name"),
                                    "proposal": (p.get("proposal") or "")[:2000], "created_at": now()})
            result["proposals"] += 1
        kb_save(kb, "ingest", "orchestrator", {"run": a.run, "file": path, **{k: v for k, v in result.items() if k != "rejected"},
                                               "rejected": len(result["rejected"])})
    with file_lock(d / ".factory.lock"):
        ok, why = integrity(d)
        if not ok:
            raise FactoryError(why)
        st = read_json(d / "state.json")
        st.setdefault("knowledge", {"lessons_used": []})["ingested"] = {"at": now(), "file": path, **result}
        _commit(d, st, [{"ts": now(), "type": "knowledge_ingested", "run": a.run, "actor": "orchestrator",
                         "summary": f"Knowledge: {len(result['created'])} new lesson(s) proposed, {len(result['merged'])} merged, "
                                    f"{len(result['rejected'])} rejected, {len(result['feedback'])} reuse outcome(s)",
                         "data": result}])
    out(result)


def apply_kb_action(action: str, lesson_id: str | None, actor: str, note: str | None = None, confirm: str | None = None):
    with kb_tx() as kb:
        if action == "clear":
            if confirm != KB_CONFIRM:
                raise FactoryError(f'clearing the knowledge base needs the exact confirmation "{KB_CONFIRM}"')
            count = len(kb["lessons"])
            kb["lessons"], kb["proposals"] = [], []
            kb_save(kb, "clear", actor, {"removed": count, "note": note})
            return f"knowledge base cleared ({count} lessons; previous version kept in versions/)"
        l = kb_find(kb, lesson_id)
        before = l["status"]
        if action == "approve":
            if before not in ("proposed", "deactivated"):
                raise FactoryError(f"{lesson_id} is {before}")
            l.update(status="approved", approved_by=actor, approved_at=now())
        elif action == "deactivate":
            if before != "approved":
                raise FactoryError(f"{lesson_id} is {before}, only approved lessons can be deactivated")
            l["status"] = "deactivated"
        elif action == "reactivate":
            if before != "deactivated":
                raise FactoryError(f"{lesson_id} is {before}")
            l["status"] = "approved"
        elif action == "delete":
            if before == "deleted":
                raise FactoryError(f"{lesson_id} is already deleted")
            l["status"] = "deleted"
        else:
            raise FactoryError(f"unknown knowledge action {action}")
        l["last_changed_at"] = now()
        kb_save(kb, action, actor, {"lesson": lesson_id, "from": before, "to": l["status"], "note": note})
        return f"{lesson_id}: {before} -> {l['status']}"


def cmd_kb_action(a):
    ev = human_evidence(a.request, a.source, a.quote)
    if a.request:
        path, req = find_request(a.request)
        if req.get("type") != f"kb_{a.action}" or (a.action != "clear" and req.get("lesson") != a.lesson):
            raise FactoryError("the dashboard request does not match this knowledge action")
    msg = apply_kb_action(a.action, a.lesson, f"human via {ev['source']}", ev.get("quote"), a.confirm)
    if a.request:
        archive_request(path, req, "applied", msg)
    print(msg)


def cmd_kb_list(a):
    kb = kb_load()
    rows = [l for l in kb["lessons"] if (a.status is None or l["status"] == a.status) and (a.all or l["status"] != "deleted")]
    if a.json:
        out({"version": kb["version"], "lessons": rows, "proposals": kb["proposals"]})
        return
    print(f"knowledge base v{kb['version']} - {len(rows)} lesson(s)")
    for l in rows:
        print(f"  {l['id']}  {l['status']:<11} {l['category']:<24} {l['kind']:<10} {l['confidence']:<6} "
              f"reused {l.get('reuse_count', 0)}x  {l['title'][:70]}")


def cmd_kb_query(a):
    st = read_json(run_dir(a.run) / "state.json")
    out([{k: l[k] for k in ("id", "category", "kind", "confidence", "title", "description")}
         for l in kb_select(st, a.agent, csv(a.stages), a.task or "", a.limit)])


# --------------------------------------------------------------------------- #
# Token usage (from Claude Code subagent transcripts - real provider metadata)
# --------------------------------------------------------------------------- #
def project_slug(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def transcript_start(path: Path):
    """Timestamp of the first entry of a transcript (None if unreadable)."""
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                ts = json.loads(line).get("timestamp")
                if ts:
                    return parse_ts(ts)
    except (OSError, ValueError):
        pass
    return None


def pick_transcript(candidates: list, started_at: str | None):
    """A run id can be reused after archiving, so only a transcript that began after this
    invocation started (60 s clock tolerance) may belong to it - never an older run's."""
    start = parse_ts(started_at)
    ok = [c for c in candidates if c[2] and start and c[2] >= start - dt.timedelta(seconds=60)]
    return min(ok, key=lambda c: c[2])[0] if ok else None


def transcript_index() -> dict:
    """Map (run, inv) and claude agent id -> transcript path, using the .meta.json sidecars."""
    import glob
    base = P.transcripts
    patterns = [base / project_slug(P.root) / "*" / "subagents" / "agent-*.meta.json",
                base / "*" / "*" / "subagents" / "agent-*.meta.json"]
    by_inv, by_id = {}, {}
    for pat in patterns:
        for meta_path in glob.glob(str(pat)):
            mp = Path(meta_path)
            agent_id = mp.name[len("agent-"):-len(".meta.json")]
            jsonl = mp.with_name(f"agent-{agent_id}.jsonl")
            if not jsonl.exists():
                continue
            by_id.setdefault(agent_id, jsonl)
            try:
                meta = read_json(mp)
            except (ValueError, OSError):
                continue
            m = DESC_RE.search(meta.get("description") or "")
            if m:
                by_inv.setdefault(m.groups(), []).append((jsonl, meta, transcript_start(jsonl)))
        if by_inv:
            break
    return {"by_inv": by_inv, "by_id": by_id}


def parse_transcript(path: Path) -> list[dict]:
    calls, order, prev_ts = {}, [], None
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            ts = e.get("timestamp")
            msg = e.get("message") or {}
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if e.get("type") == "assistant" and usage and msg.get("id"):
                mid = msg["id"]
                if mid not in calls:
                    order.append(mid)
                    calls[mid] = {"message_id": mid, "request_id": e.get("requestId"), "model": msg.get("model"),
                                  "first_ts": ts, "prev_ts": prev_ts, "usage": usage}
                elif (usage.get("output_tokens") or 0) >= (calls[mid]["usage"].get("output_tokens") or 0):
                    calls[mid]["usage"] = usage
            else:
                prev_ts = ts or prev_ts
    out_ = []
    for mid in order:
        c = calls[mid]
        u = c["usage"]
        latency = None
        if c["first_ts"] and c["prev_ts"]:
            latency = int((parse_ts(c["first_ts"]) - parse_ts(c["prev_ts"])).total_seconds() * 1000)
        cc = u.get("cache_creation") or {}
        out_.append({"message_id": mid, "request_id": c["request_id"], "model": c["model"], "ts": c["first_ts"],
                     "input_tokens": u.get("input_tokens"),
                     "cache_creation_input_tokens": u.get("cache_creation_input_tokens"),
                     "cache_write_5m_tokens": cc.get("ephemeral_5m_input_tokens"),
                     "cache_write_1h_tokens": cc.get("ephemeral_1h_input_tokens"),
                     "cache_read_input_tokens": u.get("cache_read_input_tokens"),
                     "output_tokens": u.get("output_tokens"),
                     "thinking_tokens": (u.get("output_tokens_details") or {}).get("thinking_tokens"),
                     "speed": u.get("speed"), "service_tier": u.get("service_tier"),
                     "response_ms": latency})
    return out_


def price(record: dict, pricing: dict) -> float | None:
    """Cost from configured list prices only. Returns None (shown as 'Unavailable') whenever a
    needed rate is not configured - it never falls back to a guessed rate."""
    p = (pricing.get("models") or {}).get(record.get("model") or "")
    if not p:
        return None
    if (record.get("speed") or "standard") != "standard":
        p = p.get(record["speed"])
        if not p:
            return None
    inp, out_t = record.get("input_tokens") or 0, record.get("output_tokens") or 0
    cw, cr = record.get("cache_creation_input_tokens") or 0, record.get("cache_read_input_tokens") or 0
    lc = p.get("long_context")
    if lc and inp + cw + cr > lc["above_prompt_tokens"]:
        p = {**p, **lc}
    w5, w1 = record.get("cache_write_5m_tokens"), record.get("cache_write_1h_tokens")
    if cw and w5 is None and w1 is None:
        return None  # cache-write duration unknown -> cannot price honestly
    m = 1_000_000
    return round((inp * p["input"] + out_t * p["output"] + (w5 or 0) * p["cache_write_5m"]
                  + (w1 or 0) * p["cache_write_1h"] + cr * p["cache_read"]) / m, 6)


def collect_usage(run_id: str, quiet=False) -> dict:
    d = run_dir(run_id)
    index = transcript_index()
    pricing = read_json(P.pricing, {})
    state = read_json(d / "state.json")
    records, per_inv = [], {}
    for inv in state["invocations"]:
        hit = None
        if inv.get("claude_agent_id") and inv["claude_agent_id"] in index["by_id"]:
            hit = index["by_id"][inv["claude_agent_id"]]
        elif (run_id, inv["id"]) in index["by_inv"]:
            hit = pick_transcript(index["by_inv"][(run_id, inv["id"])], inv.get("started_at"))
        if not hit:
            continue
        calls = parse_transcript(hit)
        for i, c in enumerate(calls, 1):
            c.update(run=run_id, invocation=inv["id"], agent=inv["agent"], stages=inv["stages"],
                     attempt=inv["attempt"], call=i, provider="anthropic (claude-code)", story=inv.get("story"),
                     model_requested=inv["model_requested"], transcript=hit.name)
            c["total_tokens"] = sum((c[k] or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                          "cache_read_input_tokens", "output_tokens"))
            c["cost_usd"] = price(c, pricing)
            records.append(c)
        tot = {k: sum((c[k] or 0) for c in calls) for k in ("input_tokens", "output_tokens",
                                                             "cache_creation_input_tokens",
                                                             "cache_read_input_tokens", "total_tokens")}
        costs = [c["cost_usd"] for c in calls]
        tot.update(calls=len(calls), models=sorted({c["model"] for c in calls if c["model"]}),
                   cost_usd=round(sum(costs), 6) if calls and all(x is not None for x in costs) else None,
                   transcript=hit.name)
        per_inv[inv["id"]] = tot
    with file_lock(d / ".factory.lock"):
        ok, why = integrity(d)
        if not ok:
            raise FactoryError(why)
        state = read_json(d / "state.json")
        tmp = d / "usage.jsonl.tmp"
        tmp.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        retry_io(os.replace, tmp, d / "usage.jsonl")
        changed = False
        for inv in state["invocations"]:
            if inv["id"] in per_inv and inv.get("usage") != per_inv[inv["id"]]:
                inv["usage"] = per_inv[inv["id"]]
                inv["model_actual"] = per_inv[inv["id"]]["models"]
                changed = True
        totals = {k: sum(r[k] or 0 for r in records) for k in ("input_tokens", "output_tokens",
                                                                "cache_creation_input_tokens",
                                                                "cache_read_input_tokens", "total_tokens")}
        totals["calls"] = len(records)
        costs = [r["cost_usd"] for r in records]
        totals["cost_usd"] = round(sum(costs), 6) if records and all(c is not None for c in costs) else None
        if changed or state.get("usage_totals") != totals:
            state["usage_totals"] = totals
            _commit(d, state, [{"ts": now(), "type": "usage_collected", "run": run_id, "actor": "orchestrator",
                                "summary": f"Token usage: {totals['total_tokens']:,} tokens in {totals['calls']} model calls",
                                "data": totals}])
    if not quiet:
        out({"run": run_id, "calls": len(records), "invocations_with_usage": len(per_inv), "totals": totals})
    return totals


def cmd_usage(a):
    runs = [p.name for p in sorted(P.runs.glob("factory-run-*"))] if a.all else [a.run]
    for r in runs:
        collect_usage(r)


# --------------------------------------------------------------------------- #
# Dashboard requests (inbox), model configuration, sync
# --------------------------------------------------------------------------- #
ORCHESTRATOR_REQUESTS = ("approval", "story_next")  # need the Orchestrator's own command, never auto-applied


def pending_requests(run: str | None = None) -> list[dict]:
    out_ = []
    for p in sorted(P.inbox.glob("req-*.json")):
        try:
            r = read_json(p)
        except (ValueError, OSError):  # mid-write or just archived by the Orchestrator
            continue
        if run is None or r.get("run") == run:
            out_.append(r)
    return out_


def cmd_inbox_list(a):
    out(pending_requests(a.run))


def config_event(summary: str, data: dict):
    P.control.mkdir(parents=True, exist_ok=True)
    with (P.control / "config-events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), "type": "model_config_changed", "actor": "orchestrator",
                            "summary": summary, "data": data}) + "\n")
    for d in P.runs.glob("factory-run-*"):
        try:
            st = read_json(d / "state.json")
        except (FileNotFoundError, ValueError):
            continue
        if st.get("status") not in ("in_progress", "waiting_for_human") or st.get("workflow_version", 1) < WORKFLOW_VERSION:
            continue
        running = [f"{i['id']} {i['agent']} ({i['model_requested']})" for i in st["invocations"] if i["status"] == "running"]
        with transaction(st["run_id"]) as tx:
            tx.event("model_config_changed", summary + (" - running invocations keep their model: " + ", ".join(running)
                                                        if running else " - applies from the next invocation"),
                     **data, running=running)


def apply_model_request(req: dict) -> str:
    cfg = read_json(P.models)
    t = req.get("type")
    if t == "model_reset":
        cfg["default"] = dict(cfg["factory_defaults"]["default"])
        cfg["agents"] = dict(cfg["factory_defaults"]["agents"])
        summary = "Model configuration reset to factory defaults"
    else:
        if t in ("model_assign", "model_clear") and req.get("agent") not in AGENTS:
            raise FactoryError(f"unknown agent {req.get('agent')}")
        if t == "model_clear":
            cfg["agents"][req["agent"]] = None
            summary = f"{req['agent']} now follows the global default"
        else:
            provider = cfg["providers"].get(req.get("provider"))
            if not provider:
                raise FactoryError(f"unknown provider {req.get('provider')}")
            ok, why = provider_status(provider)
            if not ok:
                raise FactoryError(f"provider {req['provider']} is not usable: {why}")
            if req.get("model") not in [m["id"] for m in provider["models"]]:
                raise FactoryError(f"{req.get('model')} is not a supported model of {req['provider']}")
            choice = {"provider": req["provider"], "model": req["model"]}
            if t == "model_default":
                cfg["default"] = choice
                summary = f"Global default model -> {req['provider']}/{req['model']}"
            elif t == "model_assign":
                cfg["agents"][req["agent"]] = choice
                summary = f"{req['agent']} model -> {req['provider']}/{req['model']}"
            else:
                raise FactoryError(f"unsupported request type {t}")
    write_json(P.models, cfg)
    config_event(summary, {"request": req.get("id"), "type": t})
    return summary


def apply_request(path: Path, req: dict) -> str:
    t = req.get("type") or ""
    if t == "approval":
        raise FactoryError("approval requests are applied with `gate-decide ... --request <id>`")
    if t == "story_next":
        raise FactoryError("'work on next story' requests are applied with `story-start <run> --request <id>`")
    if t.startswith("model_"):
        with file_lock(P.control / ".config.lock"):
            summary = apply_model_request(req)
    elif t.startswith("kb_"):
        summary = apply_kb_action(t[3:], req.get("lesson"), f"human via dashboard request {req.get('id')}",
                                  req.get("comment"), req.get("confirm"))
    else:
        raise FactoryError(f"unsupported request type {t}")
    archive_request(path, req, "applied", summary)
    return summary


def cmd_inbox_apply(a):
    path, req = find_request(a.request)
    print(apply_request(path, req))


def cmd_inbox_reject(a):
    path, req = find_request(a.request)
    archive_request(path, req, "rejected", a.reason)
    print(f"{a.request} rejected: {a.reason}")


def sync_once() -> list[str]:
    msgs = []
    for p in sorted(P.inbox.glob("req-*.json")):
        try:
            req = read_json(p)
        except (ValueError, OSError):
            continue
        if req.get("type") in ORCHESTRATOR_REQUESTS:
            continue
        try:
            msgs.append(f"{req.get('id')}: {apply_request(p, req)}")
        except FactoryError as e:
            archive_request(p, req, "rejected", str(e))
            msgs.append(f"{req.get('id')}: REJECTED - {e}")
    return msgs


def cmd_sync(a):
    """Apply pending model and knowledge requests from the dashboard (Orchestrator-controlled)."""
    while True:
        for m in sync_once():
            print(m, flush=True)
        if not a.watch:
            pend = [f"{r['id']} ({r['type']})" for r in pending_requests() if r.get("type") in ORCHESTRATOR_REQUESTS]
            if pend:
                print(f"waiting for the Orchestrator (gate-decide / story-start): {', '.join(pend)}")
            return
        time.sleep(a.interval)


def cmd_models(a):
    cfg = read_json(P.models)
    rows = [{"agent": ag, **resolve_model(ag)} for ag in AGENTS]
    providers = {k: {"ready": provider_status(v)[0], "status": provider_status(v)[1]} for k, v in cfg["providers"].items()}
    out({"default": cfg["default"], "agents": rows, "providers": providers})


def cmd_wait(a):
    """Read-only: block until the dashboard posts a decision for a gate, or a 'work on next story'."""
    deadline = time.time() + a.timeout
    while time.time() < deadline:
        for r in pending_requests(a.run):
            if (a.gate == "story_next" and r.get("type") == "story_next") or \
                    (r.get("type") == "approval" and r.get("gate") == a.gate):
                out(r)
                return
        time.sleep(a.interval)
    print(f"nothing for {a.gate} after {a.timeout}s - still WAITING (silence is never approval)")
    sys.exit(2)


# --------------------------------------------------------------------------- #
# Read-only views
# --------------------------------------------------------------------------- #
def cmd_status(a):
    d = run_dir(a.run)
    st = read_json(d / "state.json")
    if a.json:
        out(st)
        return
    ok, why = integrity(d)
    print(f"{st['run_id']}  workflow=v{st.get('workflow_version', 1)}  status={st['status']}  "
          f"phase={st['current_phase']}  integrity={'ok' if ok else why}")
    if st.get("waiting"):
        print(f"  WAITING FOR HUMAN: {st['waiting']['reason']}")
    repos = (st["git"].get("repos") or {"app": {"path": st["git"].get("repo"), "blocker": st["git"].get("blocker")}})
    for name, r in repos.items():
        print(f"  repo {name}: {r.get('path')}")
    if st.get("stories"):
        print(f"  current story: {st.get('current_story') or '-'}")
        for sid in st.get("story_order", []):
            s = st["stories"][sid]
            print(f"    {sid:<16} {s['status']:<12} {s.get('priority') or '-':<7} deps={','.join(s['depends_on']) or '-'}  "
                  f"{(s.get('title') or '')[:50]}")
    for sid, label, ph, owner, track in stage_defs(st):
        s = st["stages"].get(sid, {"status": "-", "note": None})
        print(f"  {ph:>3} {label:<32} {s['status']:<20} {(s.get('note') or '')[:64]}")
    for lid, lp in st["loops"].items():
        last = lp["attempts"][-1]["verdict"] if lp["attempts"] else "-"
        print(f"  loop {lid:<34} {lp['status']:<10} attempts={len(lp['attempts'])} fails={lp['fails']}/{lp['allowance']} last={last}")
    for pr in st["git"]["pull_requests"]:
        score = f"{pr['reviews'][-1]['total']}/5" if pr["reviews"] else "-"
        print(f"  {pr['id']:<6} {pr.get('story') or '':<14} {pr.get('repo', 'app')}:{pr['branch']:<30} {pr['status']:<18} score={score}")
    reqs = pending_requests(a.run)
    if reqs:
        print(f"  pending dashboard requests: {', '.join(r['id'] + ' ' + r['type'] for r in reqs)}")


def cmd_list(a):
    for d in sorted(P.runs.glob("factory-run-*")):
        try:
            st = read_json(d / "state.json")
            print(f"{st['run_id']}  v{st.get('workflow_version', 1)}  {st['status']:<18} {st['current_phase']:<4} "
                  f"{st['problem_statement'][:70]}")
        except (FileNotFoundError, ValueError):
            print(f"{d.name}  (unreadable state)")


def cmd_verify(a):
    d = run_dir(a.run)
    ok, why = integrity(d)
    if ok:
        print("integrity ok")
        return
    if not a.rebaseline:
        print(f"INTEGRITY FAILURE: {why}")
        sys.exit(1)
    if not (a.reason or "").strip():
        raise FactoryError("--rebaseline needs --reason quoting the human who authorised it")
    with file_lock(d / ".factory.lock"):
        st = read_json(d / "state.json")
        _commit(d, st, [{"ts": now(), "type": "integrity_rebaselined", "run": a.run, "actor": "orchestrator",
                         "summary": f"State re-baselined after out-of-band edit: {a.reason}", "data": {"reason": a.reason}}])
    print("re-baselined")


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="factoryctl", description="Ctrl+Alt+Build Orchestrator state engine")
    p.add_argument("--root", help="factory root (defaults to the repository containing this file)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def sp(name, fn, help_):
        x = sub.add_parser(name, help=help_)
        x.set_defaults(fn=fn)
        return x

    def human(x):
        x.add_argument("--request", help="dashboard request id")
        x.add_argument("--source", choices=["chat"])
        x.add_argument("--quote", help="the human's exact words in chat")

    x = sp("init", cmd_init, "create a new factory run (separate frontend + backend repositories)")
    x.add_argument("--problem", required=True)
    x.add_argument("--project", help="project key: project-specific lessons are shared only within it")
    x.add_argument("--frontend-repo", help="existing or new path for the frontend repository")
    x.add_argument("--backend-repo", help="existing or new path for the backend repository")
    x.add_argument("--run-id")
    sp("list", cmd_list, "list runs")
    x = sp("status", cmd_status, "show a run")
    x.add_argument("run")
    x.add_argument("--json", action="store_true")
    x = sp("stage", cmd_stage, "set a stage status (orchestrator-owned transitions)")
    x.add_argument("run")
    x.add_argument("stage", choices=STAGE_IDS)
    x.add_argument("status", choices=STAGE_STATUSES)
    x.add_argument("--note")
    x = sp("story-start", cmd_story_start, 'the human\'s "work on next story": select the next eligible story')
    x.add_argument("run")
    x.add_argument("--story", help="a specific story id (must be pending with its dependencies delivered)")
    human(x)
    x = sp("run-close", cmd_run_close, "close the run on the human's instruction (no story in progress)")
    x.add_argument("run")
    human(x)
    x = sp("invoke-start", cmd_invoke_start, "record that an agent invocation starts; prints Agent-tool parameters")
    x.add_argument("run")
    x.add_argument("--agent", required=True, choices=AGENTS)
    x.add_argument("--stages", required=True)
    x.add_argument("--task", required=True)
    x.add_argument("--inputs")
    x.add_argument("--worktree")
    x.add_argument("--repo", choices=REPOS)
    x.add_argument("--loop")
    x.add_argument("--with-lessons", action="store_true", help="attach relevant approved lessons from past runs")
    x = sp("invoke-end", cmd_invoke_end, "record an agent invocation result")
    x.add_argument("run")
    x.add_argument("inv")
    x.add_argument("--status", required=True, choices=["completed", "failed"])
    x.add_argument("--summary")
    x.add_argument("--outputs")
    x.add_argument("--error")
    x.add_argument("--claude-agent-id")
    x.add_argument("--reported-tokens", type=int)
    x.add_argument("--tool-uses", type=int)
    x.add_argument("--duration-ms", type=int)
    x.add_argument("--stage-status", choices=STAGE_STATUSES)
    x = sp("review", cmd_review, "record a design or implementation review verdict")
    x.add_argument("run")
    x.add_argument("--loop", required=True, help="design | impl:<repo>:<branch> (or impl:<branch>)")
    x.add_argument("--reviewer", required=True, choices=AGENTS)
    x.add_argument("--verdict", required=True, help="PASS | CHANGES_REQUIRED | FAIL")
    x.add_argument("--report", required=True)
    x.add_argument("--inv")
    x.add_argument("--summary")
    x = sp("feedback", cmd_feedback, "route clarification / QA-gap feedback between agents")
    x.add_argument("run")
    x.add_argument("--from", dest="frm", required=True)
    x.add_argument("--to", required=True)
    x.add_argument("--topic", required=True)
    x.add_argument("--report", required=True)
    x = sp("feedback-close", cmd_feedback_close, "mark routed feedback as resolved")
    x.add_argument("run")
    x.add_argument("n", type=int)
    x.add_argument("--note", required=True)
    x = sp("gate-request", cmd_gate_request, "stop for the human's delivery approval of the current story")
    x.add_argument("run")
    x.add_argument("gate", choices=HUMAN_GATES)
    x.add_argument("--artifacts", required=True)
    x.add_argument("--summary")
    x = sp("gate-decide", cmd_gate_decide, "record an explicit human decision (story_delivery or escalation:<loop>)")
    x.add_argument("run")
    x.add_argument("gate")
    x.add_argument("--decision", required=True, choices=DECISIONS)
    human(x)
    x.add_argument("--comment")
    x.add_argument("--route", help="stages to mark rework_required on changes")
    x = sp("await", cmd_await, "pause for a human (clarifications, blockers)")
    x.add_argument("run")
    x.add_argument("--reason", required=True)
    x.add_argument("--kind", default="clarification", choices=["clarification", "blocker"])
    x = sp("resume", cmd_resume, "resume after a human answered")
    x.add_argument("run")
    x.add_argument("--note", required=True)
    x = sp("worktree-plan", cmd_worktree_plan, "Git Worktree Manager: create the worktrees the current story's plan needs")
    x.add_argument("run")
    x.add_argument("--file", help="default: implementation/<current story>/tasks.json")
    x = sp("worktree-add", cmd_worktree_add, "Git Worktree Manager: create one isolated worktree + feature branch")
    x.add_argument("run")
    x.add_argument("--branch", required=True)
    x.add_argument("--agent", required=True, choices=list(DEVELOPERS))
    x.add_argument("--repo", choices=REPOS)
    x.add_argument("--stories")
    x.add_argument("--tasks", required=True)
    x.add_argument("--files", help="files this branch owns (overlap detection)")
    x.add_argument("--serialize-after", help="branch that must merge first when files overlap")
    x = sp("worktree-remove", cmd_worktree_remove, "Git Worktree Manager: remove a worktree once it is safe")
    x.add_argument("run")
    x.add_argument("--branch", required=True)
    x.add_argument("--repo", choices=REPOS)
    x.add_argument("--abandon", action="store_true", help="discard an unmerged branch (needs --quote)")
    x.add_argument("--quote")
    x = sp("pr-open", cmd_pr_open, "open a pull request (hosted) or local review request")
    x.add_argument("run")
    x.add_argument("--branch", required=True)
    x.add_argument("--repo", choices=REPOS)
    x.add_argument("--title", required=True)
    x.add_argument("--body-file")
    x = sp("pr-check", cmd_pr_check, "run a mandatory automated check in the PR worktree")
    x.add_argument("run")
    x.add_argument("--pr", required=True)
    x.add_argument("--name", required=True)
    x.add_argument("--cmd", required=True)
    x = sp("pr-review", cmd_pr_review, "record the PR reviewer's 5-point score")
    x.add_argument("run")
    x.add_argument("--pr", required=True)
    x.add_argument("--reviewer", required=True)
    x.add_argument("--scores", required=True, help="requirements=1,quality=1,correctness=1,testing=1,security=1")
    x.add_argument("--open-high", type=int, required=True)
    x.add_argument("--unresolved", type=int, required=True)
    x.add_argument("--report", required=True)
    x.add_argument("--inv")
    x = sp("pr-merge", cmd_pr_merge, "merge a 5/5 PR into its repository's main (Orchestrator only)")
    x.add_argument("run")
    x.add_argument("--pr", required=True)
    x = sp("integrate", cmd_integrate, "build + smoke tests for the current story on both main branches")
    x.add_argument("run")
    x.add_argument("--check", action="append", help="[frontend:|backend:]name=command (default cwd: application/)")
    x = sp("qa-ingest", cmd_qa_ingest, "ingest the current story's final QA results")
    x.add_argument("run")
    x.add_argument("--file", required=True)
    x.add_argument("--report")
    x = sp("usage-collect", cmd_usage, "collect real token usage from subagent transcripts")
    x.add_argument("run", nargs="?")
    x.add_argument("--all", action="store_true")
    x = sp("kb-ingest", cmd_kb_ingest, "validate and store the learning-agent's proposed lessons")
    x.add_argument("run")
    x.add_argument("--file", default="learning/lessons-proposed.json")
    x = sp("kb-list", cmd_kb_list, "list knowledge-base lessons")
    x.add_argument("--status", choices=["proposed", "approved", "deactivated", "deleted"])
    x.add_argument("--all", action="store_true", help="include deleted lessons")
    x.add_argument("--json", action="store_true")
    x = sp("kb-query", cmd_kb_query, "show the lessons an invocation would receive")
    x.add_argument("run")
    x.add_argument("--agent", required=True, choices=AGENTS)
    x.add_argument("--stages", required=True)
    x.add_argument("--task")
    x.add_argument("--limit", type=int, default=5)
    for action in ("approve", "deactivate", "reactivate", "delete"):
        x = sp(f"kb-{action}", cmd_kb_action, f"{action} a lesson (human decision)")
        x.set_defaults(action=action, confirm=None)
        x.add_argument("lesson")
        human(x)
    x = sp("kb-clear", cmd_kb_action, f'clear the knowledge base (needs --confirm "{KB_CONFIRM}")')
    x.set_defaults(action="clear", lesson=None)
    x.add_argument("--confirm", required=True)
    human(x)
    x = sp("inbox", cmd_inbox_list, "list pending dashboard requests")
    x.add_argument("--run")
    x = sp("inbox-apply", cmd_inbox_apply, "apply a dashboard model or knowledge request")
    x.add_argument("request")
    x = sp("inbox-reject", cmd_inbox_reject, "reject a dashboard request")
    x.add_argument("request")
    x.add_argument("--reason", required=True)
    x = sp("sync", cmd_sync, "apply pending model + knowledge requests (use --watch in the background)")
    x.add_argument("--watch", action="store_true")
    x.add_argument("--interval", type=float, default=3)
    sp("models", cmd_models, "show resolved model per agent")
    x = sp("wait", cmd_wait, "block until the dashboard posts a decision (or story_next) - read-only")
    x.add_argument("run")
    x.add_argument("--gate", required=True, help="story_delivery | escalation:<loop> | story_next")
    x.add_argument("--timeout", type=int, default=3600)
    x.add_argument("--interval", type=float, default=3)
    x = sp("verify", cmd_verify, "check state integrity")
    x.add_argument("run")
    x.add_argument("--rebaseline", action="store_true")
    x.add_argument("--reason")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.root:
        set_root(args.root)
    try:
        args.fn(args)
    except FactoryError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
