#!/usr/bin/env python3
"""
factoryd - the headless Ctrl+Alt+Build driver (stdlib only). No Claude session is needed to run a job.

It is the orchestrator as code: it walks the five stages through `jobctl` (the single authority for
state and gates), runs each agent with the OpenAI-compatible adapter using that agent's skill as its
operating procedure, and reports to Factory Floor from a timer thread. Everything is decided from the
job's recorded state on every iteration, so a killed process simply continues with `resume`.

    factoryd.py run "<requirement>" --repo app=/path/to/repo --build-cmd "app=pnpm install && pnpm test"
    factoryd.py resume --job job-001 --repo app=/path/to/repo --build-cmd "..."
    factoryd.py status --job job-001

Environment:  FACTORY_LLM_BASE_URL, FACTORY_LLM_API_KEY, FACTORY_LLM_MODEL   (the model; never stored)
              FACTORY_FLOOR_URL, FACTORY_TOKEN                               (Factory Floor; never stored)
Exit codes:   0 job COMPLETED (shipped) | 4 BLOCKED | 5 configuration error

Buildathon mode (default) refuses a Claude-family model before any call. There is no human step: once
Verification PASSED the driver runs `jobctl ship`, which re-checks the gate, merges to the target branch
and commits under the factory identity (push only when FACTORY_SHIP_PUSH=1).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adapters  # noqa: E402
import brain  # noqa: E402  (self-learning brain: lessons from every run)
import github  # noqa: E402  (clone / issues / authenticated push)
import guard  # noqa: E402  (shared write scopes / forbidden-command rules)
import jobctl  # noqa: E402
import reporter as rep  # noqa: E402

DEV = jobctl.DEV_AGENTS
LENIENT = {"qa-execution", "verification", "qa-reviewer"}  # the report FILE decides; a failing test is a result
PROFILE = "openai-compatible"


class DriverError(Exception):
    pass


class Refused(DriverError):
    """jobctl refused a command (REFUSED: ...)."""


class Blocked(DriverError):
    """Human intervention is needed."""


def skill_text(agent: str) -> tuple[str, list[str]]:
    md = (jobctl.P.root / ".claude" / "agents" / f"{agent}.md").read_text(encoding="utf-8")
    skill = re.search(r"skills:\s*\n\s*-\s*(\S+)", md).group(1)
    tools = [t.strip() for t in re.search(r"(?m)^tools:\s*(.+)$", md).group(1).split(",")]
    body = (jobctl.P.root / ".claude" / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    return re.sub(r"(?s)^---.*?---\s*", "", body, count=1), tools


SNAPSHOT_SKIP = re.compile(r"(^|/)(node_modules|dist|build|coverage|\.git|__pycache__|\.venv|\.next)/"
                           r"|\.(lock|png|jpe?g|gif|ico|svg|pdf|zip|woff2?|ttf|exe|dll|so|pyc|map|min\.js)$"
                           r"|(^|/)(pnpm-lock\.yaml|package-lock\.json|yarn\.lock|\.env[^/]*|.*\.pem|.*\.key)$", re.I)
SNAPSHOT_FIRST = re.compile(r"(^|/)(README|package\.json|pyproject\.toml|tsconfig\.json|docker-compose)[^/]*$", re.I)


def repo_snapshot(path: str, budget: int | None = None, per_file: int = 1800, max_names: int = 150) -> str:
    """A compact, secret-free picture of a git repository: the tracked file list plus the head of small text files
    (manifests and READMEs first), within a character budget (FACTORY_SNAPSHOT_CHARS, default 7000)."""
    budget = budget or int(os.environ.get("FACTORY_SNAPSHOT_CHARS") or 7000)
    try:
        r = subprocess.run(["git", "-C", str(path), "ls-files"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0:
        return ""
    files = [f for f in r.stdout.splitlines() if f and not SNAPSHOT_SKIP.search(f)]
    if not files:
        return ""
    more = len(files) - max_names
    out = [f"FILES ({len(files)} tracked): " + ", ".join(files[:max_names]) + (f", ... +{more} more" if more > 0 else "")]
    used = 0

    def order(f):
        p = Path(path) / f
        try:
            return (0 if SNAPSHOT_FIRST.search(f) else 1, p.stat().st_size)
        except OSError:
            return (2, 0)

    for f in sorted(files, key=order):
        p = Path(path) / f
        try:
            if not 0 < p.stat().st_size <= 24000:
                continue
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text = adapters.LEAK_RE.sub("***", text)
        block = f"--- {f}" + (" (first part)" if len(text) > per_file else "") + "\n" + text[:per_file].rstrip()
        if used + len(block) > budget:
            continue
        out.append(block)
        used += len(block)
    return "\n".join(out)


class Driver:
    def __init__(self, job: str | None, adapter, reporter=None, repos=None, build_cmds=None, max_turns=40,
                 parallel=2, sleep=time.sleep, log=print):
        self.job, self.adapter, self.reporter = job, adapter, reporter
        if hasattr(adapter, "on_event"):  # the adapter reports a switch to its fallback model
            adapter.on_event = lambda m: self.log(f"  {m}")
        self.repos, self.build_cmds = repos or {}, build_cmds or {}
        self.max_turns, self.parallel, self.sleep, self.log = max_turns, parallel, sleep, log
        self.conflict_tries: dict[str, int] = {}
        self.repairs: dict[str, int] = {}
        self.dev_feedback: dict[str, str] = {}
        self.blocked_once: dict[str, int] = {}
        self.send_done = True
        self.profile = "claude-code" if getattr(adapter, "name", "") == "claude-code" else PROFILE

    # ------------------------------------------------------------------ jobctl access (main thread only)
    def jc(self, *args) -> str:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jobctl.main(list(args))
        if code != 0:
            raise Refused(err.getvalue().strip().replace("REFUSED: ", "", 1))
        return out.getvalue()

    def jcj(self, *args):
        return json.loads(self.jc(*args))

    @property
    def jdir(self) -> Path:
        return jobctl.job_dir(self.job)

    def state(self) -> dict:
        return jobctl.read_json(self.jdir / "state.json")

    def notify(self):
        if self.reporter:
            self.reporter.notify()

    # ------------------------------------------------------------------ sandbox rules (mirror the guard hook)
    def write_check(self, agent: str, worktree: Path | None):
        job_dir = self.jdir.resolve()

        def check(p: Path) -> str | None:
            p = p.resolve()
            if agent in DEV:
                if not worktree or not (p == worktree or worktree in p.parents):
                    return "developers write only inside their assigned worktree"
                if ".git" in p.relative_to(worktree).parts:
                    return "never write inside .git"
                return None
            if job_dir not in p.parents:
                return f"{agent} may write only inside the job folder"
            rel = p.relative_to(job_dir).as_posix()
            scope = guard.V4_SCOPE.get(agent)
            if not scope or not re.fullmatch(scope, rel):
                return f"{agent} may not write {rel} - each agent writes only its own artifacts (see your skill)"
            m = guard.IMMUTABLE_ROUNDS.search(rel)
            if m and p.exists() and self.round_recorded(rel):
                return f"{rel} was already recorded - earlier rounds are never overwritten; write the next round"
            return None
        return check

    def round_recorded(self, rel: str) -> bool:
        st = self.state()
        n = int(re.search(r"-(\d+)\.md$", rel).group(1))
        if "review-round" in rel:
            return n <= st["qa_review"]["round"]
        if "verification-round" in rel:
            return n <= len(st["verification"]["verdicts"])
        if "retest-round" in rel:
            return n + 1 <= len(st["execution_rounds"])
        return n <= len(st["execution_rounds"])  # test-execution / defects

    def shell_check(self, agent: str):
        def check(cmd: str) -> str | None:
            if re.search(r"factoryctl|jobctl|factoryd", cmd):
                return "the state engine is the orchestrator's - report results in your AGENT REPORT instead"
            if guard.PROTECTED_IN_SHELL.search(cmd):
                return "shell commands may not touch central state, logs of other agents or the dashboard inbox"
            has_git = re.search(r"(^|[^A-Za-z0-9_])git([^A-Za-z0-9_]|$)", cmd)
            if guard.BRAND.search(cmd) and has_git:
                return "that name must not appear in commit messages, git names/emails or remotes"
            if agent in DEV:
                for rx, why in guard.DEV_FORBIDDEN_SHELL:
                    if rx.search(cmd):
                        return why
            elif has_git and re.search(r"git[^\n;&|]*\b(commit|push|merge|checkout|switch|reset|rebase|add|stash)\b", cmd):
                return f"{agent} must not change git state"
            return None
        return check

    # ------------------------------------------------------------------ one agent invocation
    def brief(self, agent: str, task: str, lines: list[str], feedback: str | None) -> str:
        head = [f"AGENT: {agent}", f"JOB: {self.job}", f"JOB_DIR: {self.jdir.resolve()}", f"TASK: {task}",
                "(relative artifact paths below, like qa/test-cases.md, are relative to JOB_DIR - not to your working directory)"]
        text = "\n".join(head + lines) + ("\n\nYOUR PREVIOUS ATTEMPT WAS REJECTED. Fix exactly this and finish:\n"
                                          + feedback if feedback else "")
        return text + ("\n\nFollow your skill exactly (including its Brevity rule: short documents, few tool calls, no padding). "
                       "Use only your tools. When you need several independent tool calls (for example writing all of "
                       "your output files), make them TOGETHER in one turn - one call per turn is slow. "
                       "Your final message must be the AGENT REPORT.")

    def inline_inputs(self, patterns: list[str], budget: int | None = None, per_file: int = 3500) -> list[str]:
        """Put the agent's small input files straight into its brief. A model call costs seconds (or a rate-limit wait)
        and every `read_file` is a call, so an agent that must first read five files spends most of its time reading.
        `latest:<glob>` inlines only the newest match. Files over `per_file` are cut and the agent told to read the rest."""
        budget = budget or int(os.environ.get("FACTORY_INLINE_CHARS") or 12000)
        out, used = [], 0
        for pat in patterns:
            latest = pat.startswith("latest:")
            files = sorted(p for p in self.jdir.glob(pat.removeprefix("latest:")) if p.is_file())
            for p in (files[-1:] if latest else files):
                rel = p.relative_to(self.jdir).as_posix()
                text = adapters.LEAK_RE.sub("***", p.read_text(encoding="utf-8", errors="replace"))
                block = f"--- INPUT FILE {rel} ---\n{text[:per_file].rstrip()}" + \
                        (f"\n...[cut here: read {rel} for the rest]" if len(text) > per_file else "")
                if used + len(block) > budget:
                    out.append(f"(not inlined - read it yourself if you need it: {rel})")
                    continue
                out.append(block)
                used += len(block)
        if not out:
            return []
        return ["INPUT FILES (already read for you - do NOT read them again; open another file only if you must):", *out,
                "END OF INPUT FILES"]

    def begin(self, agent: str, task: str, wt: dict | None = None) -> dict:
        args = ["invoke-start", "--job", self.job, "--agent", agent, "--task", task, "--profile", self.profile]
        if wt:
            args += ["--worktree", wt["branch"], "--repo", wt["repo"]]
        info = self.jcj(*args)
        return {"inv": info["invocation"], "model": info["model"], "agent": agent, "task": task, "wt": wt,
                "worktree_path": info.get("worktree_path"), "stage": self.state()["current_stage"]}

    def workdir(self, ctx: dict) -> Path:
        if ctx["worktree_path"]:
            return Path(ctx["worktree_path"])
        st = self.state()
        if ctx["agent"] in ("qa-execution", "verification"):
            paths = [r["integration_path"] for r in st["repos"].values() if r.get("integration_path")]
            if paths:
                return Path(paths[0])
        return self.jdir

    def work(self, ctx: dict, brief: str) -> dict:
        """Run the model. Thread-safe: touches no jobctl state."""
        agent = ctx["agent"]
        brief = self.with_lessons(ctx, brief)
        system_body, agent_tools = skill_text(agent)
        system = (f"You are the Ctrl+Alt+Build {agent} agent. Your complete operating procedure follows; it is the single "
                  "source of truth for what you may read, write and report.\n"
                  "You work through function tools only (read_file, list_files, search, write_file, edit_file, "
                  "run_command - whichever you are given). Relative paths are relative to your working directory.\n"
                  "Never ask a question and wait: if something is missing, report BLOCKED with the exact question.\n\n"
                  + system_body)
        wd = self.workdir(ctx)
        wt_path = Path(ctx["worktree_path"]).resolve() if ctx["worktree_path"] else None
        st = self.state()
        roots = [self.jdir] + [r["path"] for r in st["repos"].values()] + \
                [r["integration_path"] for r in st["repos"].values() if r.get("integration_path")] + \
                [Path(p) for p in self.repos.values()]
        ident = jobctl.settings().get("git_identity") or {"name": "Ctrl+Alt+Build", "email": "ctrl-alt-build@users.noreply.invalid"}
        env = {"GIT_AUTHOR_NAME": ident["name"], "GIT_AUTHOR_EMAIL": ident["email"],
               "GIT_COMMITTER_NAME": ident["name"], "GIT_COMMITTER_EMAIL": ident["email"]}
        env.update(self.agent_env(ctx))
        box = adapters.Sandbox(wd, roots, self.write_check(agent, wt_path), self.shell_check(agent), env,
                               secrets=[os.environ.get(k) for k in adapters.SECRET_ENV])
        log = self.jdir / "logs" / f"{ctx['inv']}-{agent}.transcript.jsonl"
        return self.adapter.run_agent(agent=agent, model=ctx["model"], system=system, brief=brief, sandbox=box,
                                      tool_names=adapters.tools_for(agent_tools), max_turns=self.turns_for(agent),
                                      transcript=log,
                                      extra={"worktree": str(wt_path) if wt_path else None,
                                             "job_dir": str(self.jdir.resolve()), "root": str(jobctl.P.root)})

    def record_usage(self, ctx: dict, res: dict) -> None:
        path = self.jdir / "logs" / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for u in res["usage"]:
                f.write(json.dumps({"run_id": self.job, "task_id": ctx["task"], "agent_id": ctx["agent"],
                                    "subagent_id": ctx["wt"]["branch"] if ctx["wt"] else ctx["inv"],
                                    "stage": ctx["stage"], "provider": self.profile, "actual_model": u["model"],
                                    "input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"],
                                    "cached_tokens": u["cached_tokens"], "timestamp": jobctl.now(),
                                    "duration": u["duration"], "status": u["status"], "cost": None,
                                    "invocation": ctx["inv"]}) + "\n")

    TURN_FACTOR = {"qa-execution": 3, "verification": 2, "qa-analyser": 2}  # agents whose work is many small steps, not one coding task

    def turns_for(self, agent: str) -> int:
        """Turn limit for one agent run: the base limit, scaled up for agents that execute many test cases or read many documents."""
        return int(self.max_turns * self.TURN_FACTOR.get(agent, 1))

    def agent_env(self, ctx: dict) -> dict:
        """Extra environment for one agent. FACTORY_TEST_DB_TEMPLATE (e.g. postgres://u:p@localhost:5432/app_{name}_test) gives each
        developer its OWN test database, named after its branch, so developers running the repository's database tests at the same
        time (--parallel 2) cannot reset each other's data."""
        tpl = os.environ.get("FACTORY_TEST_DB_TEMPLATE")
        wt = ctx.get("wt")
        if not tpl or not wt or "{name}" not in tpl:
            return {}
        slug = re.sub(r"[^a-z0-9]+", "_", str(wt["branch"]).lower()).strip("_")[:40] or "dev"
        return {"TEST_DATABASE_URL": tpl.replace("{name}", slug)}

    def with_lessons(self, ctx: dict, brief: str) -> str:
        """Add the best lessons learned in earlier runs to this agent's brief (advice only; never touches the skill)."""
        ctx["lessons"] = []
        if ctx["agent"] == jobctl.BRAIN or os.environ.get("FACTORY_LEARNING", "1") == "0":
            return brief
        try:
            lessons = brain.select(ctx["agent"], f"{ctx['task']} {self.state()['requirement_summary']}")
        except Exception as e:  # learning must never stop a run
            self.log(f"  (lessons unavailable: {type(e).__name__})")
            return brief
        ctx["lessons"] = [l["id"] for l in lessons]
        return brief + ("\n\n" + brain.brief_block(lessons) if lessons else "")

    def note_lessons(self, ctx: dict, outcome: str) -> None:
        if not ctx.get("lessons"):
            return
        p = self.jdir / "logs" / "lessons-used.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"inv": ctx["inv"], "agent": ctx["agent"], "lessons": ctx["lessons"], "outcome": outcome,
                                "at": jobctl.now()}) + "\n")

    def finish(self, ctx: dict, res: dict | None, outputs: list[str], error: str | None = None) -> str | None:
        outcome = "rejected"
        try:
            reason = self._finish(ctx, res, outputs, error)
            outcome = "ok" if reason is None else "rejected"
            return reason
        finally:
            self.note_lessons(ctx, outcome)

    def _finish(self, ctx: dict, res: dict | None, outputs: list[str], error: str | None = None) -> str | None:
        """Close the invocation in jobctl. Returns None on success, else the reason (for the retry feedback)."""
        agent, inv = ctx["agent"], ctx["inv"]
        model = ctx["model"]
        if res is not None:
            self.record_usage(ctx, res)
        status, reason, summary = "completed", None, ""
        if res is None:
            status, reason = "failed", error
        elif not res["finished"]:
            status, reason = "failed", "you ran out of turns before finishing; work faster and end with the AGENT REPORT"
        else:
            report = adapters.parse_report(res["text"])
            summary = report["summary"] or ""
            if report["status"] is None:
                status, reason = "failed", "your final message had no AGENT REPORT with a status line"
            elif agent in LENIENT:
                status = "completed"
            elif report["status"] == "PASS":
                status = "completed"
            elif report["status"] == "BLOCKED" and agent in DEV and self.blocked_once.get(ctx["task"], 0) < 1:
                # an unattended run must not stop because a developer could not find a file: retry once with guidance
                self.blocked_once[ctx["task"]] = self.blocked_once.get(ctx["task"], 0) + 1
                status, reason = "failed", (f"you reported BLOCKED ({summary}). Your task file and inputs are inlined in the "
                                            "brief and listed with ABSOLUTE paths; read them with those paths. Report BLOCKED "
                                            "only if the task is truly impossible.")
            elif report["status"] == "BLOCKED":
                status, reason = "blocked", summary or "agent reported BLOCKED"
            else:
                status, reason = "failed", f"you reported {report['status']}: {summary}"
        tokens = None
        if res and res["usage"] and all(u["input_tokens"] is not None for u in res["usage"]):
            tokens = sum((u["input_tokens"] or 0) + (u["output_tokens"] or 0) for u in res["usage"])
        base = ["invoke-end", inv, "--job", self.job, "--actual-model",
                (res["usage"][-1]["model"] if res and res["usage"] else model)]
        if tokens is not None:
            base += ["--reported-tokens", str(tokens)]
        if status == "completed":
            try:
                self.jc(*base, "--status", "completed", "--summary", summary or "done",
                        *(["--outputs", ",".join(outputs)] if outputs else []))
                return None
            except Refused as e:
                self.jc(*base, "--status", "failed", "--error", str(e)[:500])
                return str(e)
        self.jc(*base, "--status", status, "--summary", reason or "", "--error", reason or "")
        if status == "blocked":
            raise Blocked(f"{agent}: {reason}")
        return reason

    def run_agent(self, agent: str, task: str, lines: list[str], outputs: list[str], wt: dict | None = None,
                  attempts: int = 3, feedback: str | None = None) -> None:
        for _ in range(attempts):
            ctx = self.begin(agent, task, wt)
            self.notify()
            res = None
            try:
                res = self.work(ctx, self.brief(agent, task, lines, feedback))
            except Exception as e:  # never leave the invocation running
                self.finish(ctx, None, outputs, f"model endpoint error: {e}" if isinstance(e, adapters.AdapterError)
                            else f"driver error: {type(e).__name__}: {e}")
                raise
            feedback = self.finish(ctx, res, outputs)
            self.notify()
            if feedback is None:
                return
            self.log(f"  {agent} {task}: rejected ({feedback[:120]}) - retrying")
        raise Blocked(f"{agent} could not complete '{task}' after {attempts} attempts: {feedback}")

    # ------------------------------------------------------------------ stage steps
    def snapshot_lines(self) -> list[str]:
        """Pre-load a compact picture of each repository into the brief: the model is slow and every exploratory
        tool call (list, read, read, read) costs a full round trip, so give it the context up front."""
        repos = self.repos or {n: r["path"] for n, r in self.state()["repos"].items()}
        out = []
        for name, path in repos.items():
            snap = repo_snapshot(path)
            if snap:
                out.append(f"REPO SNAPSHOT '{name}' (read-only context already read for you - do not list or re-read these "
                           f"files; open another file only if this is not enough):\n{snap}\nEND OF SNAPSHOT")
        return out

    DOC_FILE = re.compile(r"(^|/)(readme[^/]*|problem[^/]*|license[^/]*|\.gitignore|\.gitattributes)$|\.(md|markdown|txt)$|^(examples|docs)/", re.I)

    def is_greenfield(self) -> bool:
        """True when the repository holds only documents (no application code yet): a from-scratch job."""
        paths = self.repos or {n: r["path"] for n, r in self.state()["repos"].items()}
        if not paths:
            return False
        for path in paths.values():
            try:
                r = subprocess.run(["git", "-C", str(path), "ls-files"], capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=20)
            except (OSError, subprocess.SubprocessError):
                return False
            if r.returncode != 0 or any(f and not self.DOC_FILE.search(f) for f in r.stdout.splitlines()):
                return False
        return True

    SUNSET_DIRS = ("node_modules/@*/sunset-ui/agents", "apps/*/node_modules/@*/sunset-ui/agents",
                   "packages/*/node_modules/@*/sunset-ui/agents")  # wildcard scope: the public repo never names the vendor

    def sunset_lines(self, limit: int = 6500) -> list[str]:
        """If the repository uses the Sunset UI library, give the agent the library's own rules for AI agents (new screens must use
        its components, never restyled). The rules file is read from the INSTALLED package, so it matches the version in use."""
        paths = self.repos or {n: r["path"] for n, r in self.state()["repos"].items()}
        for path in paths.values():
            for pat in self.SUNSET_DIRS:
                for d in sorted(Path(path).glob(pat)):
                    f = d / "rules.md"
                    if not f.is_file():
                        continue
                    text = re.sub(r"(?s)^---.*?---\s*", "", f.read_text(encoding="utf-8", errors="replace"), count=1)
                    text = adapters.LEAK_RE.sub("***", text)
                    cut = "\n...[cut: read the file for the rest]" if len(text) > limit else ""
                    return [f"SUNSET UI RULES (from the installed package; new screens MUST use its components and follow these rules; "
                            f"before using a component read {d / 'components' / '<name>.md'}; layout rules are in {d / 'global.md'}):",
                            text[:limit].rstrip() + cut, "END OF SUNSET UI RULES"]
        return []

    def greenfield_lines(self, who: str) -> list[str]:
        if not self.is_greenfield():
            return []
        if who == "planner":
            return ["THE REPOSITORY HAS NO APPLICATION YET (it holds only documents). Do not describe or cite files that do not "
                    "exist. task-001 MUST scaffold the whole project from scratch (workspace/package setup, API, database setup, "
                    "web app, test tooling, and working install/test/build scripts) so that the repository's build and test "
                    "command succeeds. Every other task depends on task-001 and must say so."]
        return ["THE REPOSITORY HAS NO APPLICATION YET. task-001 (the project scaffold) must be alone in wave 1; every other "
                "task goes in wave 2 or later."]

    def step_planner(self):
        repo_lines = [f"REPO {n}: {p}" for n, p in self.repos.items()]
        self.run_agent("planner", "plan", ["INPUT: requirement.original.md", *repo_lines,
                       *self.inline_inputs(["requirement.original.md"]), *self.snapshot_lines(), *self.greenfield_lines("planner"),
                       *self.sunset_lines(2500),
                       "Also write decisions.md (a table: question | what you decided | why | who could overrule it) for every point "
                       "the requirement leaves open. Use the snapshot, then write requirement.md, plan.md and "
                       "tasks/task-NNN.md files exactly as your skill describes."],
                       ["requirement.md", "plan.md"])  # jobctl itself checks that tasks/ has task files

    def step_qa(self):
        st = self.state()
        s, qa = st["stages"]["qa_analysis"]["status"], st["qa_review"]
        if s in ("PENDING", "FAILED", "CHANGES_REQUIRED"):
            inputs = ["requirement.md", "plan.md", "tasks/*.md"]
            if qa["round"]:  # rework: the reviewer's findings and the documents to fix
                inputs = [f"qa/review-round-{qa['round']}.md", "qa/test-cases.md", "qa/test-scenarios.md",
                          "qa/qa-analysis.md", "qa/traceability-matrix.md", "requirement.md"]
            lines = ["INPUTS: requirement.md, plan.md, tasks/*.md", *self.inline_inputs(inputs), *self.snapshot_lines(),
                     "OUTPUTS: qa/qa-analysis.md, qa/test-scenarios.md, qa/test-cases.md, qa/traceability-matrix.md "
                     "(write all four in ONE turn)"]
            if qa["round"]:
                lines.append(f"REWORK ROUND {qa['round'] + 1}: fix every required correction in qa/review-round-{qa['round']}.md")
            self.run_agent("qa-analyser", f"round {qa['round'] + 1}", lines, jobctl.QA_FILES)
        elif s == "WAITING_FOR_REVIEW":
            n = qa["round"] + 1
            report = f"qa/review-round-{n}.md"
            self.run_agent("qa-reviewer", f"review round {n}", [
                f"ROUND: {n}", "INPUTS: requirement.md, plan.md, tasks/*.md, qa/*.md, earlier qa/review-round-*.md",
                *self.inline_inputs(["requirement.md", "plan.md", "qa/qa-analysis.md", "qa/test-scenarios.md",
                                     "qa/test-cases.md", "qa/traceability-matrix.md", "qa/review-round-*.md"]),
                f"OUTPUT: {report} (it must end with a line 'Final decision: PASS|CHANGES_REQUIRED|BLOCKED')"], [report])
            inv = [i for i in self.state()["invocations"] if i["agent"] == "qa-reviewer" and i["status"] == "completed"][-1]
            m = jobctl.DECISION_RE.search((self.jdir / report).read_text(encoding="utf-8"))
            self.jc("review", "--job", self.job, "--verdict", m.group(1).upper(), "--inv", inv["id"])

    def assignments(self, st: dict) -> list[dict]:
        f = self.jdir / "build" / "assignments.md"
        if not f.is_file():
            raise ValueError("build/assignments.md does not exist")
        rows, out = jobctl.parse_table(f.read_text(encoding="utf-8")), []
        valid = self.task_ids()
        for r in rows:
            task = jobctl.col(r, "task").strip("` ")
            agent = jobctl.col(r, "developer", "agent").strip("` ")
            if not task:
                continue
            task = self.canonical_task(task, valid)
            if not re.match(r"^(task|fix)-[a-z0-9-]+$", task):
                raise ValueError(f"'{task}' is not a task id. The valid task ids are: {', '.join(valid) or 'none'} - "
                                 "use exactly those in the 'task id' column, one row per task")
            repo = jobctl.col(r, "repo").strip("` ") or (next(iter(st["repos"])) if len(st["repos"]) == 1 else "")
            if agent not in DEV:
                raise ValueError(f"{task}: developer agent '{agent}' must be one of {', '.join(DEV)}")
            if repo not in st["repos"]:
                raise ValueError(f"{task}: repository '{repo}' must be one of {', '.join(st['repos'])}")
            if not any((self.jdir / d / f"{task}.md").is_file() for d in ("tasks", "build")):
                raise ValueError(f"{task}: no task file tasks/{task}.md or build/{task}.md")
            wave = re.search(r"\d+", jobctl.col(r, "wave") or "1")
            slug = re.sub(r"[^a-z0-9._-]+", "-", jobctl.col(r, "slug", "branch").strip("` ").lower()).strip("-.")  # no slashes
            out.append({"task": task, "agent": agent, "repo": repo, "slug": slug,
                        "wave": int(wave.group(0)) if wave else 1})
        if not out:
            raise ValueError("build/assignments.md has no assignment rows (table: task id | developer agent | "
                             "repository | branch slug | wave | test cases)")
        return out

    def repo_doc_lines(self, paths: dict, names: list[str], budget: int = 9000) -> list[str]:
        """Inline the repository's own how-to-run / API documents (read from the built application) into a brief, so an agent does not
        spend turns discovering how to start the app, which accounts exist and which endpoints there are."""
        out, used = [], 0
        for k, base in paths.items():
            for name in names:
                f = Path(base) / name
                if not f.is_file() or used >= budget:
                    continue
                text = adapters.LEAK_RE.sub("***", f.read_text(encoding="utf-8", errors="replace"))
                part = text[: min(len(text), budget - used)]
                out.append(f"--- {name} of the built application {k} (read for you; do not read it again) ---\n{part.rstrip()}"
                           + ("\n...[cut: open the file for the rest]" if len(text) > len(part) else ""))
                used += len(part)
        return out

    def task_ids(self) -> list[str]:
        """The real task ids: one per file in tasks/ (task-001 ...) and build/ (fix-1-1 ...)."""
        return sorted(p.stem for d in ("tasks", "build") for p in (self.jdir / d).glob("*.md")
                      if re.match(r"^(task|fix)-[a-z0-9-]+$", p.stem))

    def task_id_lines(self, ep: int) -> list[str]:
        """Brief lines that tell the Builder exactly which task ids exist, and what to do about plan tasks without a file."""
        have = self.task_ids() if not ep else [i for i in self.task_ids() if i.startswith("fix-")]
        missing = [] if ep else [Path(m).stem for m in jobctl.missing_task_files(self.jdir)
                                 if not (self.jdir / "build" / (Path(m).stem + ".md")).is_file()]
        lines = []
        if missing:
            lines.append(f"MISSING TASK FILES: plan.md lists tasks that have no task file: {', '.join(missing)}. Before the "
                         f"assignments, write build/<id>.md for each (id, title, goal, files, acceptance_criteria, developer - "
                         "copy them from the task table in plan.md and requirement.md). Those ids are valid too.")
        lines.append("VALID TASK IDS - use exactly these in the 'task id' column, one row per task, no other ids: "
                     + (", ".join(sorted(set(have) | set(missing))) or "none yet")
                     + ". Branch slug: lowercase letters, digits and hyphens only (no slashes).")
        return lines

    def canonical_task(self, raw: str, valid: list[str]) -> str:
        """Accept the id as the task FILE names it, or as plan.md numbers it (T003, task-3, 3 -> task-003)."""
        t = raw.strip("` ")
        if t in valid:
            return t
        m = jobctl.TASK_REF.match(t)
        if m:
            cand = f"task-{int(m.group(1)):03d}"
            if cand in valid:
                return cand
        return t

    def step_builder(self):
        st, ep = self.state(), self.state()["epoch"]
        if not st["repos"]:
            if not self.repos:
                raise Blocked("no repository configured (--repo name=path)")
            for n, p in self.repos.items():
                self.jc("repo-add", "--job", self.job, "--name", n, "--path", p)
            return
        if not any(i["agent"] == "builder" and i.get("task") == "plan" and i["status"] == "completed"
                   and i.get("epoch", 0) == ep for i in st["invocations"]):
            return self.builder_plan(st, ep)
        if any(not r["integration_branch"] for r in st["repos"].values()):
            self.jc("integration-start", "--job", self.job)
            return
        cur = [w for w in st["worktrees"] if w.get("epoch", 0) == ep and w["status"] in ("active", "completed", "conflict")]
        if cur:
            return self.handle_worktrees(st, cur)
        try:
            rows = self.assignments(st)
        except ValueError as e:  # a stale or invalid plan (e.g. after a restart): send it back to the Builder with the reason
            return self.builder_plan(st, ep, f"build/assignments.md is invalid: {e}")
        used = {(w["task"], w["agent"], w["repo"]) for w in st["worktrees"]}
        todo = [r for r in rows if (r["task"], r["agent"], r["repo"]) not in used]
        if todo:
            wave = min(r["wave"] for r in todo)
            for r in [x for x in todo if x["wave"] == wave]:
                self.jc("worktree-add", "--job", self.job, "--task", r["task"], "--agent", r["agent"], "--repo",
                        r["repo"], *(["--slug", r["slug"]] if r["slug"] else []))
            return
        return self.build_and_report(st, ep)

    def builder_plan(self, st: dict, ep: int, feedback: str | None = None):
        lines = ["INPUTS: requirement.md, plan.md, tasks/*.md, qa/*.md (approved), qa/traceability-matrix.md",
                 *[f"REPO {n}: {r['path']}" for n, r in st["repos"].items()],
                 *self.inline_inputs(["requirement.md", "plan.md", "tasks/*.md", "qa/test-cases.md"]
                                     + (["latest:verification/verification-round-*.md", "latest:verification/defects-round-*.md"]
                                        if ep else [])),
                 *self.snapshot_lines(),
                 *self.task_id_lines(ep),
                 *([] if ep else self.greenfield_lines("builder")),
                 "OUTPUT: build/assignments.md (table: task id | developer agent | repository | branch slug | wave | test cases)"]
        if ep:
            lines += [f"FIX ROUND {ep}: read the latest verification/verification-round-*.md and the defects-round-*.md; "
                      f"write one build/fix-{ep}-<n>.md per fix and list those task ids (fix-{ep}-<n>) in assignments.md. "
                      "Only list NEW fix tasks."]
        for _ in range(3):
            self.run_agent("builder", "plan", lines, ["build/assignments.md"], feedback=feedback)
            try:
                self.assignments(self.state())
                return
            except ValueError as e:
                feedback = f"build/assignments.md is invalid: {e}"
                # the invocation completed; the next plan invocation overwrites the file
        raise Blocked(f"the Builder could not produce valid assignments: {feedback}")

    def handle_worktrees(self, st: dict, cur: list[dict]):
        active = [w for w in cur if w["status"] == "active"]
        conflicts = [w for w in cur if w["status"] == "conflict"]
        if active:
            return self.run_devs(active, conflict=False)
        if conflicts:
            for w in conflicts:
                n = self.conflict_tries.get(w["branch"], 0) + 1
                if n > 2:
                    raise Blocked(f"{w['repo']}:{w['branch']} still conflicts with the integration branch")
                self.conflict_tries[w["branch"]] = n
                self.jc("worktree-reopen", "--job", self.job, "--branch", w["branch"], "--repo", w["repo"],
                        "--reason", "merge conflict at integration")
            return
        res = self.jcj("integrate", "--job", self.job)
        self.log("  integrate: " + ", ".join(f"{r['branch']}={r['result']}" for r in res))

    def dev_lines(self, w: dict, conflict: bool) -> list[str]:
        st = self.state()
        r = st["repos"][w["repo"]]
        task_file = next(f"{d}/{w['task']}.md" for d in ("tasks", "build") if (self.jdir / d / f"{w['task']}.md").is_file())
        lines = [f"WORKTREE: {w['path']}  (branch {w['branch']}, repository {w['repo']}) - work ONLY here",
                 f"TASK_FILE: {self.jdir.resolve() / task_file}",
                 f"INPUTS (absolute paths; they are NOT in your worktree): {self.jdir.resolve() / 'requirement.md'}, "
                 f"{self.jdir.resolve() / 'plan.md'}, {self.jdir.resolve() / 'qa' / 'test-cases.md'}",
                 *self.inline_inputs([task_file, "qa/test-cases.md"], budget=7000),
                 *(self.sunset_lines() if w["agent"] in ("frontend-developer", "test-automation-developer") else []),
                 "Commit your work on this branch when done (git add -A && git commit); leave nothing uncommitted."]
        if self.build_cmds.get(w["repo"]):
            lines.append(f"BUILD/TEST COMMAND to run before you commit: {self.build_cmds[w['repo']]}")
        if conflict:
            lines.append(f"MERGE CONFLICT: the integration reported a conflict. In your worktree run "
                         f"`git merge {r['integration_branch']}`, resolve every conflict keeping both sides' intent, "
                         "run the build/tests and commit the resolution.")
        return lines

    def run_devs(self, active: list[dict], conflict: bool = False):
        ctxs = []
        try:
            for w in active[: self.parallel]:
                ctxs.append((w, self.begin(w["agent"], w["task"], w), self.conflict_tries.get(w["branch"], 0) > 0))
        except Exception:
            for w, ctx, _ in ctxs:  # do not leave already-started invocations running
                self.finish(ctx, None, [], "driver error before the agent started")
            raise
        self.notify()

        def work(item):
            w, ctx, cf = item
            try:
                brief = self.brief(w["agent"], w["task"], self.dev_lines(w, cf), self.dev_feedback.get(w["branch"]))
                return self.work(ctx, brief), None
            except Exception as e:  # reported below, from the main thread
                return None, e

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(ctxs))) as pool:
            results = list(pool.map(work, ctxs))
        first_error = None
        for (w, ctx, _), (res, err) in zip(ctxs, results):
            if err is not None:
                first_error = first_error or err
                self.finish(ctx, None, [], f"model endpoint error: {err}" if isinstance(err, adapters.AdapterError)
                            else f"driver error: {type(err).__name__}: {err}")
                continue
            reason = self.finish(ctx, res, [])
            if reason:
                self.dev_feedback[w["branch"]] = reason  # shown to the developer on its next attempt
                self.log(f"  {w['agent']} {w['task']}: rejected ({reason[:120]})")
            else:
                self.dev_feedback.pop(w["branch"], None)
        self.notify()
        if first_error is not None:
            raise first_error

    def build_and_report(self, st: dict, ep: int):
        for name, r in st["repos"].items():
            if not any(w["repo"] == name and w["status"] == "integrated" and w.get("epoch", 0) == ep
                       for w in st["worktrees"]):
                continue
            head = jobctl.git(r["integration_path"], "rev-parse", "HEAD").stdout.strip()
            if any(b["repo"] == name and b["head_sha"] == head and b["passed"] for b in st["builds"]):
                continue
            cmd = self.build_cmds.get(name)
            if not cmd:
                raise Blocked(f"no build command for repository '{name}' (--build-cmd {name}=<command>)")
            try:
                self.jc("build-check", "--job", self.job, "--repo", name, "--cmd", cmd, "--timeout", "1800")
            except Refused as e:
                self.repair(st, ep, name, str(e))
            return
        if not any(i["agent"] == "builder" and i.get("task") == "report" and i["status"] == "completed"
                   and i.get("epoch", 0) == ep for i in st["invocations"]):
            lines = ["INPUTS: build/assignments.md, logs/build-*.log, requirement.md, plan.md",
                     *[f"INTEGRATION {n}: {r['integration_path']} (read-only; branch {r['integration_branch']})"
                       for n, r in st["repos"].items() if r.get("integration_path")],
                     "OUTPUT: build.md with the exact sections listed in your skill. Quote the logs; never invent results."]
            self.run_agent("builder", "report", lines, ["build.md"])
            return
        try:
            self.jc("builder-done", "--job", self.job)
        except Refused as e:
            tries = self.repairs.get("report", 0) + 1
            self.repairs["report"] = tries
            if tries > 2:
                raise Blocked(f"builder-done refused: {e}")
            self.run_agent("builder", "report", ["OUTPUT: rewrite build.md (it is your report)."], ["build.md"],
                           feedback=str(e))

    def repair(self, st: dict, ep: int, repo: str, why: str):
        k = self.repairs.get(repo, 0) + 1
        self.repairs[repo] = k
        if k > 2:
            raise Blocked(f"the build of '{repo}' keeps failing: {why}")
        agent = next((w["agent"] for w in reversed(st["worktrees"]) if w["repo"] == repo and w["agent"] in
                      ("frontend-developer", "backend-developer")), "backend-developer")
        task = f"fix-{ep}-{900 + k}"
        (self.jdir / "build" / f"{task}.md").write_text(
            f"# {task}\n\nThe build check for `{repo}` failed after integration.\n\n{why}\n\nRead the log named above "
            f"under logs/, fix the cause in your worktree so `{self.build_cmds.get(repo)}` passes, and commit.\n",
            encoding="utf-8")
        self.jc("worktree-add", "--job", self.job, "--task", task, "--agent", agent, "--repo", repo, "--slug", "repair")

    def step_verification(self):
        st = self.state()
        v, ver = st["stages"]["verification"]["status"], st["verification"]
        n = len(st["execution_rounds"]) + 1
        if v in ("PENDING", "FAILED") or (v == "CHANGES_REQUIRED" and ver["fix_for_round"] == len(st["execution_rounds"])):
            paths = {k: r["integration_path"] for k, r in st["repos"].items() if r.get("integration_path")}
            lines = [f"ROUND: {n}", "INPUTS: requirement.md, build.md, qa/test-cases.md, qa/traceability-matrix.md",
                     *self.inline_inputs(["qa/test-cases.md", "build.md"]
                                         + ([f"verification/test-execution-round-{n - 1}.md", f"verification/defects-round-{n - 1}.md"]
                                            if n > 1 else []), budget=9000),
                     *[f"BUILT APPLICATION {k}: {p} (run it from here; build command: {self.build_cmds.get(k, 'see README')})"
                       for k, p in paths.items()],
                     *self.repo_doc_lines(paths, ["README.md", "docs/api.md"], budget=16000),
                     f"EVIDENCE DIR: verification/evidence/round-{n}/ (real, non-empty files; one per PASS/FAIL case). If files from an interrupted "
                     "earlier attempt already exist there, read them and REUSE every result that is still valid instead of redoing those cases. "
                     "Work through the cases in order and write the report table as you go; do not spend your turns building tooling.",
                     f"OUTPUTS: verification/test-execution-round-{n}.md, verification/defects-round-{n}.md"
                     + (f", verification/retest-round-{n - 1}.md" if n > 1 else "")]
            if n > 1:
                lines.append("RETEST: re-run every case that did not PASS before plus the relevant regression set; "
                             f"earlier files: verification/test-execution-round-{n - 1}.md, defects-round-{n - 1}.md")
            outs = [f"verification/test-execution-round-{n}.md", f"verification/defects-round-{n}.md"] + \
                   ([f"verification/retest-round-{n - 1}.md"] if n > 1 else [])
            self.run_agent("qa-execution", f"round {n}", lines, outs)
        elif v == "WAITING_FOR_REVIEW":
            n = len(st["execution_rounds"])
            facts = jobctl.gate_problems(st, self.jdir)
            lines = [f"ROUND: {n}", "INPUTS: requirement.md, qa/*.md, build.md, verification/*, evidence files",
                     *self.inline_inputs(["requirement.md", "qa/test-cases.md", f"verification/test-execution-round-{n}.md",
                                          f"verification/defects-round-{n}.md", "build.md"], budget=11000),
                     "HARD GATE FACTS (a PASS is refused while any is open): " + ("; ".join(facts) if facts else "none"),
                     f"OUTPUT: verification/verification-round-{n}.md ending with 'Final decision: <PASS|FAILED|"
                     "CHANGES_REQUIRED|BLOCKED>'; on PASS also verification/final-verification.md"]
            self.run_agent("verification", f"round {n}", lines, [f"verification/verification-round-{n}.md"])
            inv = [i for i in self.state()["invocations"] if i["agent"] == "verification" and i["status"] == "completed"][-1]
            text = (self.jdir / f"verification/verification-round-{n}.md").read_text(encoding="utf-8")
            m = jobctl.FINAL_RE.search(text)
            if not m:
                raise Blocked(f"verification-round-{n}.md has no 'Final decision:' line")
            try:
                self.jc("verdict", "--job", self.job, "--verdict", m.group(1).upper(), "--inv", inv["id"])
            except Refused as e:
                raise Blocked(f"Verification's decision was refused by the gate rules: {e}")
        elif v == "CHANGES_REQUIRED":
            self.jc("fix-start", "--job", self.job)  # re-opens the Builder; the next iteration runs it
        elif v == "BLOCKED":
            raise Blocked("verification is BLOCKED")

    # ------------------------------------------------------------------ main loop
    def recover_if_needed(self):
        if any(i["status"] == "running" for i in self.state()["invocations"]):
            self.log("recovering invocations left running by a previous process")
            self.jc("recover", "--job", self.job)

    def step(self):
        st = self.state()
        s = {k: v["status"] for k, v in st["stages"].items()}
        if s["planner"] != "PASSED":
            return self.step_planner()
        if s["qa_analysis"] != "PASSED":
            return self.step_qa()
        if s["builder"] != "PASSED":
            return self.step_builder()
        if s["verification"] != "PASSED":
            return self.step_verification()
        checks = [x for n, c in self.build_cmds.items() if c for x in ("--check", f"{n}={c}")]
        self.jc("ship", "--job", self.job, *checks)  # the build/test command runs once more on the merged branch before any push

    def learn(self, terminal: bool) -> None:
        """Self-learning, after every run, with no human step. Best effort: it can never change the job's outcome.
        1. mine the run for lessons (code, needs no model); 2. on a finished job let the self-learning-brain agent propose
        more from the run digest; 3. validate and add them; 4. score the lessons this run used."""
        if os.environ.get("FACTORY_LEARNING", "1") == "0" or not self.job:
            return
        try:
            r = brain.mine(self.job)
            self.log(f"learning: mined {r['added']} new lesson(s), {r['merged']} merged ({r['lessons']} stored)")
        except Exception as e:
            self.log(f"learning: mining skipped ({type(e).__name__}: {e})")
            return
        if not terminal or os.environ.get("FACTORY_BRAIN_AGENT", "1") == "0":
            return
        try:
            brain.digest(self.job)
            self.run_agent("self-learning-brain", "learn from this run",
                           ["INPUT: learning/digest.md (read it first)",
                            "OUTPUT: learning/proposals.json - a JSON list of at most 5 short lessons, exactly as your skill describes"],
                           ["learning/proposals.json"], attempts=2)
            r = brain.ingest(self.job)
            self.log(f"learning: the brain proposed lessons - {r['added']} added, {r['merged']} merged, {len(r['rejected'])} rejected")
        except Exception as e:  # a failed brain run is only a missed lesson
            self.log(f"learning: the brain agent was skipped ({type(e).__name__}: {str(e)[:120]})")
        try:
            brain.mine(self.job)  # credit the lessons the brain's own run used (and re-record the run)
        except Exception:
            pass

    def run(self) -> int:
        transport_fails = 0
        pidfile = self.jdir / "logs" / "driver.pid"
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        jobctl.write_json(pidfile, {"pid": os.getpid(), "started_at": jobctl.now(), "tool": "factoryd"})
        if self.reporter:
            self.reporter.start()
        try:
            self.recover_if_needed()
            while True:
                st = self.state()
                if st["status"] in jobctl.TERMINAL:
                    break
                if st["status"] == "BLOCKED":
                    raise Blocked((st["blocked"] or {}).get("reason", "blocked"))
                try:
                    self.step()
                    transport_fails = 0
                    if self.reporter:
                        self.reporter.override = None
                except Refused as e:
                    raise Blocked(f"jobctl refused an action the driver needed: {e}")
                except adapters.AdapterError as e:
                    transport_fails += 1
                    self.log(f"model endpoint problem ({transport_fails}/8): {e}")
                    self.recover_if_needed()
                    if "configuration error" in str(e) or transport_fails >= 8:
                        raise Blocked(str(e))
                    if self.reporter:
                        self.reporter.override = ("blocked", f"model endpoint unavailable, retrying: {str(e)[:120]}")
                    self.sleep(30)
                except Blocked:
                    raise
                except Exception as e:  # a driver bug must stop the run visibly, not silently
                    import traceback
                    (self.jdir / "logs").mkdir(exist_ok=True)
                    (self.jdir / "logs" / "driver-error.log").write_text(traceback.format_exc(), encoding="utf-8")
                    raise Blocked(f"driver error {type(e).__name__}: {e} (see logs/driver-error.log)")
                self.notify()
            st = self.state()
            if self.reporter:
                self.reporter.override = None
                self.reporter.notify()
                self.reporter.heartbeat(final=True)
                if self.send_done:  # a multi-job GitHub session sends one `done` at its very end
                    self.reporter.done()
            self.log(f"job {self.job}: {st['status']}")
            if self.reporter:
                self.reporter.stop()  # the finish is reported; what follows is housekeeping
            self.learn(terminal=True)
            return 0 if st["status"] == "COMPLETED" else 4
        except Blocked as b:
            self.log(f"BLOCKED: {b}")
            if self.reporter:
                self.reporter.override = ("blocked", str(b)[:200])
                self.reporter.notify()
                self.reporter.heartbeat(final=True)
            self.learn(terminal=False)  # a blocked run is the most useful thing to learn from
            return 4
        finally:
            if self.reporter:
                self.reporter.stop()
            pidfile.unlink(missing_ok=True)


