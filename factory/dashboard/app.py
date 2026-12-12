#!/usr/bin/env python3
"""
Ctrl+Alt+Build Control Dashboard - stdlib only, no installs.

    python factory/dashboard/app.py            # http://127.0.0.1:8765
    python factory/dashboard/app.py --port 9000

What it does
  * READS factory state (workspace/runs/*, factory/config/*, git) and serves it as JSON + a web UI.
  * Streams changes with Server-Sent Events (/api/stream) so the UI updates live.
  * WRITES ONLY requests into workspace/control/inbox/ (human approvals, "work on next story",
    model and knowledge changes). The
    Orchestrator validates and applies them through factoryctl - the dashboard is never a second
    orchestrator and never touches central state.

Security
  * Binds to 127.0.0.1 by default. POSTs need the per-launch token embedded in the served page and
    a same-origin Origin header (CSRF protection). Artifacts are served with a sandboxing CSP so
    agent-generated HTML cannot script the dashboard. Secrets are redacted from every response.
"""
from __future__ import annotations

import argparse
import copy
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import factoryctl as fx  # noqa: E402  (constants + read helpers only; no write commands are called)

STATIC = HERE / "static"
TOKEN = secrets.token_urlsafe(24)
MAX_BODY = 16 * 1024
TEXT_EXT = {".md", ".txt", ".json", ".jsonl", ".log", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".html",
            ".htm", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".sql", ".sh", ".mmd", ".csv", ".xml", ".env.example"}
