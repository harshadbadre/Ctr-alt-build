#!/usr/bin/env python3
"""
FactoryX dashboard server (workflow v4). Python stdlib only; binds to 127.0.0.1.

Serves ui/static/ and the JSON API described in ui/API.md. Everything shown is read from the job folders
(factory/jobs/<id>/); nothing is estimated. All changes go through `jobctl` (the single authority for state,
deletion and configuration) or start/stop the headless driver (`factoryd.py`).

    python ui/server.py                                  # the project's own jobs
    python ui/server.py --root workspace/demo/root --no-report   # the practice run

Write requests need the per-session ACTION KEY printed in this terminal. It is never sent to the page, so a
page (or an agent running a command on this machine) cannot approve, delete or cancel anything by itself.
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "factory" / "tools"))
import adapters  # noqa: E402
import brain  # noqa: E402
import jobctl  # noqa: E402
import reporter as rep  # noqa: E402

STATIC = HERE / "static"
FACTORYD = REPO / "factory" / "tools" / "factoryd.py"
MAX_FILE = 200_000
HIDDEN = {"state.json", "events.jsonl", ".job.lock"}
STAGE_GLOBS = {"planner": ["requirement.md", "plan.md", "tasks/*.md"], "qa_analysis": ["qa/*.md"],
               "builder": ["build.md", "build/*.md"], "verification": ["verification/*.md", "verification/evidence/*/*"],
               "ship": ["ship.md"]}
WRITE_LOCK = threading.Lock()  # jobctl.main captures stdout: serialise everything that calls it


class ApiError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def iso(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


def seconds(start, end=None):
    a = iso(start)
    if not a:
        return None
    b = iso(end) if end else datetime.now(timezone.utc)
    return round((b - a).total_seconds(), 1) if b else None


def jobs_dir() -> Path:
    return jobctl.P.jobs


def read_state(job: str) -> dict:
    if not jobctl.JOB_RE.match(job or "") or not (jobs_dir() / job / "state.json").exists():
        raise ApiError(404, f"unknown job {job}")
    return jobctl.read_json(jobs_dir() / job / "state.json")


def job_ids() -> list[str]:
    return sorted((p.parent.name for p in jobs_dir().glob("job-*/state.json")), reverse=True)


def usage_rows(job: str) -> list[dict]:
    return rep.read_jsonl(jobs_dir() / job / "logs" / "usage.jsonl")


def agg(rows: list[dict]) -> dict:
    def s(k):
        v = [r.get(k) for r in rows if r.get(k) is not None]
        return sum(v) if v else None
    i, o, c = s("input_tokens"), s("output_tokens"), s("cached_tokens")
    return {"input": i, "output": o, "cached": c, "total": ((i or 0) + (o or 0)) if (i is not None or o is not None) else None,
            "calls": len(rows), "duration_s": round(sum(r.get("duration") or 0 for r in rows), 2)}


def group(rows, key):
    out: dict = {}
    for r in rows:
        out.setdefault(r.get(key) or "unknown", []).append(r)
    return out


def listing(d: Path, rels: list[str]) -> list[dict]:
    seen, out = set(), []
    for pat in rels:
        for p in sorted(d.glob(pat)):
            rel = p.relative_to(d).as_posix()
            if p.is_file() and rel not in seen and p.name not in HIDDEN:
                seen.add(rel)
                out.append({"path": rel, "size": p.stat().st_size,
                            "modified": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")})
    return out[:200]


def driver_alive(job: str, st: dict) -> bool:
    if st["status"] in jobctl.TERMINAL:
        return False
    pid = jobctl.driver_pid(job)
    return bool(pid and jobctl.pid_alive(pid))


def runtime_mode() -> str:
    # runs started from here use the driver, whose default is buildathon mode unless the environment says otherwise
    return os.environ.get("FACTORY_RUNTIME_MODE") or "buildathon"


def task_counts(st: dict) -> dict:
    ws = [w for w in st["worktrees"]]
    return {"total": len(ws), "done": sum(1 for w in ws if w["status"] in ("integrated", "removed")),
            "pending": sum(1 for w in ws if w["status"] in ("active", "completed")),
            "blocked": sum(1 for w in ws if w["status"] in ("conflict", "abandoned"))}


# --------------------------------------------------------------------------- #
# read API
# --------------------------------------------------------------------------- #
def overview() -> dict:
    jobs = []
    for jid in job_ids():
        try:
            st = jobctl.read_json(jobs_dir() / jid / "state.json")
        except (OSError, ValueError):
            continue
        running = [i for i in st["invocations"] if i["status"] == "running"]
        terminal = st["status"] in jobctl.TERMINAL
        jobs.append({
            "id": jid, "status": st["status"], "terminal": terminal, "active": not terminal,
            "stage": st["current_stage"], "stage_label": jobctl.STAGE_LABEL[st["current_stage"]],
            "progress": {"done": sum(1 for v in st["stages"].values() if v["status"] in ("PASSED", "COMPLETED")),
                         "total": len(jobctl.STAGE_IDS)},
            "requirement": st["requirement_summary"], "created_at": st["created_at"], "updated_at": st["updated_at"],
            "driver_alive": driver_alive(jid, st), "tasks": task_counts(st),
            "qa": {"status": st["qa_review"]["status"], "round": st["qa_review"]["round"],
                   "limit": st["qa_review"]["allowance"]},
            "verification": {"status": st["stages"]["verification"]["status"]},
            "ship": {"status": st["stages"]["ship"]["status"]},
            "active_agents": [{"agent": i["agent"], "task": i.get("task"), "model": i.get("actual_model") or i["model_requested"],
                               "started_at": i["started_at"]} for i in running]})
    live = [j for j in jobs if j["active"]]
    return {"now": jobctl.now(), "mode": runtime_mode(), "current": (live or jobs or [{"id": None}])[0]["id"], "jobs": jobs}


def job_detail(job: str) -> dict:
    st, d = read_state(job), jobs_dir() / job
    rows = usage_rows(job)
    by_inv = group(rows, "invocation")
    stages = []
    for sid in jobctl.STAGE_IDS:
        s = st["stages"][sid]
        agents = []
        for i in st["invocations"]:
            if i["stage"] != sid:
                continue
            u = agg(by_inv.get(i["id"], [])) if i["id"] in by_inv else None
            tr = d / "logs" / f"{i['id']}-{i['agent']}.transcript.jsonl"
            agents.append({"invocation": i["id"], "agent": i["agent"], "task": i.get("task"), "status": i["status"],
                           "model": i["model_requested"], "actual_model": i.get("actual_model"),
                           "started_at": i["started_at"], "ended_at": i["ended_at"],
                           "duration_s": seconds(i["started_at"], i["ended_at"]), "summary": i.get("summary"),
                           "error": i.get("error"), "attempt": i.get("attempt"), "round": i.get("round"),
                           "worktree": i.get("worktree"),
                           "tokens": None if not u or u["input"] is None else
                           {"input": u["input"], "output": u["output"], "cached": u["cached"], "total": u["total"]},
                           "transcript": tr.relative_to(d).as_posix() if tr.exists() else None})
        errors = [f"{a['invocation']} {a['agent']}: {a['error']}" for a in agents if a["error"] and a["status"] in ("failed", "interrupted", "cancelled")]
        if s["status"] in ("BLOCKED", "FAILED") and s.get("note"):
            errors.append(f"stage {s['status']}: {s['note']}")
        stages.append({"id": sid, "label": jobctl.STAGE_LABEL[sid], "status": s["status"], "started_at": s["started_at"],
                       "ended_at": s["ended_at"], "duration_s": seconds(s["started_at"], s["ended_at"]), "note": s.get("note"),
                       "agents": agents, "artifacts": listing(d, STAGE_GLOBS[sid]), "errors": errors})
    qa = st["qa_review"]

    def count(rel, pat):
        f = d / rel
        return len(set(re.findall(pat, f.read_text(encoding="utf-8", errors="replace")))) if f.is_file() else 0
    ver = st["verification"]
    totals = None
    if st["execution_rounds"] and (d / "qa" / "test-cases.md").is_file():
        agg_status = jobctl.aggregate(st, d)
        totals = {"total": len(agg_status), "passed": sum(1 for v in agg_status.values() if v == "PASS"),
                  "failed": sum(1 for v in agg_status.values() if v == "FAIL"),
                  "blocked": sum(1 for v in agg_status.values() if v == "BLOCKED"),
                  "not_executed": sum(1 for v in agg_status.values() if v == "NOT_EXECUTED")}
    latest_defects = {x["id"]: x for x in st["defects"]}
    cases = jobctl.aggregate(st, d) if st["execution_rounds"] and (d / "qa" / "test-cases.md").is_file() else {}
    verdict_by_round = {v["round"]: v["verdict"] for v in ver["verdicts"]}
    last_build = {}
    for b in st["builds"]:
        last_build[b["repo"]] = b
    events = [{"ts": e.get("ts"), "type": e.get("type"), "summary": e.get("summary")}
              for e in rep.read_jsonl(d / "events.jsonl")[-60:]]
    return {
        "id": job, "status": st["status"], "requirement": (d / "requirement.original.md").read_text(encoding="utf-8", errors="replace")
        if (d / "requirement.original.md").exists() else st["requirement_summary"],
        "created_at": st["created_at"], "updated_at": st["updated_at"], "epoch": st.get("epoch", 0),
        "blocked": st.get("blocked"), "next": jobctl.next_action(st), "stages": stages,
        "qa": {"scenarios": count("qa/test-scenarios.md", r"\bTS-\d+\b"), "test_cases": count("qa/test-cases.md", r"\bTC-\d+\b"),
               "status": qa["status"], "round": qa["round"], "limit": qa["allowance"],
               "review_rounds": [{"round": r["round"], "verdict": r["verdict"], "report": r["report"], "at": r["at"]}
                                 for r in qa["rounds"]]},
        "builder": {
            "repos": [{"name": n, "path": r["path"], "target_branch": r["target_branch"],
                       "integration_branch": r.get("integration_branch")} for n, r in st["repos"].items()],
            "worktrees": [{"id": w["id"], "repo": w["repo"], "branch": w["branch"], "task": w["task"], "agent": w["agent"],
                           "status": w["status"], "head": (w.get("head") or "")[:7],
                           "commits": [{"sha": c[0], "subject": c[1]} for c in w.get("commits", [])],
                           "files_changed": len(w.get("files", [])), "uncommitted": len(w.get("uncommitted", [])),
                           "path": w["path"], "epoch": w.get("epoch", 0)} for w in st["worktrees"]],
            "builds": [{k: b[k] for k in ("n", "repo", "cmd", "passed", "exit_code", "seconds", "log", "head_sha")}
                       for b in st["builds"]],
            "conflicts": [{"branch": c["branch"], "repo": c["repo"], "files": c["files"], "resolved": c["resolved"]}
                          for c in st["integration_conflicts"]]},
        "verification": {
            "status": st["stages"]["verification"]["status"],
            "build_ok": None if not last_build else all(b["passed"] for b in last_build.values()),
            "totals": totals,
            "rounds": [{"round": r["round"], "counts": r["counts"], "execution_report": r["execution_report"],
                        "defects_report": r["defects_report"], "verdict": verdict_by_round.get(r["round"])}
                       for r in st["execution_rounds"]],
            "defects": [{"id": x["id"], "severity": x["severity"], "tc": x["tc"],
                         "resolved": bool(x["tc"]) and cases.get(x["tc"]) == "PASS", "round": x["round"]}
                        for x in latest_defects.values()],
            "retests": [{"round": x["round"], "report": x["report"]} for x in st["retests"]],
            "exceptions": [{"case": e["case"], "reason": e["reason"]} for e in st["exceptions"]]},
        "ship": ship_info(st, d),
        "logs": listing(d, ["logs/*"]), "events": events}


def ship_info(st: dict, d) -> dict:
    """What Ship did (there is no approval step): merge commits per repository and whether they were pushed."""
    sh = st.get("ship") or {}
    commits = []
    for repo, c in (sh.get("merge_commits") or {}).items():
        push = (sh.get("push") or {}).get(repo) or {}
        commits.append({"repo": repo, "branch": (st["repos"].get(repo) or {}).get("target_branch"), "commit": c,
                        "pushed": bool(push.get("pushed")), "push_note": push.get("reason")})
    return {"status": st["stages"]["ship"]["status"], "at": sh.get("at"), "merge_commits": commits,
            "error": sh.get("error"), "package": "ship.md" if (d / "ship.md").exists() else None}


def learning() -> dict:
    """What the self-learning brain knows (read-only) and the learning curve of past runs."""
    kb = brain.load()
    s = brain.stats()
    lessons = sorted(kb["lessons"], key=lambda l: (not l["active"], -l["score"]))
    return {"summary": {k: s[k] for k in ("lessons", "active", "by_source", "uses", "wins", "losses", "updated_at")},
            "runs": s["runs"],
            "lessons": [{k: l.get(k) for k in ("id", "agents", "category", "title", "guidance", "source", "score", "uses",
                                               "wins", "losses", "seen", "active", "created_at")} for l in lessons[:60]]}


PRICES = None


def price_for(model: str):
    global PRICES
    if PRICES is None:
        try:
            PRICES = jobctl.read_json(jobctl.P.factory / "config" / "pricing.json").get("models", {})
        except (OSError, ValueError):
            PRICES = {}
    return PRICES.get(model)


def tokens(job: str) -> dict:
    read_state(job)
    rows = usage_rows(job)
    if not rows:
        return {"job": job, "available": False, "provider": None, "totals": agg([]), "models": [], "by_agent": [], "by_stage": [],
                "by_subagent": [], "invocations": [], "unreported_calls": 0,
                "cost": {"available": False, "reason": "no model calls have been recorded for this run yet"}}
    t = agg(rows)
    sub = {}
    for r in rows:
        sub.setdefault((r.get("subagent_id") or "?", r.get("agent_id") or "?"), []).append(r)
    inv = {}
    for r in rows:
        inv.setdefault(r.get("invocation") or "?", []).append(r)
    cost_total, priced_all = 0.0, True
    for m, rs in group(rows, "actual_model").items():
        p, a = price_for(m), agg(rs)
        if not p or a["input"] is None or a["output"] is None:
            priced_all = False
            break
        cached = a["cached"] or 0
        cost_total += ((a["input"] - cached) * p["input"] + cached * p.get("cache_read", p["input"]) + a["output"] * p["output"]) / 1e6
    unreported = sum(1 for r in rows if r.get("input_tokens") is None)
    return {
        "job": job, "available": True, "provider": rows[-1].get("provider"), "totals": t,
        "models": [{"model": m, **{k: v for k, v in agg(rs).items() if k != "duration_s"}} for m, rs in group(rows, "actual_model").items()],
        "by_agent": [{"agent": k, **agg(rs)} for k, rs in group(rows, "agent_id").items()],
        "by_stage": [{"stage": k, **agg(rs)} for k, rs in group(rows, "stage").items()],
        "by_subagent": [{"subagent": s, "agent": a, **agg(rs)} for (s, a), rs in sub.items()],
        "invocations": [{"invocation": k, "agent": rs[0].get("agent_id"), "subagent": rs[0].get("subagent_id"),
                         "stage": rs[0].get("stage"), "task": rs[0].get("task_id"), "model": rs[-1].get("actual_model"),
                         **{kk: vv for kk, vv in agg(rs).items()}, "status": rs[-1].get("status"),
                         "timestamp": rs[-1].get("timestamp"), "cost": None} for k, rs in inv.items()],
        "unreported_calls": unreported,
        "cost": ({"available": True, "total_usd": round(cost_total, 4)} if priced_all and not unreported else
                 {"available": False, "reason": "no reliable price list is configured for this model"})}


def read_file(job: str, rel: str) -> dict:
    read_state(job)
    d = (jobs_dir() / job).resolve()
    p = (d / rel).resolve()
    if d not in p.parents or p.name in HIDDEN or not p.is_file():
        raise ApiError(404, "no such file in this job")
    raw = p.read_bytes()
    text = raw[:MAX_FILE].decode("utf-8", errors="replace")
    return {"path": p.relative_to(d).as_posix(), "size": len(raw), "text": adapters.LEAK_RE.sub("***", text),
            "truncated": len(raw) > MAX_FILE}


def settings() -> dict:
    cfg = jobctl.read_json(jobctl.P.models)
    prof_name = "openai-compatible"
    prof = (cfg.get("profiles") or {}).get(prof_name, {})
    s = jobctl.settings()
    default_model = os.environ.get("FACTORY_LLM_MODEL") or ""
    kf = os.environ.get("FACTORY_LLM_API_KEY_FILE")
    key = bool(os.environ.get("FACTORY_LLM_API_KEY") or (kf and Path(kf).expanduser().is_file()
                                                           and Path(kf).expanduser().stat().st_size > 0))
    tf = os.environ.get("FACTORY_TOKEN_FILE")
    floor = bool(os.environ.get("FACTORY_FLOOR_URL") and (os.environ.get("FACTORY_TOKEN") or (tf and Path(tf).expanduser().is_file())))
    over = prof.get("agents") or {}
    return {"runtime_mode": runtime_mode(), "forbidden_models": s.get("forbidden_models") or list(jobctl.DEFAULT_FORBIDDEN),
            "profile": prof_name,
            "endpoint": {"base_url": os.environ.get("FACTORY_LLM_BASE_URL") or None, "key_present": key,
                         "default_model": default_model or None, "floor_configured": floor},
            "agents": [{"agent": a, "model": over.get(a) or default_model or None, "source": "override" if a in over else "default"}
                       for a in jobctl.AGENTS],
            "limits": {"qa_review_rounds": s.get("qa_review_rounds", 3), "verification_rounds": s.get("verification_rounds", 3),
                       "max_agent_attempts": s.get("max_agent_attempts", 3)},
            "pricing": {"available": bool(price_for(default_model))}}


# --------------------------------------------------------------------------- #
# write API
# --------------------------------------------------------------------------- #
class Writer:
    def __init__(self, no_report: bool):
        self.no_report = no_report

    def jc(self, *args) -> str:
        out, err = io.StringIO(), io.StringIO()
        with WRITE_LOCK, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jobctl.main(list(args))
        if code != 0:
            raise ApiError(400, err.getvalue().strip().replace("REFUSED: ", "", 1))
        return out.getvalue()

    def child_env(self) -> dict:
        env = dict(os.environ)
        env["FACTORY_ROOT"] = str(jobctl.P.root)
        env.setdefault("FACTORY_LLM_BASE_URL", "https://tokens.therixai.com/v1")
        env.setdefault("FACTORY_LLM_MODEL", "qwen3-coder-next")
        kf = Path.home() / ".factory" / "llm_key"
        if not env.get("FACTORY_LLM_API_KEY") and not env.get("FACTORY_LLM_API_KEY_FILE") and kf.exists():
            env["FACTORY_LLM_API_KEY_FILE"] = str(kf)
        if self.no_report:
            for k in ("FACTORY_FLOOR_URL", "FACTORY_TOKEN", "FACTORY_TOKEN_FILE"):
                env.pop(k, None)
        return env

    def spawn(self, args: list[str], logname: str):
        logdir = jobctl.P.factory / "logs"
        logdir.mkdir(parents=True, exist_ok=True)
        lf = open(logdir / logname, "ab")
        flags = (0x00000008 | 0x00000200) if os.name == "nt" else 0  # detached: survives closing the dashboard
        extra = ["--no-report"] if self.no_report else []
        return subprocess.Popen([sys.executable, str(FACTORYD), *args, *extra], env=self.child_env(), cwd=str(REPO),
                                stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)

    def next_job_id(self) -> str:
        nums = [int(p.name.split("-")[1]) for p in jobs_dir().glob("job-*") if jobctl.JOB_RE.match(p.name)]
        return f"job-{(max(nums) + 1 if nums else 1):03d}"

    def start(self, body: dict) -> dict:
        req = (body.get("requirement") or "").strip()
        repos = body.get("repos") or []
        cmds = body.get("build_cmds") or {}
        if not req:
            raise ApiError(400, "the requirement is empty")
        if not repos:
            raise ApiError(400, "add at least one repository (name and path)")
        args = []
        for r in repos:
            name, path = (r.get("name") or "").strip(), (r.get("path") or "").strip()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
                raise ApiError(400, f"repository name '{name}' must be lowercase letters, digits, - or _")
            chk = subprocess.run(["git", "-C", path, "rev-parse", "--git-dir"], capture_output=True, text=True) if path else None
            if not chk or chk.returncode != 0:
                raise ApiError(400, f"'{path}' is not a git repository")
            if not (cmds.get(name) or "").strip():
                raise ApiError(400, f"give a build/test command for repository '{name}'")
            args += ["--repo", f"{name}={path}", "--build-cmd", f"{name}={cmds[name].strip()}"]
        with WRITE_LOCK:
            job = self.next_job_id()
            reqfile = jobctl.P.factory / "logs" / f"requirement-{job}.md"
            reqfile.parent.mkdir(parents=True, exist_ok=True)
            reqfile.write_text(req, encoding="utf-8")
            proc = self.spawn(["run", "--requirement-file", str(reqfile), "--job", job, *args], f"driver-{job}.log")
            for _ in range(60):  # wait for the job to exist (or the driver to fail fast)
                if (jobs_dir() / job / "state.json").exists():
                    return {"job_id": job}
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
        tail = ""
        with contextlib.suppress(OSError):
            tail = adapters.LEAK_RE.sub("***", (jobctl.P.factory / "logs" / f"driver-{job}.log").read_text(errors="replace")[-400:])
        raise ApiError(500, "the driver did not start: " + (tail.strip() or "no output"))

    def resume(self, job: str) -> dict:
        st = read_state(job)
        if st["status"] in jobctl.TERMINAL:
            raise ApiError(400, f"{job} is {st['status']}")
        if driver_alive(job, st):
            raise ApiError(400, "the driver is already running")
        if st["status"] == "BLOCKED":
            raise ApiError(400, f"the job is BLOCKED ({(st['blocked'] or {}).get('reason')}): a person must resolve it first")
        self.spawn(["resume", "--job", job], f"driver-{job}.log")
        return {"ok": True}

    def cancel(self, job: str, reason: str) -> dict:
        st = read_state(job)
        if st["status"] in jobctl.TERMINAL:
            raise ApiError(400, f"{job} is already {st['status']}")
        killed = kill_driver(job)
        self.jc("cancel", "--job", job, "--reason", reason or "cancelled from the dashboard")
        return {"ok": True, "driver_stopped": killed}


def kill_driver(job: str) -> bool:
    """Stop the job's driver process - only after checking the PID really is a factoryd process."""
    pid = jobctl.driver_pid(job)
    if not pid or not jobctl.pid_alive(pid):
        return False
    if os.name == "nt":
        q = subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                           capture_output=True, text=True)
        if "factoryd.py" not in (q.stdout or ""):
            return False
        subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True)
    else:
        try:
            if "factoryd.py" not in Path(f"/proc/{int(pid)}/cmdline").read_text():
                return False
            os.kill(int(pid), 15)
        except OSError:
            return False
    (jobs_dir() / job / "logs" / "driver.pid").unlink(missing_ok=True)
    return True


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "FactoryXDashboard"
    protocol_version = "HTTP/1.1"
    writer: Writer
    key: str
    port: int

    def log_message(self, *a):
        pass

    def host_ok(self) -> bool:
        return (self.headers.get("Host") or "") in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def send_json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        p = (STATIC / rel).resolve()
        if STATIC.resolve() not in p.parents or not p.is_file():
            return self.send_json(404, {"error": "not found"})
        data = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (mimetypes.guess_type(p.name)[0] or "application/octet-stream") + "; charset=utf-8"
                         if p.suffix in (".html", ".js", ".css") else (mimetypes.guess_type(p.name)[0] or "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "unexpected Host header"})
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        try:
            if p == "/api/overview":
                return self.send_json(200, overview())
            if p == "/api/settings":
                return self.send_json(200, settings())
            if p == "/api/runs/clear-preview":
                return self.send_json(200, jobctl.plan_clear())
            if p == "/api/learning":
                return self.send_json(200, learning())
            m = re.fullmatch(r"/api/jobs/([^/]+)(?:/(tokens|file|delete-preview))?", p)
            if m:
                job, sub = m.groups()
                if sub == "tokens":
                    return self.send_json(200, tokens(job))
                if sub == "file":
                    return self.send_json(200, read_file(job, (q.get("path") or [""])[0]))
                if sub == "delete-preview":
                    read_state(job)
                    return self.send_json(200, jobctl.plan_delete(job))
                return self.send_json(200, job_detail(job))
            if p.startswith("/api/"):
                return self.send_json(404, {"error": "unknown endpoint"})
            return self.static(p)
        except ApiError as e:
            return self.send_json(e.code, {"error": e.msg})
        except jobctl.FactoryError as e:
            return self.send_json(400, {"error": str(e)})
        except Exception as e:  # a broken job folder must not take the dashboard down
            return self.send_json(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "unexpected Host header"})
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"):
            return self.send_json(403, {"error": "cross-origin request refused"})
        if not hmac.compare_digest(self.headers.get("X-Action-Key") or "", self.key):
            return self.send_json(403, {"error": "missing or wrong action key (it is printed in the terminal where the dashboard was started)"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                raise ApiError(400, "request too large")
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ApiError(400, "body must be a JSON object")
            p, w = urlparse(self.path).path, self.writer
            if p == "/api/runs/start":
                return self.send_json(200, w.start(body))
            if p == "/api/runs/clear":
                return self.send_json(200, run_locked(jobctl.do_clear, body.get("confirm") or "", "dashboard"))
            if p == "/api/learning/clear":
                return self.send_json(200, run_locked(brain.clear, body.get("confirm") or "", "dashboard"))
            if p == "/api/settings/model":
                return self.send_json(200, run_locked(jobctl.set_model, body.get("agent") or "", body.get("model") or None,
                                                      "openai-compatible", "dashboard"))
            m = re.fullmatch(r"/api/jobs/([^/]+)/(resume|cancel|delete)", p)
            if m:
                job, action = m.groups()
                read_state(job)
                if action == "resume":
                    return self.send_json(200, w.resume(job))
                if action == "cancel":
                    return self.send_json(200, w.cancel(job, (body.get("reason") or "")[:200]))
                if action == "delete":
                    return self.send_json(200, run_locked(jobctl.do_delete, job, body.get("confirm") or "", "dashboard"))
            return self.send_json(404, {"error": "unknown endpoint"})
        except ApiError as e:
            return self.send_json(e.code, {"error": e.msg})
        except jobctl.FactoryError as e:
            return self.send_json(400, {"error": str(e)})
        except ValueError:
            return self.send_json(400, {"error": "invalid JSON"})
        except Exception as e:
            return self.send_json(500, {"error": f"{type(e).__name__}: {e}"})


def run_locked(fn, *args):
    with WRITE_LOCK:
        return fn(*args)


def make_server(root: Path | None, port: int, no_report: bool, key: str | None = None):
    if root:
        jobctl.set_root(root)
    Handler.writer = Writer(no_report)
    Handler.key = key or secrets.token_urlsafe(18)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    Handler.port = srv.server_address[1]
    return srv


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--root", help="factory root whose jobs are shown (default: this project)")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--no-report", action="store_true", help="runs started from here never report to Factory Floor")
    a = ap.parse_args(argv)
    srv = make_server(Path(a.root).resolve() if a.root else None, a.port, a.no_report)
    print(f"FactoryX dashboard : http://127.0.0.1:{Handler.port}/")
    print(f"jobs shown from    : {jobs_dir()}")
    print(f"ACTION KEY (paste it in the page when it asks; keep it private): {Handler.key}")
    print("Ctrl+C to stop. Reading is open on this machine; changing anything needs the key.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