class GithubSession:
    """A whole buildathon session on one GitHub repository: clone it, run the problem statement as the first job, turn every
    new issue into a job (also while earlier jobs are running), ship and push each one, and send ONE `done` at the very end
    (the first `done` is the finish time, so it must not be sent after each job)."""

    def __init__(self, spec: str, dest: Path, adapter, build_cmd: str | None = None, push: bool = True, problem: bool = True,
                 issues: bool = True, poll: float = 60, idle_minutes: float = 10, max_jobs: int = 0, max_turns: int = 40,
                 parallel: int = 2, report: bool = True, sleep=time.sleep, clock=time.time, log=print, problem_text: str | None = None):
        self.spec, self.dest, self.adapter = spec, Path(dest), adapter
        self.repo = github.parse_repo(spec)
        # the job engine accepts lowercase repository names only (letters, digits, - and _): "Ctr-alt-build" -> "ctr-alt-build"
        self.repo_key = re.sub(r"[^a-z0-9_-]+", "-", self.repo["name"].lower()).strip("-_") or "repo"
        self.build_cmd, self.push, self.problem, self.issues = build_cmd, push, problem, issues
        self.poll, self.idle, self.max_jobs = poll, idle_minutes * 60, max_jobs
        self.max_turns, self.parallel, self.report = max_turns, parallel, report
        self.sleep, self.clock, self.log = sleep, clock, log
        self.tracker = github.Tracker(spec)
        self.problem_text = problem_text  # a problem statement that is not in the repository (e.g. a PDF the organisers sent)
        self.results: list[dict] = []
        self.last_reporter = None

    def prepare(self) -> Path:
        path = github.clone(self.spec, self.dest)
        if not self.build_cmd:
            # detect now if the repository already has a project; otherwise decide when the command runs (a from-scratch job)
            self.build_cmd = github.detect_build_cmd(path) or github.runtime_build_command()
        self.log(f"repository ready at {path}; build/test command: {self.build_cmd}")
        return path

    def queue(self) -> list[dict]:
        """What still has to be done, in order: the problem statement first, then new issues oldest first."""
        items = []
        if self.problem and not self.tracker.state["problem_job"]:
            prob = {"files": ["the supplied problem statement"], "text": self.problem_text} if self.problem_text \
                else github.read_problem(self.dest)
            if prob["text"]:
                items.append({"kind": "problem", "text": f"Problem statement from the repository ({', '.join(prob['files'])}):\n\n{prob['text']}"})
        if self.issues and self.repo["github"]:
            try:
                for i in self.tracker.new(github.list_open_issues(self.spec)):
                    items.append({"kind": "issue", "number": i["number"], "text": github.issue_requirement(i)})
            except github.GithubError as e:  # a GitHub hiccup must never stop the factory
                self.log(f"could not read issues ({e}); will try again")
        return items

    def unfinished(self) -> list[dict]:
        """Jobs this session started earlier that are still in progress (the factory was stopped or restarted): they are
        resumed from their recorded state, never started over. A BLOCKED job needs a person and is left alone."""
        out = []
        cands = [("problem", None, self.tracker.state["problem_job"])] + \
                [("issue", int(n), v.get("job")) for n, v in self.tracker.state["issues"].items()]
        for kind, num, job in cands:
            if not job or job in ("pending", "failed", "?"):
                continue
            try:
                st = jobctl.read_json(jobctl.P.jobs / job / "state.json")
            except (OSError, ValueError):
                continue
            if st["status"] not in jobctl.TERMINAL and st["status"] != "BLOCKED":
                out.append({"kind": "resume", "origin": kind, "number": num, "job": job})
        return out

    def run_job(self, item: dict) -> str:
        """Run one job to the end. Returns its final status. Overridable in tests."""
        github.clone(self.spec, self.dest)  # fresh main (it holds everything shipped so far)
        name = self.repo_key
        d = Driver(None, self.adapter, None, {name: str(self.dest)}, {name: self.build_cmd}, self.max_turns, self.parallel,
                   log=self.log)
        if item["kind"] == "resume":
            job = item["job"]
        else:
            job = json.loads(d.jc("init", item["text"]))["job_id"]
        d.job = job
        d.send_done = False
        (d.jdir / "logs").mkdir(exist_ok=True)
        jobctl.write_json(d.jdir / "logs" / "launch.json", {"repos": d.repos, "build_cmds": d.build_cmds,
                                                            "max_turns": self.max_turns, "parallel": self.parallel})
        item["job"] = job
        # record the real job id NOW (not when the job ends): if this process is killed, a restart finds the job and resumes it
        if item["kind"] == "problem" or item.get("origin") == "problem":
            self.tracker.state["problem_job"] = job
            self.tracker.save()
        elif item.get("number") is not None:
            self.tracker.mark(item["number"], job, "started")
        d.reporter = rep.Reporter(job) if self.report else None
        self.last_reporter = d.reporter or self.last_reporter
        code = d.run()
        status = d.state()["status"]
        if status in jobctl.TERMINAL:
            return status
        return "BLOCKED" if code == 4 else "ERROR"  # a driver-level block leaves the job RUNNING on disk: say what happened

    def claim(self, item: dict) -> None:
        """Record the item BEFORE working on it: whatever happens next (a crash, a restart) it is never picked up twice."""
        if item["kind"] == "resume":
            return  # already recorded when it first started
        if item["kind"] == "problem":
            self.tracker.state["problem_job"] = "pending"
            self.tracker.save()
        else:
            self.tracker.mark(item["number"], "pending", "started")

    def finish_record(self, item: dict, status: str) -> None:
        kind = item.get("origin", item["kind"])
        if kind == "problem":
            self.tracker.state["problem_job"] = item.get("job") or "failed"
            self.tracker.save()
        else:
            self.tracker.mark(item["number"], item.get("job", "?"), status.lower())
        self.results.append({"kind": kind, "number": item.get("number"), "job": item.get("job"), "status": status})

    def run(self) -> int:
        self.prepare()
        idle_since = self.clock()
        first = True
        while True:
            items = (self.unfinished() if first else []) + self.queue()  # finish what was running before starting anything new
            first = False
            if items:
                idle_since = self.clock()
            for item in items:
                origin = item.get("origin", item["kind"])
                label = ("the problem statement" if origin == "problem" else f"issue #{item['number']}") + \
                        (f" (resuming {item['job']})" if item["kind"] == "resume" else "")
                self.log(f"starting a job for {label}")
                self.claim(item)
                try:
                    status = self.run_job(item)
                except Exception as e:  # one broken job must not end the session
                    self.log(f"job for {label} crashed: {type(e).__name__}: {e}")
                    status = "ERROR"
                self.finish_record(item, status)
                self.log(f"{label}: {status}")
                idle_since = self.clock()
                if self.max_jobs and len(self.results) >= self.max_jobs:
                    return self.close()
            if self.clock() - idle_since >= self.idle or not self.issues or not self.repo["github"]:
                return self.close()
            self.log(f"no new issues; checking again in {min(self.poll, 60):.0f}s")
            if self.last_reporter:  # silence for 3 minutes shows STALLED: keep the heartbeat going while idle
                self.last_reporter.override = ("working", "waiting for new GitHub issues")
                self.last_reporter.heartbeat()
                self.last_reporter.override = None
            self.sleep(min(self.poll, 60))

    def close(self) -> int:
        """The factory has nothing left to do: tell the Floor exactly once, honestly."""
        done = sum(1 for r in self.results if r["status"] == "COMPLETED")
        msg = f"session finished: {done} of {len(self.results)} job(s) shipped"
        if self.last_reporter:
            self.last_reporter.override = None
            self.last_reporter.heartbeat(final=True)
            self.last_reporter.send({"type": "done", "message": msg[:200]}, priority=True)
            self.last_reporter.stop()
        self.log(msg)
        return 0 if done == len(self.results) and self.results else 4