SECRET_RE = re.compile(
    r"(sk-ant-[A-Za-z0-9_\-]{10,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r"|(?i:(?:api[_-]?key|secret|password|passwd|auth[_-]?token)\s*[:=]\s*['\"]?)[^\s'\"]{8,})")
V1_AGENTS = ["product-manager", "business-analyst", "ui-ux", "product-owner", "qa", "builder", "frontend-developer",
             "backend-developer", "frontend-reviewer", "backend-reviewer", "pull-request-reviewer"]
V2_AGENTS = ["product-discovery", *fx.DISCOVERY_SPECIALISTS, "business-analyst", "ui-ux", "product-ux-reviewer", "qa",
             "builder", "frontend-developer", "backend-developer", "frontend-reviewer", "backend-reviewer",
             "pull-request-reviewer", "learning-agent"]
LEGACY_AGENTS = {"product-manager": "Product Manager (workflow v1)", "product-owner": "Product Owner (workflow v1)",
                 **{s: f"{s.replace('-', ' ').title()} (workflow v2)" for s in fx.DISCOVERY_SPECIALISTS}}
STAGE_LOOPS = {"design_review": lambda k: k == "design",
               "ba_design_review": lambda k: k == "design:ba", "po_design_review": lambda k: k == "design:po",
               "frontend_review": None, "backend_review": None, "pr_review": lambda k: k.startswith("pr:"),
               "integration_verification": lambda k: k == "integration" or k.startswith("integration:"),
               "final_qa": lambda k: k == "qa-final" or k.startswith("qa-final:")}


def redact(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def read_jsonl(path: Path, after: int = 0, limit: int | None = None) -> list[dict]:
    out = []
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if after and e.get("seq", 0) <= after:
                    continue
                out.append(e)
    except FileNotFoundError:
        pass
    return out[-limit:] if limit else out


def git(repo, *args) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=5,
                           encoding="utf-8", errors="replace")
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def iso_ms(ts: str | None):
    t = fx.parse_ts(ts)
    return t.timestamp() * 1000 if t else None


def run_ids() -> list[str]:
    return sorted(p.name for p in fx.P.runs.glob("factory-run-*") if fx.RUN_ID_RE.match(p.name)
                  and (p / "state.json").exists())


# --------------------------------------------------------------------------- #
# Agent catalogue (from the agent Markdown files)
# --------------------------------------------------------------------------- #
def agent_catalog() -> dict:
    out = {}
    for name in fx.AGENTS:
        text = ""
        try:
            text = (fx.P.agents_dir / f"{name}.md").read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        desc = re.search(r"^description:\s*(.+)$", text, re.M)
        resp = re.search(r"## Responsibilities\s*\n(.*?)(?:\n## |\Z)", text, re.S)
        title = re.search(r"^# (.+)$", text, re.M)
        out[name] = {"name": name, "title": title.group(1).strip() if title else name,
                     "description": desc.group(1).strip() if desc else "",
                     "responsibilities": resp.group(1).strip() if resp else ""}
    for name, title_ in LEGACY_AGENTS.items():
        where = ("workflow v3 (the Product Discovery Agent now covers these lenses itself)" if name in fx.DISCOVERY_SPECIALISTS
                 else "workflow v2 (consolidated into the Product Discovery Agent / Product & UX Reviewer)")
        out[name] = {"name": name, "title": title_, "description": f"Retired in {where}. Shown only for archived runs.",
                     "responsibilities": ""}
    return out


def cycle_story(st: dict) -> str | None:
    """The story whose cycle the per-story stages currently show (in progress, or the last one closed)."""
    if st.get("current_story"):
        return st["current_story"]
    started = [s for s in (st.get("stories") or {}).values() if s.get("started_at")]
    return max(started, key=lambda s: s["started_at"])["id"] if started else None


# --------------------------------------------------------------------------- #
# Run view assembly
# --------------------------------------------------------------------------- #
def usage_summary(records: list[dict]) -> dict:
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens", "total_tokens")
    tot = {k: sum(r.get(k) or 0 for r in records) for k in keys}
    costs = [r.get("cost_usd") for r in records]
    tot["calls"] = len(records)
    tot["unpriced_calls"] = sum(1 for c in costs if c is None)
    tot["cost_usd"] = round(sum(costs), 6) if records and tot["unpriced_calls"] == 0 else None
    lat = [r["response_ms"] for r in records if r.get("response_ms") is not None]
    tot["avg_response_ms"] = round(sum(lat) / len(lat)) if lat else None
    return tot


def group_usage(records: list[dict], keyfn) -> list[dict]:
    groups: dict[str, list] = {}
    for r in records:
        groups.setdefault(keyfn(r), []).append(r)
    rows = [{"key": k, **usage_summary(v), "models": sorted({x.get("model") or "?" for x in v})} for k, v in groups.items()]
    return sorted(rows, key=lambda r: -r["total_tokens"])


def agents_view(st: dict, usage: list[dict]) -> list[dict]:
    rows = []
    by_inv = {}
    for r in usage:
        by_inv.setdefault(r["invocation"], []).append(r)
    v = st.get("workflow_version", 1)
    for name in (fx.AGENTS if v >= 3 else V2_AGENTS if v == 2 else V1_AGENTS):
        mine = [i for i in st["invocations"] if i["agent"] == name]
        latest = mine[-1] if mine else None
        recs = [r for i in mine for r in by_inv.get(i["id"], [])]
        reported = [i["reported"]["total_tokens"] for i in mine if i.get("reported") and i["reported"].get("total_tokens") is not None]
        dur = 0
        for i in mine:
            a, b = iso_ms(i["started_at"]), iso_ms(i["ended_at"]) or (time.time() * 1000 if i["status"] == "running" else None)
            if a and b:
                dur += b - a
        reviews = []
        for lid, lp in st["loops"].items():
            if lp["reviewer"] == name or lp["author"] == name:
                for at in lp["attempts"]:
                    reviews.append({"loop": lid, "role": "reviewer" if lp["reviewer"] == name else "author", **at})
        reviews.sort(key=lambda x: x.get("at") or "")
        my_reviews = [x for x in reviews if x["role"] == "reviewer"]
        if latest is None:
            status, result = "pending", None
        else:
            status = latest["status"]
            result = (my_reviews[-1]["verdict"] if my_reviews else
                      ("Running" if status == "running" else ("Done" if status == "completed" else "Failed")))
        try:
            configured = fx.resolve_model(name)
        except Exception as e:  # noqa: BLE001 - surface config errors in the UI
            configured = {"error": str(e)}
        rows.append({
            "agent": name, "status": status, "result": result, "configured_model": configured,
            "models_used": sorted({m for i in mine for m in (i.get("model_actual") or [])}),
            "invocations": [{k: i.get(k) for k in ("id", "stages", "task", "attempt", "status", "started_at", "ended_at",
                                                    "model_requested", "model_source", "model_actual", "inputs",
                                                    "outputs", "summary", "error", "reported", "usage", "worktree", "loop")}
                            for i in mine],
            "current_task": latest["task"] if latest and latest["status"] == "running" else None,
            "attempts": len(mine), "duration_ms": dur or None,
            "usage": usage_summary(recs) if recs else None,
            "reported_tokens": sum(reported) if reported else None,
            "reviews": reviews,
        })
    return rows


def stages_view(st: dict, events: list[dict]) -> list[dict]:
    out = []
    v3 = st.get("workflow_version", 1) >= 3
    story = cycle_story(st) if v3 else None
    for sid, label, phase, owner, track in fx.stage_defs(st):
        s = st["stages"].get(sid) or {"status": "not_started", "started_at": None, "ended_at": None,
                                      "note": "not recorded in this run's state"}
        per_story = v3 and sid in fx.STORY_STAGES
        invs = [i for i in st["invocations"] if sid in i["stages"] and (not per_story or i.get("story") == story)]
        sel = STAGE_LOOPS.get(sid)
        if sid == "frontend_review":
            loops = {k: v for k, v in st["loops"].items() if k.startswith("impl:") and v["author"] == "frontend-developer"}
        elif sid == "backend_review":
            loops = {k: v for k, v in st["loops"].items() if k.startswith("impl:") and v["author"] == "backend-developer"}
        elif sel:
            loops = {k: v for k, v in st["loops"].items() if sel(k)}
        else:
            loops = {}
        if per_story:  # only this story's cycle (earlier stories keep their history in stories[])
            loops = {k: v for k, v in loops.items() if v.get("story") == story}
        attempts = [dict(a, loop=k) for k, v in loops.items() for a in v["attempts"]]
        attempts.sort(key=lambda a: a.get("at") or "")
        out.append({
            "id": sid, "label": label, "phase": phase, "owner": owner, "track": track, **s,
            "story": story if per_story else None,
            "agents": sorted({i["agent"] for i in invs}),
            "invocations": [i["id"] for i in invs],
            "inputs": sorted({p for i in invs for p in i.get("inputs") or []}),
            "outputs": sorted({p for i in invs for p in i.get("outputs") or []}),
            "review": {"attempts": len(attempts), "latest": attempts[-1] if attempts else None,
                       "history": attempts, "loops": {k: {kk: v[kk] for kk in ("status", "fails", "allowance", "limit")}
                                                      for k, v in loops.items()}} if loops or sid in STAGE_LOOPS else None,
            "events": [e for e in events if ((e.get("data") or {}).get("stage") == sid
                       or sid in ((e.get("data") or {}).get("stages") or []))
                       and (not per_story or (e.get("data") or {}).get("story") in (story, None))][-30:],
        })
    return out


def next_story_status(st: dict, d: Path, pending: list[dict]) -> dict:
    """Whether the human can say "work on next story" now, which story the Orchestrator would pick,
    and why not otherwise. Read-only: mirrors factoryctl's own checks (factoryctl decides)."""
    tmp = {"stories": copy.deepcopy(st.get("stories") or {}), "story_order": list(st.get("story_order") or [])}
    try:
        fx.sync_stories(tmp, d)
    except fx.FactoryError:
        pass
    eligible = fx.eligible_stories(tmp)
    blockers = []
    if st.get("workflow_version", 1) < 3:
        blockers.append("archived run from an earlier workflow (read-only)")
    else:
        if st["status"] in ("complete", "failed"):
            blockers.append(f"run is {st['status']}")
        if st.get("current_story"):
            blockers.append(f"{st['current_story']} is still in progress")
        w = st.get("waiting")
        if w and w.get("kind") != "next_story":
            blockers.append(f"waiting for you: {w.get('reason')}")
        if any(i["status"] == "running" for i in st["invocations"]):
            blockers.append("agents are still running")
        blockers += [f"needs {p}" for p in fx.design_ready_problems(st)]
        if not eligible:
            pend = [k for k, v in tmp["stories"].items() if v["status"] == "pending"]
            blockers.append("no eligible story" + (f" ({', '.join(pend)} wait for dependencies)" if pend else ""))
    req = next((r for r in pending if r.get("type") == "story_next"), None)
    return {"can_start": not blockers and not req, "blockers": blockers, "eligible": eligible,
            "next": eligible[0] if eligible else None, "pending_request": req}


def stories_view(st: dict, d: Path, pending: list[dict]) -> dict:
    recs = st.get("stories") or {}
    rows = []
    for x in stories_list(d):
        r = recs.get(x["id"]) or {}
        prs = [p for p in st["git"]["pull_requests"] if p.get("story") == x["id"]]
        qa = r.get("qa") or {}
        rows.append({**x, "status": r.get("status") or "pending", "cycle": r.get("cycle") or 0,
                     "started_at": r.get("started_at"), "delivered_at": r.get("delivered_at") or r.get("closed_at"),
                     "prs": [{"id": p["id"], "repo": p.get("repo"), "status": p["status"],
                              "score": f"{p['reviews'][-1]['total']}/5" if p["reviews"] else None} for p in prs],
                     "qa_verdict": qa.get("verdict"), "qa_summary": qa.get("summary"),
                     "history": r.get("history") or []})
    counts = {k: sum(1 for x in rows if x["status"] == k) for k in ("pending", "in_progress", "delivered", "rejected")}
    return {"current": st.get("current_story"), "cycle_story": cycle_story(st), "rows": rows, "counts": counts,
            "next": next_story_status(st, d, pending)}


def stories_list(d: Path) -> list[dict]:
    data = read_json(d / "stories" / "stories.json", [])
    if isinstance(data, dict):
        data = data.get("stories") or []
    return [{k: x.get(k) for k in ("id", "title", "epic", "priority", "type", "depends_on")}
            for x in data if isinstance(x, dict) and x.get("id")] if isinstance(data, list) else []


def approvals_view(st: dict, pending: list[dict], d: Path) -> list[dict]:
    out = []
    for gate, ap in st["approvals"].items():
        if gate in ("ba_design", "po_design", "final_qa", "design"):
            continue
        item = {"gate": gate, **ap, "pending_request": next((r for r in pending if r.get("type") == "approval"
                                                              and r.get("gate") == gate), None)}
        reviews, issues = [], []
        if gate == "human_scope":
            for sid in ("product_discovery", "brd_preparation", "user_stories"):
                reviews.append({"label": fx.STAGE_LABEL[sid], "status": st["stages"][sid]["status"],
                                "detail": st["stages"][sid].get("note") or "", "report": None})
            item["stories"] = stories_list(d)
            item["selected"] = (st.get("scope") or {}).get("selected_stories") or []
        elif gate == "human_design":  # workflow v1 (archived runs)
            for key, label in (("ba_design", "BA design review"), ("po_design", "Product Owner design review")):
                a = st["approvals"].get(key) or {}
                reviews.append({"label": label, "status": a.get("status"), "detail": f"design v{a.get('design_version') or '-'}",
                                "report": a.get("report")})
            reviews.append({"label": "QA analysis", "status": st["stages"]["qa_analysis"]["status"], "detail": "", "report": None})
        elif gate in ("human_final", "story_delivery"):
            story = ap.get("story") if gate == "story_delivery" else None
            q = st.get("qa") or {}
            if story and q.get("story") != story:
                q = {}
            s = q.get("summary") or {}
            detail = (f"{s.get('passed', 0)}/{s.get('total', 0)} passed · {s.get('failed', 0)} failed · "
                      f"{s.get('blocked', 0)} blocked · {s.get('skipped', 0)} skipped · {s.get('defects', 0)} defects "
                      f"({s.get('defects_open', 0)} open)") if s else ""
            reviews.append({"label": "Final QA", "status": (q.get("verdict") or "-"),
                            "detail": detail, "report": q.get("report") or q.get("results_file")})
            if "design" in st["approvals"]:
                a = st["approvals"]["design"]
                reviews.append({"label": "Product & UX review", "status": a.get("status"),
                                "detail": f"design v{a.get('design_version') or '-'}", "report": a.get("report")})
            for pr in st["git"]["pull_requests"]:
                if story and pr.get("story") != story:
                    continue
                last = pr["reviews"][-1] if pr["reviews"] else {}
                reviews.append({"label": f"{pr['id']} {pr.get('repo', 'app')}:{pr['branch']}", "status": pr["status"],
                                "detail": f"{last.get('total', '-')}/5", "report": last.get("report")})
            runs = [r for r in st["git"]["integration"] if not story or r.get("story") == story]
            if runs:
                last = runs[-1]
                shas = last.get("main_shas") or {"app": last.get("main_sha", "")}
                reviews.append({"label": f"Integration run {last['n']}", "status": "PASS" if last["passed"] else "FAIL",
                                "detail": ", ".join(f"{k} {v[:7]}" for k, v in shas.items()), "report": None})
        elif gate.startswith("escalation:"):
            lp = st["loops"].get(gate.split(":", 1)[1], {})
            for a in lp.get("attempts", []):
                reviews.append({"label": f"Attempt {a['n']}", "status": a["verdict"],
                                "detail": a.get("reviewer", ""), "report": a.get("report")})
        for f in st.get("feedback", []):
            if f.get("status") == "open":
                issues.append(f"Feedback #{f['n']} {f['from']} -> {f['to']}: {f['topic']}")
        for sid, s_ in st["stages"].items():
            if s_["status"] in ("rework_required", "blocked", "failed"):
                issues.append(f"{fx.STAGE_LABEL.get(sid, sid)}: {s_['status'].replace('_', ' ')}"
                              + (f" - {s_['note']}" if s_.get("note") else ""))
        item.update(reviews=reviews, issues=issues)
        out.append(item)
    return out


def git_view(st: dict) -> dict:
    g = st["git"]
    repos_cfg = g.get("repos") or {"app": {"path": g.get("repo"), "main_branch": g.get("main_branch", "main"),
                                           "pr_mode": g.get("pr_mode"), "remote": g.get("remote"),
                                           "blocker": g.get("blocker"), "target": g.get("target")}}
    repos = []
    for name, r in repos_cfg.items():
        log = git(r["path"], "log", "--format=%h%x09%s%x09%cr", "-8", r["main_branch"])
        repos.append({"name": name, **r, "head": git(r["path"], "rev-parse", "--short", r["main_branch"]),
                      "log": [ln.split("\t") for ln in log.splitlines()] if log else []})
    worktrees = []
    for w in g["worktrees"]:
        r = repos_cfg.get(w.get("repo", "app"), {})
        files = git(r.get("path"), "diff", "--name-status", f"{w['base_sha']}...{w['branch']}")
        last = git(r.get("path"), "log", "-1", "--format=%h%x09%s%x09%cr", w["branch"])
        worktrees.append({**w, "repo": w.get("repo", "app"), "latest_commit": last.split("\t") if last else None,
                          "changed_files": [ln.split("\t", 1) for ln in files.splitlines()] if files
                          else w.get("changed_files", [])})
    prs = []
    for pr in g["pull_requests"]:
        loop = st["loops"].get(f"pr:{pr['id']}", {})
        last = pr["reviews"][-1] if pr["reviews"] else None
        blocked = pr["status"] in ("open", "changes_requested") and (last is None or last["total"] < 5 or last["verdict"] != "PASS")
        prs.append({**pr, "repo": pr.get("repo", "app"), "score": f"{last['total']}/5" if last else None,
                    "attempts": len(pr["reviews"]), "blocked_below_5": bool(last) and blocked,
                    "loop": {k: loop.get(k) for k in ("status", "fails", "allowance")}})
    integration = [{**r, "main_shas": r.get("main_shas") or {"app": r.get("main_sha", "")}} for r in g["integration"]]
    return {"repos": repos, "worktrees": worktrees, "pull_requests": prs, "integration": integration,
            "integration_status": st["stages"]["integration_verification"]["status"],
            "all_merged": bool(g["pull_requests"]) and all(p["status"] in ("merged", "closed") for p in g["pull_requests"])}


def qa_view(st: dict, d: Path) -> dict:
    cases = read_json(d / "qa" / "test-cases.json", []) or []
    if isinstance(cases, dict):
        cases = cases.get("test_cases") or []
    results = read_json(d / "qa" / "execution" / "results.json")
    stories = read_json(d / "stories" / "stories.json", []) or []
    by_id = {}
    if results and isinstance(results, dict):
        by_id = {c.get("id"): c for c in results.get("test_cases") or []}
    rows = []
    for c in cases if isinstance(cases, list) else []:
        r = by_id.get(c.get("id"), {})
        rows.append({**{k: c.get(k) for k in ("id", "story", "requirement", "title", "type", "priority")},
                     "status": r.get("status") or "not_run", "evidence": r.get("evidence") or [],
                     "notes": r.get("notes"), "defect": r.get("defect")})
    for cid, r in by_id.items():
        if not any(x["id"] == cid for x in rows):
            rows.append({"id": cid, "story": r.get("story"), "requirement": r.get("requirement"), "title": r.get("title"),
                         "type": None, "priority": None, "status": r.get("status"), "evidence": r.get("evidence") or [],
                         "notes": r.get("notes"), "defect": r.get("defect")})
    per_story = {}
    for r in rows:
        s = per_story.setdefault(r.get("story") or "-", {"story": r.get("story") or "-", "total": 0, "pass": 0,
                                                         "fail": 0, "blocked": 0, "skipped": 0, "not_run": 0})
        s["total"] += 1
        s[r["status"] if r["status"] in s else "not_run"] += 1
    story_ids = [s.get("id") for s in stories if isinstance(s, dict)] if isinstance(stories, list) else []
    covered = {r.get("story") for r in rows}
    return {"summary": (st.get("qa") or {}).get("summary"), "verdict": (st.get("qa") or {}).get("verdict"),
            "tested_commits": (st.get("qa") or {}).get("tested_commits")
            or ({"app": (st.get("qa") or {}).get("tested_commit")} if (st.get("qa") or {}).get("tested_commit") else None),
            "history": (st.get("qa") or {}).get("history") or [],
            "test_cases": rows, "per_story": sorted(per_story.values(), key=lambda x: x["story"]),
            "defects": (results or {}).get("defects") or [] if isinstance(results, dict) else [],
            "stories_total": len(story_ids), "stories_covered": len([s for s in story_ids if s in covered]),
            "analysis_status": st["stages"]["qa_analysis"]["status"]}


def run_view(run_id: str) -> dict:
    d = fx.run_dir(run_id)
    st = read_json(d / "state.json")
    ok, why = fx.integrity(d)
    events = read_jsonl(d / "events.jsonl")
    usage = read_jsonl(d / "usage.jsonl")
    pending = [r for r in fx.pending_requests(run_id)]
    stage_label = fx.STAGE_LABEL
    return {
        "run": {**{k: st.get(k) for k in ("run_id", "problem_statement", "status", "current_phase", "waiting",
                                           "created_at", "updated_at", "design_version", "settings", "project", "scope",
                                           "current_story")},
                "workflow_version": st.get("workflow_version", 1)},
        "integrity": {"ok": ok, "detail": why},
        "stages": stages_view(st, events),
        "stories": stories_view(st, d, pending),
        "agents": agents_view(st, usage),
        "approvals": approvals_view(st, pending, d),
        "knowledge": st.get("knowledge"),
        "loops": st["loops"],
        "feedback": st.get("feedback", []),
        "git": git_view(st),
        "qa": qa_view(st, d),
        "usage": {
            "totals": usage_summary(usage) if usage else None,
            "by_agent": group_usage(usage, lambda r: r["agent"]),
            "by_model": group_usage(usage, lambda r: r.get("model") or "?"),
            "by_stage": group_usage(usage, lambda r: " + ".join(stage_label.get(s, s) for s in r.get("stages") or [])),
            "calls": [{k: r.get(k) for k in ("ts", "agent", "invocation", "attempt", "call", "model", "input_tokens",
                                             "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens",
                                             "total_tokens", "cost_usd", "response_ms", "speed")} for r in usage],
            "invocations_without_usage": [i["id"] for i in st["invocations"] if i["status"] != "running" and not i.get("usage")],
        },
        "pending_requests": pending,
        "events_last_seq": events[-1]["seq"] if events else 0,
    }


def overview() -> dict:
    runs = []
    for rid in run_ids():
        st = read_json(fx.P.runs / rid / "state.json")
        if not st:
            continue
        t = st.get("usage_totals") or {}
        runs.append({"run_id": rid, "problem_statement": st["problem_statement"], "status": st["status"],
                     "current_phase": st["current_phase"], "created_at": st["created_at"], "updated_at": st["updated_at"],
                     "waiting": st.get("waiting"),
                     "active_agents": [i["agent"] for i in st["invocations"] if i["status"] == "running"],
                     "tokens": t.get("total_tokens"), "calls": t.get("calls"), "cost_usd": t.get("cost_usd"),
                     "input_tokens": t.get("input_tokens"), "output_tokens": t.get("output_tokens"),
                     "cache_creation_input_tokens": t.get("cache_creation_input_tokens"),
                     "cache_read_input_tokens": t.get("cache_read_input_tokens"),
                     "stages_completed": sum(1 for s in st["stages"].values() if s["status"] in fx.DONE),
                     "prs_merged": sum(1 for p in st["git"]["pull_requests"] if p["status"] == "merged"),
                     "qa_verdict": (st.get("qa") or {}).get("verdict"), "workflow_version": st.get("workflow_version", 1),
                     "stages_total": len(st["stages"]), "current_story": st.get("current_story"),
                     "stories_total": len(st.get("stories") or {}),
                     "stories_delivered": sum(1 for s in (st.get("stories") or {}).values() if s["status"] == "delivered")})
    priced = [r["cost_usd"] for r in runs if r["tokens"]]
    kb = fx.kb_load()
    return {
        "runs": runs,
        "cards": {"total_runs": len(runs),
                  "active_runs": sum(1 for r in runs if r["status"] == "in_progress"),
                  "completed_runs": sum(1 for r in runs if r["status"] == "complete"),
                  "failed_runs": sum(1 for r in runs if r["status"] == "failed"),
                  "waiting_runs": sum(1 for r in runs if r["status"] == "waiting_for_human"),
                  "total_agents": len(fx.AGENTS),
                  "active_agents": sum(len(r["active_agents"]) for r in runs),
                  "total_tokens": sum(r["tokens"] or 0 for r in runs),
                  "total_cost_usd": round(sum(priced), 6) if priced and all(c is not None for c in priced) else None,
                  "lessons_approved": sum(1 for l in kb["lessons"] if l["status"] == "approved"),
                  "lessons_proposed": sum(1 for l in kb["lessons"] if l["status"] == "proposed")},
        "pending_requests": fx.pending_requests(),
    }


def models_view() -> dict:
    cfg = read_json(fx.P.models, {})
    providers = {}
    for pid, p in (cfg.get("providers") or {}).items():
        ok, why = fx.provider_status(p)
        providers[pid] = {"label": p.get("label"), "models": p.get("models"), "mechanism": p.get("mechanism"),
                          "models_source": p.get("models_source"), "ready": ok, "status": why}
    agents = []
    for a in fx.AGENTS:
        try:
            eff = fx.resolve_model(a)
        except Exception as e:  # noqa: BLE001
            eff = {"error": str(e)}
        agents.append({"agent": a, "override": (cfg.get("agents") or {}).get(a), "effective": eff})
    history = read_jsonl(fx.P.control / "config-events.jsonl")[-30:]
    pending = [r for r in fx.pending_requests() if r.get("type", "").startswith("model")]
    processed = sorted((read_json(p, {}) for p in fx.P.processed.glob("req-*.json")),
                       key=lambda r: r.get("processed_at") or "", reverse=True)[:20]
    return {"providers": providers, "default": cfg.get("default"), "agents": agents, "history": history,
            "pending": pending, "processed": processed, "pricing": read_json(fx.P.pricing, {})}


def knowledge_view(show_deleted: bool = False) -> dict:
    kb = fx.kb_load()
    lessons = [l for l in kb["lessons"] if show_deleted or l["status"] != "deleted"]
    counts = {s_: sum(1 for l in kb["lessons"] if l["status"] == s_) for s_ in ("proposed", "approved", "deactivated", "deleted")}
    return {"version": kb["version"], "updated_at": kb.get("updated_at"), "lessons": lessons, "counts": counts,
            "proposals": kb.get("proposals", []), "categories": fx.KB_CATEGORIES, "confirm_phrase": fx.KB_CONFIRM,
            "history": read_jsonl(fx.P.kb_history)[-80:],
            "pending": [r for r in fx.pending_requests() if str(r.get("type", "")).startswith("kb_")]}


def settings_view() -> dict:
    return {"settings": fx.settings(), "root": str(fx.P.root), "runs_dir": str(fx.P.runs), "inbox": str(fx.P.inbox),
            "transcripts": str(fx.P.transcripts), "pricing": read_json(fx.P.pricing, {}),
            "python": sys.version.split()[0]}


def artifacts(run_id: str) -> list[dict]:
    d = fx.run_dir(run_id)
    skip_names = {"state.json", "events.jsonl", "usage.jsonl", ".factory.lock"}
    out = []
    for p in sorted(d.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(d)
        parts = rel.parts
        if parts[0] == "worktrees" or ".git" in parts or p.name in skip_names or p.suffix == ".tmp":
            continue
        if len(out) >= 3000:
            break
        st = p.stat()
        out.append({"path": rel.as_posix(), "folder": parts[0] if len(parts) > 1 else "(run)",
                    "size": st.st_size, "mtime": st.st_mtime})
    return out


def resolve_artifact(run_id: str, rel: str) -> Path:
    d = fx.run_dir(run_id).resolve()
    p = (d / rel).resolve()
    if not str(p).startswith(str(d) + os.sep) or not p.is_file():
        raise FileNotFoundError(rel)
    parts = p.relative_to(d).parts
    if parts[0] == "worktrees" or ".git" in parts:
        raise FileNotFoundError(rel)
    return p


# --------------------------------------------------------------------------- #
# Request validation (dashboard -> Orchestrator inbox)
# --------------------------------------------------------------------------- #
class BadRequest(Exception):
    pass


def validate_request(body: dict) -> dict:
    t = body.get("type")
    req = {"id": f"req-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:4]}",
           "created_at": fx.now(), "source": "dashboard", "type": t}
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 4000:
        raise BadRequest("comment is too long (max 4000 characters)")
    if t in ("approval", "story_next"):
        run = str(body.get("run") or "")
        if not fx.RUN_ID_RE.match(run) or not (fx.P.runs / run / "state.json").exists():
            raise BadRequest("unknown run")
        st = read_json(fx.P.runs / run / "state.json")
        if st.get("workflow_version", 1) < fx.WORKFLOW_VERSION:
            raise BadRequest("this run was created with an earlier workflow and is read-only")
    if t == "story_next":
        nxt = next_story_status(st, fx.P.runs / run, fx.pending_requests(run))
        if nxt["pending_request"]:
            raise BadRequest('a "work on next story" request is already waiting for the Orchestrator')
        if nxt["blockers"]:
            raise BadRequest("cannot start the next story: " + "; ".join(nxt["blockers"]))
        story = body.get("story")
        if story not in (None, ""):
            if story not in nxt["eligible"]:
                raise BadRequest(f"{story} is not eligible (pending with every dependency delivered): "
                                 f"{', '.join(nxt['eligible'])}")
            req["story"] = story
        req["run"] = run
        if comment:
            req["comment"] = comment
        return req
    if t == "approval":
        gate = str(body.get("gate") or "")
        ap = st["approvals"].get(gate)
        if not ap:
            raise BadRequest("unknown gate")
        if ap.get("status") != "waiting":
            raise BadRequest(f"{gate} is not waiting for a decision (it is {ap.get('status')})")
        decision = body.get("decision")
        if decision not in fx.DECISIONS:
            raise BadRequest("decision must be approve, reject or changes")
        if decision != "approve" and not comment:
            raise BadRequest("reject / request changes needs a comment explaining what to change")
        if any(r.get("type") == "approval" and r.get("gate") == gate for r in fx.pending_requests(run)):
            raise BadRequest("a decision for this gate is already waiting for the Orchestrator")
        req.update(run=run, gate=gate, decision=decision, comment=comment)
        if gate == "story_delivery":
            req["story"] = ap.get("story")
        return req
    if t and t.startswith("kb_"):
        action = t[3:]
        if action not in ("approve", "deactivate", "reactivate", "delete", "clear"):
            raise BadRequest("unsupported knowledge action")
        if action == "clear":
            if body.get("confirm") != fx.KB_CONFIRM:
                raise BadRequest(f'type "{fx.KB_CONFIRM}" to confirm clearing the knowledge base')
            req["confirm"] = fx.KB_CONFIRM
        else:
            lesson = next((l for l in fx.kb_load()["lessons"] if l["id"] == body.get("lesson")), None)
            if not lesson:
                raise BadRequest("unknown lesson")
            allowed = {"approve": ("proposed", "deactivated"), "deactivate": ("approved",),
                       "reactivate": ("deactivated",), "delete": ("proposed", "approved", "deactivated")}[action]
            if lesson["status"] not in allowed:
                raise BadRequest(f"{lesson['id']} is {lesson['status']} - cannot {action}")
            if any(r.get("lesson") == lesson["id"] for r in fx.pending_requests()):
                raise BadRequest("a request for this lesson is already waiting for the Orchestrator")
            req["lesson"] = lesson["id"]
        if comment:
            req["comment"] = comment
        return req
    cfg = read_json(fx.P.models, {})
    if t in ("model_assign", "model_clear"):
        agent = body.get("agent")
        if agent not in fx.AGENTS:
            raise BadRequest("unknown agent")
        req["agent"] = agent
    if t in ("model_assign", "model_default"):
        pid, model = body.get("provider"), body.get("model")
        provider = (cfg.get("providers") or {}).get(pid)
        if not provider:
            raise BadRequest("unknown provider")
        ok, why = fx.provider_status(provider)
        if not ok:
            raise BadRequest(f"provider '{pid}' is not usable: {why}")
        if model not in [m["id"] for m in provider["models"]]:
            raise BadRequest(f"'{model}' is not a supported model of {pid}")
        req.update(provider=pid, model=model)
    if t not in ("model_assign", "model_clear", "model_default", "model_reset"):
        raise BadRequest("unsupported request type")
    if comment:
        req["comment"] = comment
    return req


def write_request(req: dict) -> None:
    fx.P.inbox.mkdir(parents=True, exist_ok=True)
    tmp = fx.P.inbox / f".{req['id']}.tmp"
    tmp.write_text(json.dumps(req, indent=2), encoding="utf-8")
    fx.retry_io(os.replace, tmp, fx.P.inbox / f"{req['id']}.json")


# --------------------------------------------------------------------------- #
# Change detection for Server-Sent Events
# --------------------------------------------------------------------------- #
def fingerprint() -> str:
    parts = []
    for p in [fx.P.models, fx.P.inbox, fx.P.processed, fx.P.kb_file, fx.P.kb_history,
              *fx.P.runs.glob("factory-run-*/state.json"),
              *fx.P.runs.glob("factory-run-*/events.jsonl"), *fx.P.runs.glob("factory-run-*/usage.jsonl")]:
        try:
            s = p.stat()
            parts.append(f"{p}:{s.st_mtime_ns}:{s.st_size}")
        except FileNotFoundError:
            continue
    try:
        parts.append(",".join(sorted(x.name for x in fx.P.inbox.iterdir())))
    except FileNotFoundError:
        pass
    return str(hash("|".join(parts)))


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "CtrlAltBuildDashboard/1.0"

    def log_message(self, fmt, *args):  # keep the console quiet except for errors
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")

    def send_json(self, obj, status=200):
        body = redact(json.dumps(obj, ensure_ascii=False, default=str)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, message):
        self.send_json({"error": message}, status)

    def do_GET(self):  # noqa: C901 - flat router
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        try:
            if path in ("/", "/index.html"):
                html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__FACTORY_TOKEN__", TOKEN)
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                 "connect-src 'self'; frame-ancestors 'none'")
                self.security_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path.startswith("/static/"):
                f = (STATIC / path[len("/static/"):]).resolve()
                if not str(f).startswith(str(STATIC.resolve()) + os.sep) or not f.is_file():
                    return self.send_error_json(404, "not found")
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", (mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                                 + ("; charset=utf-8" if f.suffix in (".js", ".css", ".html") else ""))
                self.send_header("Cache-Control", "no-cache")
                self.security_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/meta":
                self.send_json({"stages": [{"id": s[0], "label": s[1], "phase": s[2], "owner": s[3], "track": s[4]}
                                           for s in fx.STAGES],
                                "stage_labels": fx.STAGE_LABEL, "story_stages": fx.STORY_STAGES,
                                "workflow_version": fx.WORKFLOW_VERSION, "kb_categories": fx.KB_CATEGORIES,
                                "kb_confirm": fx.KB_CONFIRM,
                                "agents": agent_catalog(), "rubric": fx.RUBRIC_LABEL, "statuses": fx.STAGE_STATUSES})
            elif path == "/api/overview":
                self.send_json(overview())
            elif path == "/api/models":
                self.send_json(models_view())
            elif path == "/api/settings":
                self.send_json(settings_view())
            elif path == "/api/knowledge":
                self.send_json(knowledge_view(q.get("deleted") == "1"))
            elif path == "/api/stream":
                self.stream()
            elif m := re.fullmatch(r"/api/runs/(factory-run-\d{3,})", path):
                self.send_json(run_view(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(factory-run-\d{3,})/events", path):
                after = int(q.get("after", "0") or 0)
                self.send_json(read_jsonl(fx.run_dir(m.group(1)) / "events.jsonl", after=after, limit=500))
            elif m := re.fullmatch(r"/api/runs/(factory-run-\d{3,})/artifacts", path):
                self.send_json(artifacts(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(factory-run-\d{3,})/artifact", path):
                self.artifact(m.group(1), q.get("path", ""), q.get("mode", "text"))
            else:
                self.send_error_json(404, "not found")
        except fx.FactoryError as e:
            self.send_error_json(404, str(e))
        except FileNotFoundError:
            self.send_error_json(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def artifact(self, run_id: str, rel: str, mode: str):
        p = resolve_artifact(run_id, rel)
        if mode == "text":
            if p.stat().st_size > 2_000_000:
                return self.send_json({"path": rel, "binary": True, "too_large": True, "size": p.stat().st_size})
            raw = p.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return self.send_json({"path": rel, "binary": True, "size": len(raw)})
            return self.send_json({"path": rel, "binary": False, "text": text, "size": len(raw)})
        body = p.read_bytes()
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if p.suffix.lower() in TEXT_EXT and p.suffix.lower() not in (".html", ".htm"):
            ctype = "text/plain"
            body = redact(body.decode("utf-8", "replace")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        # Agent-generated content is untrusted: opaque origin, no scripts, no network.
        self.send_header("Content-Security-Policy",
                         "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:")
        self.security_headers()
        if mode == "download":
            self.send_header("Content-Disposition", f'attachment; filename="{p.name}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.security_headers()
        self.end_headers()
        last, beat = None, time.time()
        try:
            while True:
                fp = fingerprint()
                if fp != last:
                    self.wfile.write(f"event: change\ndata: {json.dumps({'at': fx.now()})}\n\n".encode())
                    self.wfile.flush()
                    last = fp
                elif time.time() - beat > 15:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    beat = time.time()
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_POST(self):
        url = urlparse(self.path)
        if url.path != "/api/requests":
            return self.send_error_json(404, "not found")
        if self.headers.get("X-Factory-Token") != TOKEN:
            return self.send_error_json(403, "missing or invalid dashboard token - reload the page")
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and urlparse(origin).netloc != host:
            return self.send_error_json(403, "cross-origin request refused")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return self.send_error_json(400, "invalid body size")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise BadRequest("body must be a JSON object")
            req = validate_request(body)
            write_request(req)
        except (ValueError, BadRequest) as e:
            return self.send_error_json(400, str(e))
        self.send_json({"ok": True, "request": req,
                        "note": "Queued. The Orchestrator records it at its next checkpoint "
                                "(or now, if it is waiting on this gate)."}, 201)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ctrl+Alt+Build Control Dashboard")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--root", help="factory root (default: this repository)")
    a = ap.parse_args(argv)
    if a.root:
        fx.set_root(a.root)
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: binding to a non-local interface exposes approvals and model controls on the network.")
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    print(f"Ctrl+Alt+Build dashboard on http://{a.host}:{a.port}  (Ctrl+C to stop)  root={fx.P.root}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
