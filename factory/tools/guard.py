#!/usr/bin/env python3
"""
Ctrl+Alt+Build guard - a Claude Code PreToolUse hook (configured in .claude/settings.json).

Enforces the ownership rules in code, not just in prompts:
  * Subagents (any tool call carrying `agent_id`) may not
      - run factoryctl (the Orchestrator's state engine),
      - write factory control files: .claude/, factory/, README.md, workspace/control/,
        the knowledge base (workspace/knowledge/), or any run's state.json / events.jsonl /
        usage.jsonl / config.snapshot.json,
      - (developers) write outside their assigned worktree, push, switch to main,
        manage worktrees or merge PRs.
  * The main session may not hand-edit state.json / events.jsonl / usage.jsonl or the
    knowledge base: those change only through factoryctl.

Reads the hook JSON on stdin; prints a deny decision on stdout or nothing (allow).
Fails open on unexpected input so a malformed event never blocks normal work.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# FACTORY_ROOT lets a headless agent (run by the driver in a scratch factory root) be guarded against that root
ROOT = Path(os.environ.get("FACTORY_ROOT") or Path(__file__).resolve().parents[2]).resolve()
FACTORY_AGENTS = {"product-discovery", "business-analyst", "ui-ux", "product-ux-reviewer", "qa", "builder",
                  "learning-agent", "frontend-developer", "backend-developer", "frontend-reviewer",
                  "backend-reviewer", "pull-request-reviewer"}
DEVELOPERS = {"frontend-developer", "backend-developer"}
# Workflow v4 agents (factory/jobs/<job>/): each may write only the job files matched here.
V4_AGENTS = {"planner", "qa-analyser", "qa-reviewer", "builder", "frontend-developer", "backend-developer",
             "test-automation-developer", "documentation-developer", "qa-execution", "verification",
             "self-learning-brain"}
V4_SCOPE = {
    "planner": r"(requirement\.md|plan\.md|decisions\.md|tasks/[^/]+\.md)",
    "qa-analyser": r"qa/(qa-analysis|test-scenarios|test-cases|traceability-matrix)\.md",
    "qa-reviewer": r"qa/review-round-\d+\.md",
    "builder": r"(build\.md|build/.+)",
    "qa-execution": r"verification/((test-execution|defects|retest)-round-\d+\.md|evidence/.+)",
    "verification": r"verification/(verification-round-\d+|final-verification)\.md",
    "self-learning-brain": r"learning/proposals\.json",
}
V4_DEVS = {"frontend-developer", "backend-developer", "test-automation-developer", "documentation-developer"}
IMMUTABLE_ROUNDS = re.compile(r"(review|test-execution|defects|retest|verification)-round-\d+\.md$")
# Buildathon rule: the organisation name must never appear in the public factory repo (workspace/ holds
# the target application and is not part of it). The pattern does not match its own source text.
BRAND = re.compile("cod[i]tas", re.I)
STATE_FILES = {"state.json", "events.jsonl", "usage.jsonl", "config.snapshot.json", ".factory.lock",
               ".job.lock", ".board.lock", "board.json"}
WRITE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
SHELL_TOOLS = {"Bash", "PowerShell"}
PROTECTED_IN_SHELL = re.compile(r"(state\.json|events\.jsonl|usage\.jsonl|config\.snapshot\.json|board\.json|\.job\.lock|"
                                r"\.factory\.lock|workspace[\\/]+control|workspace[\\/]+knowledge|factory[\\/]+knowledge)", re.I)
DEV_FORBIDDEN_SHELL = [
    (re.compile(r"\bgit\b[^\n;&|]*\bpush\b", re.I), "pushing is done by the Orchestrator when it opens a PR"),
    (re.compile(r"\bgit\b[^\n;&|]*\bworktree\b", re.I), "worktrees are created and removed only by the Orchestrator"),
    (re.compile(r"\bgit\b[^\n;&|]*\b(checkout|switch)\b[^\n;&|]*\bmain\b", re.I), "developers never work on main"),
    (re.compile(r"\bgit\b[^\n;&|]*\bmerge\b[^\n;&|]*\b(main|master)\b", re.I), "developers never merge into or from main"),
    (re.compile(r"\bgit\b[^\n;&|]*\b(branch\s+-D|reset\s+--hard\s+\S*(main|master))", re.I), "destructive git operations are refused"),
    (re.compile(r"\bgh\s+pr\s+(merge|review|create)\b", re.I), "PRs are opened, reviewed and merged through the Orchestrator"),
]


def deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": f"Ctrl+Alt+Build guard: {reason}"}}))
    sys.exit(0)


def norm(p: Path) -> str:
    return os.path.normcase(str(p.resolve()))


def inside(path: Path, parent: Path) -> bool:
    a, b = norm(path), norm(parent)
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def assigned_worktree(agent_id: str) -> Path | None:
    """agent_id -> subagent meta (description 'factory-run-NNN inv-NNN agent') -> state -> worktree."""
    base = Path(os.environ.get("FACTORY_TRANSCRIPTS_DIR") or Path.home() / ".claude" / "projects")
    for meta in base.glob(f"*/*/subagents/agent-{agent_id}.meta.json"):
        try:
            desc = json.loads(meta.read_text(encoding="utf-8")).get("description") or ""
        except (OSError, ValueError):
            continue
        m = re.search(r"(factory-run-\d{3,})\s+(inv-\d{3,})", desc)
        if not m:
            return None
        try:
            state = json.loads((ROOT / "workspace" / "runs" / m.group(1) / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        inv = next((i for i in state.get("invocations", []) if i.get("id") == m.group(2)), None)
        if inv and inv.get("worktree"):
            wt = next((w for w in state["git"]["worktrees"] if w["branch"] == inv["worktree"]), None)
            return Path(wt["path"]) if wt else None
    return None


def assigned_job_worktree(agent_id: str) -> Path | None:
    """agent_id -> subagent meta (description 'job-NNN inv-NNN agent') -> job state -> its worktree.
    A headless agent started by the driver names its worktree directly in FACTORY_WORKTREE."""
    if os.environ.get("FACTORY_WORKTREE"):
        return Path(os.environ["FACTORY_WORKTREE"]).resolve()
    base = Path(os.environ.get("FACTORY_TRANSCRIPTS_DIR") or Path.home() / ".claude" / "projects")
    for meta in base.glob(f"*/*/subagents/agent-{agent_id}.meta.json"):
        try:
            desc = json.loads(meta.read_text(encoding="utf-8")).get("description") or ""
        except (OSError, ValueError):
            continue
        m = re.search(r"(job-\d{3,})\s+(inv-\d{3,})", desc)
        if not m:
            continue
        try:
            state = json.loads((ROOT / "factory" / "jobs" / m.group(1) / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        inv = next((i for i in state.get("invocations", []) if i.get("id") == m.group(2)), None)
        if inv and inv.get("worktree"):
            wt = next((w for w in state["worktrees"] if w["branch"] == inv["worktree"]
                       and w["repo"] == inv.get("repo") and w["status"] != "removed"), None)
            return Path(wt["path"]) if wt else None
    return None


def check_job_write(path: Path, agent_type: str) -> None:
    """Workflow v4: a subagent writes only its own artifacts inside factory/jobs/<job>/, and
    review / execution / verification rounds are never overwritten."""
    jobs = ROOT / "factory" / "jobs"
    rel = Path(os.path.relpath(path.resolve(), jobs.resolve())).parts
    if len(rel) < 2:
        deny("factory/jobs is orchestrator territory")
    inner = "/".join(rel[1:])
    scope = V4_SCOPE.get(agent_type)
    if not scope or not re.fullmatch(scope, inner):
        deny(f"{agent_type or 'this agent'} may not write {inner} - each agent writes only its own artifacts "
             "(see its skill)")
    if IMMUTABLE_ROUNDS.search(inner) and path.exists():
        deny(f"{inner} already exists - earlier rounds are never overwritten; write the next round")


def check_write(path: Path, subagent: bool, agent_type: str, agent_id: str) -> None:
    runs = ROOT / "workspace" / "runs"
    if inside(path, ROOT / "factory") and path.name in STATE_FILES:
        deny(f"{path.name} is central factory state - only jobctl/factoryctl (run by the Orchestrator) writes it")
    if subagent and inside(path, ROOT / "factory" / "jobs") and agent_type in V4_AGENTS:
        check_job_write(path, agent_type)
        return
    if subagent and agent_type in V4_DEVS and not inside(path, runs) and not any(
            inside(path, x) for x in (ROOT / ".claude", ROOT / "factory", ROOT / "README.md")):
        wt = assigned_job_worktree(agent_id)
        if wt is not None and not inside(path, wt):
            deny(f"developers write only inside their assigned worktree {wt}")
        if wt is None and inside(path, ROOT / "workspace" / "worktrees"):
            deny("this invocation has no assigned worktree")
    if inside(path, runs) and path.name in STATE_FILES:
        deny(f"{path.name} is central run state - only factoryctl (run by the Orchestrator) writes it")
    if inside(path, ROOT / "factory" / "knowledge"):
        deny("the knowledge base changes only through the Orchestrator's brain.py (the self-learning-brain proposes "
             "lessons in the run's learning/proposals.json instead; the engine validates them)")
    if inside(path, ROOT / "workspace" / "knowledge"):
        deny("the knowledge base changes only through factoryctl kb-* commands (the learning-agent proposes "
             "lessons in the run's learning/ folder instead)")
    if not subagent:
        return
    for protected in (ROOT / ".claude", ROOT / "factory", ROOT / "workspace" / "control", ROOT / "README.md"):
        if inside(path, protected):
            deny(f"{protected.relative_to(ROOT)} is factory control territory - only the Orchestrator changes it")
    if agent_type in DEVELOPERS and inside(path, runs):
        wt = assigned_worktree(agent_id)
        rel = Path(os.path.relpath(path.resolve(), runs.resolve())).parts
        if len(rel) > 1 and rel[1] in ("app", "application"):
            deny("main checkouts (application/<repo>, app/) are never edited directly - work only in your "
                 "assigned worktree")
        if wt is not None and len(rel) > 1 and rel[1] == "worktrees" and not inside(path, wt):
            deny(f"you may only write inside your assigned worktree {wt}")


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    tool = event.get("tool_name") or ""
    tin = event.get("tool_input") or {}
    agent_id = event.get("agent_id") or ""
    agent_type = event.get("agent_type") or os.environ.get("FACTORY_AGENT", "")
    subagent = bool(agent_id) or bool(os.environ.get("FACTORY_AGENT"))  # headless agents are identified by env
    cwd = Path(event.get("cwd") or os.getcwd())

    if tool in WRITE_TOOLS and tin.get(WRITE_TOOLS[tool]):
        p = Path(tin[WRITE_TOOLS[tool]])
        p = p if p.is_absolute() else cwd / p
        if inside(p, ROOT) and not any(inside(p, ROOT / x) for x in ("workspace", "factory/jobs")):
            text = " ".join([str(tin.get("content") or ""), str(tin.get("new_string") or ""), p.name]
                            + [str(e.get("new_string") or "") for e in (tin.get("edits") or []) if isinstance(e, dict)])
            if BRAND.search(text):
                deny("the organisation name must never appear in the factory repository (file names, code, docs, "
                     "prompts, config) - buildathon rule; reword it")
        check_write(p, subagent, agent_type, agent_id)
    elif tool in SHELL_TOOLS and BRAND.search(tin.get("command") or "") and re.search(r"(^|[^A-Za-z0-9_])git([^A-Za-z0-9_]|$)", tin.get("command") or ""):
        deny("the organisation name must not appear in commit messages, git names/emails or remotes of the "
             "factory repository - buildathon rule")
    elif tool in SHELL_TOOLS and subagent:
        cmd = tin.get("command") or ""
        if "factoryctl" in cmd or "jobctl" in cmd:
            deny("factoryctl/jobctl is the Orchestrator's state engine - report results back instead of recording them")
        if PROTECTED_IN_SHELL.search(cmd):
            deny("shell commands may not touch central run state or the dashboard inbox")
        if agent_type in DEVELOPERS | V4_DEVS:
            for rx, why in DEV_FORBIDDEN_SHELL:
                if rx.search(cmd):
                    deny(why)
        if re.search(r"\bgh\s+pr\s+merge\b", cmd):
            deny("only the Orchestrator authorises merges")


if __name__ == "__main__":
    main()