# --------------------------------------------------------------------------- #
def kv(items: list[str], what: str) -> dict:
    out = {}
    for it in items or []:
        if "=" not in it:
            raise DriverError(f"{what} must look like name=value, got '{it}'")
        k, v = it.split("=", 1)
        out[k.strip()] = v.strip()
    return out


HINTS = {"401": "wrong or missing token (check it was copied completely)",
         "404": "wrong URL (the base URL must end in /v1)",
         "502": "a GPU is restarting or busy - wait 10-20 s and retry", "503": "a GPU is busy - wait 10-20 s and retry"}


def make_adapter(name: str, mode: str):
    if name == "claude-code":
        return adapters.ClaudeCodeAdapter(mode=mode)  # refuses buildathon mode itself
    return adapters.OpenAICompatAdapter(mode=mode, forbidden=tuple(jobctl.settings().get("forbidden_models")
                                                                    or adapters.DEFAULT_FORBIDDEN))


def cmd_check(a) -> int:
    """Preflight: environment, model policy, auth, reachability and tool calling - one tiny request. Prints no secret."""
    import time as _t
    mode = a.mode or os.environ.get("FACTORY_RUNTIME_MODE") or ("development" if a.adapter == "claude-code" else "buildathon")
    if a.adapter == "claude-code":
        adapter = make_adapter("claude-code", mode)  # refuses buildathon mode
        model = os.environ.get("FACTORY_LLM_MODEL") or "sonnet"
        print(f"  {'adapter':26} claude-code (headless Claude Code, your own login)\n  {'model':26} {model} ({mode} mode)")
        try:
            r = adapter.ping(model)
        except adapters.AdapterError as e:
            print(f"FAILED: {e}")
            return 4
        print(f"  {'reply in':26} {r['seconds']:.1f}s   actual model: {', '.join(r['models']) or 'unavailable'}")
        print(f"  {'answer':26} {r['reply'][:40]!r}")
        return 0 if r["ok"] else 4
    problems = []
    for var in ("FACTORY_LLM_BASE_URL", "FACTORY_LLM_MODEL"):
        print(f"  {var:26} {'set' if os.environ.get(var) else 'MISSING'}")
        if not os.environ.get(var):
            problems.append(var)
    has_key = bool(os.environ.get("FACTORY_LLM_API_KEY") or os.environ.get("FACTORY_LLM_API_KEY_FILE"))
    print(f"  {'API key (env or key file)':26} {'present' if has_key else 'MISSING'}")
    print(f"  {'Factory Floor':26} " + ("configured" if os.environ.get("FACTORY_FLOOR_URL") and (os.environ.get("FACTORY_TOKEN") or os.environ.get("FACTORY_TOKEN_FILE"))
                                       else "not configured (reporting stays local)"))
    if problems:
        print("fix the missing settings first")
        return 5
    adapter = adapters.OpenAICompatAdapter(mode=mode, forbidden=tuple(jobctl.settings().get("forbidden_models")
                                                                      or adapters.DEFAULT_FORBIDDEN))
    if not adapter._key:
        print("the key file is empty - save the token into it (the file must hold only the key)")
        return 5
    model = os.environ["FACTORY_LLM_MODEL"]
    adapter.validate(model)
    print(f"  {'endpoint':26} {adapter.base_url}\n  {'model':26} {model} ({mode} mode: allowed)")
    body = {"model": model, "messages": [{"role": "user", "content": "Call the function ping with message 'hi'."}],
            "tools": [adapters._tool("ping", "Connectivity test", {"message": adapters.S}, ["message"])],
            "tool_choice": "auto"}
    t0 = _t.time()
    try:
        resp = adapter._post(body)
    except adapters.AdapterError as e:
        code = next((c for c in HINTS if f"HTTP {c}" in str(e)), None)
        print(f"FAILED: {e}" + (f"\n  -> {HINTS[code]}" if code else ""))
        return 4
    dt = _t.time() - t0
    msg = (resp.get("choices") or [{}])[0].get("message") or {}
    u = resp.get("usage") or {}
    calls = msg.get("tool_calls") or []
    print(f"  {'reply in':26} {dt:.1f}s   actual model: {resp.get('model')}")
    print(f"  {'tokens (as reported)':26} in={u.get('prompt_tokens')} out={u.get('completion_tokens')}")
    if calls:
        print(f"  {'tool calling':26} OK ({calls[0].get('function', {}).get('name')})")
        return 0
    print(f"  {'tool calling':26} NOT SHOWN - the model answered in text: {(msg.get('content') or '')[:80]!r}")
    print("  the factory needs a model that answers with tool calls; try again, and tell me if it repeats")
    return 4


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check", help="test the model endpoint, key and tool calling (no job is created)")
    chk.add_argument("--mode", default=None, choices=["buildathon", "development"])
    chk.add_argument("--adapter", default=os.environ.get("FACTORY_ADAPTER", "openai-compatible"),
                     choices=["openai-compatible", "claude-code"])
    gh = sub.add_parser("github", help="work on a GitHub repository: problem statement, then every issue, push to main")
    gh.add_argument("--repo", required=True, help="owner/name, an https/ssh URL, or a local path")
    gh.add_argument("--dest", help="where to clone (default: workspace/github/<name>)")
    gh.add_argument("--build-cmd", help="install+test+build command (default: detected from the repository)")
    gh.add_argument("--no-push", action="store_true", help="merge locally only; never push")
    gh.add_argument("--no-problem", action="store_true", help="do not start a job from the problem statement")
    gh.add_argument("--problem-file", help="a text/markdown file holding the problem statement (when it is not in the repository)")
    gh.add_argument("--no-issues", action="store_true", help="do not read GitHub issues")
    gh.add_argument("--poll", type=float, default=60, help="seconds between issue checks")
    gh.add_argument("--idle-minutes", type=float, default=10, help="stop after this long with nothing to do")
    gh.add_argument("--max-jobs", type=int, default=0)
    gh.add_argument("--mode", default=None, choices=["buildathon", "development"])
    gh.add_argument("--adapter", default=os.environ.get("FACTORY_ADAPTER", "openai-compatible"),
                    choices=["openai-compatible", "claude-code"])
    gh.add_argument("--max-turns", type=int, default=40)
    gh.add_argument("--parallel", type=int, default=2)
    gh.add_argument("--no-report", action="store_true")
    for name in ("run", "resume", "status"):
        x = sub.add_parser(name)
        if name == "run":
            x.add_argument("requirement", nargs="?")
            x.add_argument("--requirement-file")
        x.add_argument("--job")
        x.add_argument("--repo", action="append", default=[], help="name=path of a git repository (repeatable)")
        x.add_argument("--build-cmd", action="append", default=[], help="name=command that builds+tests that repo")
        x.add_argument("--mode", default=None, choices=["buildathon", "development"],
                       help="default: buildathon (development for the claude-code adapter)")
        x.add_argument("--adapter", default=os.environ.get("FACTORY_ADAPTER", "openai-compatible"),
                       choices=["openai-compatible", "claude-code"],
                       help="claude-code = headless Claude Code with your login - for development/verification only")
        x.add_argument("--max-turns", type=int, default=40)
        x.add_argument("--parallel", type=int, default=2, help="developer agents at once; the shared model asks for 1-2")
        x.add_argument("--no-report", action="store_true")
    a = ap.parse_args(argv)
    adapter_name = getattr(a, "adapter", "openai-compatible")
    # Claude may be used while building and verifying the factory; the event itself allows no Claude, so the
    # default mode stays buildathon for every other adapter and the Claude adapter refuses to run in that mode.
    a.mode = a.mode or os.environ.get("FACTORY_RUNTIME_MODE") or ("development" if adapter_name == "claude-code" else "buildathon")
    os.environ["FACTORY_RUNTIME_MODE"] = a.mode
    os.environ["FACTORY_MODEL_PROFILE"] = "claude-code" if adapter_name == "claude-code" else PROFILE
    try:
        if a.cmd == "check":
            return cmd_check(a)
        if a.cmd == "status":
            print(jobctl.read_json(jobctl.job_dir(a.job) / "state.json")["status"])
            return 0
        if a.cmd == "github":
            adapter = make_adapter(adapter_name, a.mode)
            adapter.validate(os.environ.get("FACTORY_LLM_MODEL", ""))
            if not a.no_push:
                os.environ["FACTORY_SHIP_PUSH"] = "1"  # every shipped job is pushed to origin, authenticated by the token
            spec = github.parse_repo(a.repo)
            dest = Path(a.dest) if a.dest else jobctl.P.root / "workspace" / "github" / spec["name"]
            shim = github.ensure_pnpm_shim(jobctl.P.root / "workspace", dest)
            if shim:  # the machine's pnpm/Node do not match: agents and the build check get a working `pnpm` on Node 22 first on PATH
                os.environ["PATH"] = f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"
                os.environ["FACTORY_PNPM_SHIM_DIR"] = str(shim)
                print(f"pnpm/Node on this machine do not match the project: using pnpm on Node 22 through {shim}")
            if (dest / ".env").exists():  # database settings etc. for the build/test check (which runs in separate worktrees)
                os.environ.setdefault("FACTORY_BUILD_ENV_FILE", str((dest / ".env").resolve()))
            ptext = Path(a.problem_file).read_text(encoding="utf-8") if a.problem_file else None
            sess = GithubSession(a.repo, dest, adapter, a.build_cmd, not a.no_push, not a.no_problem, not a.no_issues, a.poll,
                                 a.idle_minutes, a.max_jobs, a.max_turns, a.parallel, not a.no_report, problem_text=ptext)
            return sess.run()
        repos, cmds = kv(a.repo, "--repo"), kv(a.build_cmd, "--build-cmd")
        if a.cmd == "resume" and a.job and not repos:  # remembered from the first start
            try:
                saved = jobctl.read_json(jobctl.job_dir(a.job) / "logs" / "launch.json")
                repos, cmds = saved.get("repos", {}), saved.get("build_cmds", {})
            except (OSError, ValueError):
                pass
        adapter = make_adapter(adapter_name, a.mode)
        adapter.validate(os.environ.get("FACTORY_LLM_MODEL", ""))
        job = a.job
        d = Driver(job, adapter, None, repos, cmds, a.max_turns, a.parallel)
        if a.cmd == "run":
            text = a.requirement or (Path(a.requirement_file).read_text(encoding="utf-8") if a.requirement_file else "")
            if not text.strip():
                raise DriverError("give a requirement text or --requirement-file")
            out = json.loads(d.jc("init", text, *(["--job", job] if job else [])))
            d.job = job = out["job_id"]
            print(f"created {job}")
        if not job:
            raise DriverError("--job is required")
        d.job = job
        (d.jdir / "logs").mkdir(exist_ok=True)
        jobctl.write_json(d.jdir / "logs" / "launch.json", {"repos": repos, "build_cmds": cmds,
                                                            "max_turns": a.max_turns, "parallel": a.parallel})
        d.reporter = None if a.no_report else rep.Reporter(job)
        if d.reporter and not d.reporter.enabled:
            print("note: FACTORY_FLOOR_URL / FACTORY_TOKEN not set - reporting is logged locally only", file=sys.stderr)
        return d.run()
    except (adapters.AdapterError, DriverError, jobctl.FactoryError, github.GithubError) as e:
        print(f"configuration/driver error: {e}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    sys.exit(main())
