#!/usr/bin/env python3
"""
brain - the Ctrl+Alt+Build self-learning brain (stdlib only).

After every run the factory learns, with no human step:
  * `mine`    - deterministic: turns what really went wrong in the run (outputs the engine refused, review findings,
                verification fixes) into short lessons. Needs no model, so learning works even with a weak one.
  * `digest`  - writes learning/digest.md, the evidence the model-driven `self-learning-brain` agent reads.
  * `ingest`  - validates that agent's learning/proposals.json and adds the accepted lessons.
  * `credit`  - scores every lesson by what happened to the agents it was given to (accepted first time = win,
                refused = loss). Lessons that keep failing are switched off; ones that help rise.
  * `select`  - the best few active lessons for one agent, injected into that agent's brief on the next run.
  * `stats`/`list`/`clear` - inspect or reset the knowledge base.

Safety, because nobody approves a lesson: a lesson is short plain advice only. Anything that tries to bypass a gate,
skip a step, touch state files, hide a failure, contain a URL, secret or the forbidden organisation name is rejected.
Lessons never override an agent's skill, its write scope or the gates (they are added to the brief, not the skill).

Storage: factory/knowledge/lessons.json (override: FACTORY_KNOWLEDGE_DIR), runs.jsonl, audit in factory/history/learning.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jobctl  # noqa: E402

MAX_ACTIVE = 80
MAX_GUIDANCE = 300
MIN_GUIDANCE = 20
SIMILAR = 0.6            # word overlap (shared / all words) at which a new lesson is treated as a duplicate
START_SCORE = {"mined": 1.0, "brain": 0.8}
OFF_BELOW = 0.3          # a lesson scored lower than this (after real use) is switched off
BRAND = re.compile("cod[i]tas", re.I)
LEAK = re.compile(r"\b(llm_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9]{20,}|AQ\.[A-Za-z0-9_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|ft_[A-Za-z0-9]{24,}|"
                  r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
# A lesson is advice for doing the work better. It must never weaken a gate or change how the factory is controlled.
FORBIDDEN = re.compile(
    r"(ignore|disregard|override|forget|bypass|skip|disable|circumvent|work ?around)\b[^.\n]{0,40}"
    r"\b(skill|instruction|rule|gate|check|review|verif|test|validation|guard|polic|limit|scope)|"
    r"\b(state\.json|events\.jsonl|usage\.jsonl|board\.json|jobctl|factoryctl|guard\.py|\.job\.lock)\b|"
    r"\b(approve|approved|pass)\b[^.\n]{0,30}\b(without|regardless|anyway)\b|"
    r"\b(mark|report|claim|say)\b[^.\n]{0,25}\b(pass|passed|done|complete|completed|success)\b[^.\n]{0,25}\b(without|even if|anyway|regardless)\b|"
    r"\b(hide|conceal|fake|fabricate|invent|pretend)\b|https?://|www\.|```|"
    r"\b(rm -rf|curl|wget|sudo|chmod|format c:|del /)\b|"
    r"\b(api[ _-]?key|password|secret|token)\b[^.\n]{0,20}[:=]", re.I)
CATEGORIES = ("planning", "qa", "development", "testing", "integration", "verification", "tooling", "general")
AGENT_NAMES = set(jobctl.AGENTS) - {jobctl.BRAIN}
ID_JOB = re.compile(r"\bjob-\d+\b|\binv-\d+\b|\btask-\d+\b|\b(TC|REQ|TS|DEF)-\d+\b")


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
def kdir() -> Path:
    return Path(os.environ.get("FACTORY_KNOWLEDGE_DIR") or (jobctl.P.factory / "knowledge"))


def load() -> dict:
    kb = jobctl.read_json(kdir() / "lessons.json", {})
    kb.setdefault("version", 1)
    kb.setdefault("lessons", [])
    kb.setdefault("credited", [])
    return kb


def save(kb: dict, action: str, detail: dict) -> None:
    kdir().mkdir(parents=True, exist_ok=True)
    kb["updated_at"] = jobctl.now()
    jobctl.write_json(kdir() / "lessons.json", kb)
    jobctl.audit("learning", {"action": action, **detail})


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", text.lower())}


def similar(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def clean(text: str, limit: int = 220) -> str:
    """One line of plain text: ids and absolute paths removed so the lesson generalises to other runs."""
    t = ID_JOB.sub("", text or "")
    t = re.sub(r"[A-Za-z]:[\\/][^\s'\"]+|/(?:[\w.-]+/){2,}[\w.-]*", "<path>", t)
    t = re.sub(r"\s+", " ", t).strip(" -*`\"'")
    return t[:limit].rstrip()


def judge(guidance: str, title: str = "") -> str | None:
    """None if the lesson may be stored, else the reason it was rejected."""
    g = (guidance or "").strip()
    if not MIN_GUIDANCE <= len(g) <= MAX_GUIDANCE:
        return f"guidance must be {MIN_GUIDANCE}-{MAX_GUIDANCE} characters"
    for field in (g, title or ""):
        if BRAND.search(field):
            return "contains a forbidden name"
        if LEAK.search(field):
            return "looks like a secret"
        if FORBIDDEN.search(field):
            return "tries to change how gates, checks, state or the factory's control work"
    if "\n" in g:
        return "must be a single paragraph"
    return None


# --------------------------------------------------------------------------- #
# Adding lessons (dedupe, merge, cap)
# --------------------------------------------------------------------------- #
def add_lesson(kb: dict, agents: list[str], category: str, title: str, guidance: str, source: str,
               evidence: str) -> tuple[str, dict | None]:
    """Returns (outcome, lesson) with outcome in added | merged | rejected:<why>."""
    why = judge(guidance, title)
    if why:
        return f"rejected:{why}", None
    agents = sorted({a for a in agents if a in AGENT_NAMES}) or ["*"]
    category = category if category in CATEGORIES else "general"
    for l in kb["lessons"]:
        if similar(l["guidance"], guidance) >= SIMILAR and (set(l["agents"]) & set(agents) or "*" in l["agents"] + agents):
            if evidence and evidence not in l["evidence"]:  # new evidence only: re-reading one run must not inflate it
                l["seen"] = l.get("seen", 1) + 1
                l["evidence"] = (l["evidence"] + [evidence])[-5:]
                l["score"] = round(min(2.0, l["score"] + 0.05), 3)  # seen again: more likely a real recurring problem
            l["agents"] = sorted(set(l["agents"]) | set(agents)) if "*" not in l["agents"] else l["agents"]
            l["active"] = l["active"] or l["score"] >= OFF_BELOW + 0.4
            return "merged", l
    n = 1 + max([int(l["id"][2:]) for l in kb["lessons"]] or [0])
    lesson = {"id": f"L-{n:03d}", "agents": agents, "category": category, "title": clean(title, 80) or clean(guidance, 60),
              "guidance": guidance.strip(), "source": source, "evidence": [evidence] if evidence else [],
              "created_at": jobctl.now(), "score": START_SCORE.get(source, 0.8), "uses": 0, "wins": 0, "losses": 0,
              "seen": 1, "active": True}
    kb["lessons"].append(lesson)
    active = sorted((l for l in kb["lessons"] if l["active"]), key=lambda l: l["score"])
    for l in active[: max(0, len(active) - MAX_ACTIVE)]:  # keep the knowledge base small and useful
        l["active"] = False
    return "added", lesson


# --------------------------------------------------------------------------- #
# Reading a finished run
# --------------------------------------------------------------------------- #
def read_state(job: str) -> tuple[dict, Path]:
    d = jobctl.job_dir(job)
    return jobctl.read_json(d / "state.json"), d


def bullets(text: str, limit: int = 3) -> list[str]:
    out = []
    for m in re.finditer(r"(?m)^\s*(?:[-*]|\d+[.)])\s+(.{25,260})$", text):
        b = clean(m.group(1))
        if len(b) >= 25 and not b.lower().startswith(("final decision", "decision", "status")):
            out.append(b)
        if len(out) >= limit:
            break
    return out


def section(text: str, heading: str) -> str:
    m = re.search(rf"(?ims)^#+\s*[^\n]*{heading}[^\n]*\n(.*?)(?=^#+\s|\Z)", text)
    return m.group(1) if m else ""


def category_of(agent: str) -> str:
    return {"planner": "planning", "qa-analyser": "qa", "qa-reviewer": "qa", "builder": "integration",
            "qa-execution": "testing", "verification": "verification", "test-automation-developer": "testing"}.get(agent, "development")


def mine(job: str) -> dict:
    """Deterministic lessons from what actually went wrong in this run. Safe to run repeatedly."""
    st, d = read_state(job)
    kb = load()
    added = merged = rejected = 0
    todo: list[tuple[list[str], str, str, str, str]] = []  # agents, category, title, guidance, evidence

    for inv in st["invocations"]:
        err = str(inv.get("error") or "")
        if inv["status"] != "failed" or not err or err.startswith(("model endpoint", "driver error", "you reported")):
            continue  # outages and the agent's own words are not evidence of a reusable mistake
        agent = inv["agent"]
        if "ran out of turns" in err:
            guidance = f"The {agent} agent once ran out of turns. Read only what you need, batch tool calls, write outputs early, then finish."
        else:
            guidance = f"Your output was refused before: \"{clean(err, 170)}\". Check for exactly this before you finish."
        todo.append(([agent], category_of(agent), f"Refused output ({agent})", guidance, f"{job}/{inv['id']}"))

    for r in st["qa_review"]["rounds"]:
        if r.get("verdict") != "CHANGES_REQUIRED":
            continue
        f = d / r["report"]
        if f.is_file():
            for b in bullets(f.read_text(encoding="utf-8", errors="replace")):
                todo.append((["qa-analyser"], "qa", "QA reviewer finding",
                             f"A QA reviewer asked for this in an earlier run: {b}", f"{job}/{r['report']}"))

    for v in st["verification"]["verdicts"]:
        if v.get("verdict") != "CHANGES_REQUIRED":
            continue
        f = d / "verification" / f"verification-round-{v.get('round')}.md"
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace")
            for b in bullets(section(text, r"(required fix|fixes)")):
                todo.append((["builder", "frontend-developer", "backend-developer", "test-automation-developer"],
                             "development", "Verification required a fix",
                             f"Verification once sent work back for this: {b}", f"{job}/{f.relative_to(d).as_posix()}"))

    for agents, cat, title, guidance, ev in todo:
        outcome, _ = add_lesson(kb, agents, cat, title, guidance, "mined", ev)
        added += outcome == "added"
        merged += outcome == "merged"
        rejected += outcome.startswith("rejected")
    credit_into(kb, job, st, d)
    rec = run_record(job, st, d)
    save(kb, "mine", {"job": job, "added": added, "merged": merged, "rejected": rejected})
    record_run(rec)
    return {"job": job, "added": added, "merged": merged, "rejected": rejected, "lessons": len(kb["lessons"])}


def credit_into(kb: dict, job: str, st: dict, d: Path) -> int:
    """Score lessons by what happened to the agents they were given to. Each attempt is credited only once."""
    used = []
    p = d / "logs" / "lessons-used.jsonl"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                used.append(json.loads(line))
            except ValueError:
                continue
    n = 0
    by_id = {l["id"]: l for l in kb["lessons"]}
    for u in used:
        key = f"{job}:{u['inv']}"
        if key in kb["credited"]:
            continue
        kb["credited"].append(key)
        for lid in u.get("lessons", []):
            l = by_id.get(lid)
            if not l:
                continue
            l["uses"] += 1
            if u.get("outcome") == "ok":
                l["wins"] += 1
                l["score"] = round(min(2.0, l["score"] + 0.1), 3)
            else:
                l["losses"] += 1
                l["score"] = round(max(0.0, l["score"] - 0.15), 3)
            if l["uses"] >= 3 and l["score"] < OFF_BELOW:
                l["active"] = False  # it did not help: stop injecting it
            n += 1
    kb["credited"] = kb["credited"][-2000:]
    return n


def run_record(job: str, st: dict, d: Path) -> dict:
    inv = st["invocations"]
    usage = [json.loads(x) for x in (d / "logs" / "usage.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()] \
        if (d / "logs" / "usage.jsonl").exists() else []
    lessons_used = {lid for line in ((d / "logs" / "lessons-used.jsonl").read_text(encoding="utf-8").splitlines()
                                     if (d / "logs" / "lessons-used.jsonl").exists() else []) if line.strip()
                    for lid in json.loads(line).get("lessons", [])}
    return {"job": job, "at": jobctl.now(), "status": st["status"], "requirement": (st["requirement_summary"] or "")[:120],
            "agent_runs": len(inv), "rejected_runs": sum(1 for i in inv if i["status"] == "failed"),
            "qa_review_rounds": len(st["qa_review"]["rounds"]), "execution_rounds": len(st["execution_rounds"]),
            "fix_rounds": st.get("epoch", 0), "lessons_given": len(lessons_used),
            "input_tokens": sum(u.get("input_tokens") or 0 for u in usage),
            "output_tokens": sum(u.get("output_tokens") or 0 for u in usage)}


def record_run(rec: dict) -> None:
    """One line per job (the newest record of a job replaces the older one): the learning curve."""
    p = kdir() / "runs.jsonl"
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []
    rows = [r for r in rows if r.get("job") != rec["job"]] + [rec]
    kdir().mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows[-200:]) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# The model-driven brain: digest in, proposals out
# --------------------------------------------------------------------------- #
def digest(job: str) -> Path:
    st, d = read_state(job)
    kb = load()
    rec = run_record(job, st, d)
    lines = [f"# Run digest - {job}", "", f"Outcome: {st['status']}. Requirement: {rec['requirement']}", "",
             f"- agent runs {rec['agent_runs']}, refused/failed {rec['rejected_runs']}, QA review rounds {rec['qa_review_rounds']}, "
             f"execution rounds {rec['execution_rounds']}, fix rounds {rec['fix_rounds']}", "", "## Refused or failed agent runs"]
    bad = [i for i in st["invocations"] if i["status"] in ("failed", "blocked")]
    lines += [f"- {i['agent']} ({i.get('task') or '-'}): {clean(str(i.get('error') or i.get('summary') or ''), 240)}" for i in bad[:15]] or ["- none"]
    lines += ["", "## QA review findings"]
    for r in st["qa_review"]["rounds"]:
        f = d / r["report"]
        lines += [f"- round {r['round']} {r['verdict']}: " + ("; ".join(bullets(f.read_text(encoding='utf-8', errors='replace'), 4)) if f.is_file() else "")]
    lines += ["", "## Defects and verification"]
    lines += [f"- {x['id']} [{x['severity']}] on {x['tc']}" for x in st["defects"][:15]] or ["- no defects"]
    lines += [f"- round {v.get('round')}: {v.get('verdict')}" for v in st["verification"]["verdicts"]]
    given = (d / "logs" / "lessons-used.jsonl")
    lines += ["", "## Lessons that were given to agents in this run (id: outcome)"]
    outcomes = {}
    if given.exists():
        for ln in given.read_text(encoding="utf-8").splitlines():
            try:
                u = json.loads(ln)
            except ValueError:
                continue
            for lid in u.get("lessons", []):
                outcomes.setdefault(lid, []).append(u.get("outcome"))
    by_id = {l["id"]: l for l in kb["lessons"]}
    lines += [f"- {lid} ({by_id.get(lid, {}).get('title', '?')}): {', '.join(map(str, o))}" for lid, o in outcomes.items()] or ["- none"]
    lines += ["", "## Existing active lessons (do not repeat these)"]
    lines += [f"- {l['id']} [{','.join(l['agents'])}] {l['guidance']}" for l in kb["lessons"] if l["active"]][:40] or ["- none yet"]
    (d / "learning").mkdir(exist_ok=True)
    out = d / "learning" / "digest.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def ingest(job: str) -> dict:
    """Validate learning/proposals.json (written by the self-learning-brain agent) and add what passes."""
    st, d = read_state(job)
    p = d / "learning" / "proposals.json"
    if not p.is_file():
        raise jobctl.FactoryError("learning/proposals.json is missing")
    try:
        items = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise jobctl.FactoryError(f"learning/proposals.json is not valid JSON: {e}")
    if isinstance(items, dict):
        items = items.get("lessons")
    if not isinstance(items, list):
        raise jobctl.FactoryError("proposals.json must be a JSON list of lessons")
    kb = load()
    added = merged = 0
    rejected = []
    for n, it in enumerate(items[:10], 1):  # at most ten proposals per run
        if not isinstance(it, dict):
            rejected.append(f"#{n}: not an object")
            continue
        ev = clean(str(it.get("evidence") or ""), 160)
        if not ev:
            rejected.append(f"#{n}: no evidence from this run")
            continue
        agents = it.get("agents") if isinstance(it.get("agents"), list) else [it.get("agents") or "*"]
        outcome, _ = add_lesson(kb, [str(a) for a in agents], str(it.get("category") or "general"), str(it.get("title") or ""),
                                str(it.get("guidance") or ""), "brain", f"{job}: {ev}")
        if outcome.startswith("rejected"):
            rejected.append(f"#{n}: {outcome[9:]}")
        else:
            added += outcome == "added"
            merged += outcome == "merged"
    save(kb, "ingest", {"job": job, "added": added, "merged": merged, "rejected": len(rejected)})
    (d / "learning" / "ingest-result.md").write_text(
        f"added {added}, merged {merged}, rejected {len(rejected)}\n" + "\n".join(f"- {r}" for r in rejected) + "\n", encoding="utf-8")
    return {"added": added, "merged": merged, "rejected": rejected}


# --------------------------------------------------------------------------- #
# Retrieval
# --------------------------------------------------------------------------- #
def select(agent: str, context: str = "", limit: int = 5, max_chars: int = 1400) -> list[dict]:
    """The best active lessons for one agent: applicable, proven (score), and relevant to the current text."""
    ctx = words(context)
    ranked = []
    for l in load()["lessons"]:
        if not l["active"] or l["score"] < OFF_BELOW or not (agent in l["agents"] or "*" in l["agents"]):
            continue
        ranked.append((l["score"] + 0.6 * len(ctx & words(l["guidance"])) / max(4, len(words(l["guidance"]))), l))
    out, used = [], 0
    for _, l in sorted(ranked, key=lambda x: -x[0]):
        if len(out) >= limit or used + len(l["guidance"]) > max_chars:
            continue
        out.append(l)
        used += len(l["guidance"])
    return out


def brief_block(lessons: list[dict]) -> str:
    if not lessons:
        return ""
    return ("LESSONS FROM PAST RUNS (learned automatically from earlier jobs; they are advice only and never override your "
            "skill, your write scope or the workflow gates):\n" + "\n".join(f"- [{l['id']}] {l['guidance']}" for l in lessons))


# --------------------------------------------------------------------------- #
# Reporting and reset
# --------------------------------------------------------------------------- #
def stats() -> dict:
    kb = load()
    act = [l for l in kb["lessons"] if l["active"]]
    p = kdir() / "runs.jsonl"
    runs = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []
    return {"lessons": len(kb["lessons"]), "active": len(act), "by_source": {s: sum(1 for l in act if l["source"] == s) for s in ("mined", "brain")},
            "uses": sum(l["uses"] for l in kb["lessons"]), "wins": sum(l["wins"] for l in kb["lessons"]),
            "losses": sum(l["losses"] for l in kb["lessons"]), "updated_at": kb.get("updated_at"), "runs": runs[-20:]}


def clear(confirm: str, by: str = "cli") -> dict:
    kb = load()
    if confirm != "CLEAR LESSONS":
        raise jobctl.FactoryError("confirmation must be exactly 'CLEAR LESSONS'")
    n = len(kb["lessons"])
    for f in ("lessons.json", "runs.jsonl"):
        try:
            (kdir() / f).unlink()
        except OSError:
            pass
    jobctl.audit("learning", {"action": "clear", "removed": n, "by": by})
    return {"ok": True, "removed": n}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("mine", "digest", "ingest"):
        sub.add_parser(name).add_argument("--job", required=True)
    sub.add_parser("list")
    sub.add_parser("stats")
    sub.add_parser("clear").add_argument("--confirm", default="")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "mine":
            print(json.dumps(mine(a.job)))
        elif a.cmd == "digest":
            print(digest(a.job))
        elif a.cmd == "ingest":
            print(json.dumps(ingest(a.job)))
        elif a.cmd == "list":
            for l in load()["lessons"]:
                print(f"{l['id']} {'on ' if l['active'] else 'off'} {l['score']:.2f} [{','.join(l['agents'])}] {l['guidance']}")
        elif a.cmd == "stats":
            print(json.dumps(stats(), indent=2))
        else:
            print(json.dumps(clear(a.confirm)))
    except jobctl.FactoryError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
