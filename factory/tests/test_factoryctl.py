"""
End-to-end tests for the Ctrl+Alt+Build state engine (workflow v3) and guard hook.

They drive factoryctl exactly as the Orchestrator does, against a temporary factory root,
with real git repositories (separate frontend and backend), worktrees, merges and check
commands. No model is called: agent work is stood in for by files and commits the test writes.

Run:  python -m unittest discover -s factory/tests -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO / "factory" / "tools"))
import factoryctl as fx  # noqa: E402

PY = sys.executable
RUN = "factory-run-001"
OK_CMD = f'"{PY}" -c "print(1)"'
FIVE = "requirements=1,quality=1,correctness=1,testing=1,security=1"
NEXT = ("--source", "chat", "--quote", "work on next story")
STORIES = [{"id": "US-001", "title": "Sign in", "priority": "must"},
           {"id": "US-002", "title": "Sign out", "priority": "should", "depends_on": ["US-001"]}]


class FactoryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctrl-alt-build-test-"))
        (self.tmp / "factory" / "config").mkdir(parents=True)
        for f in ("models.json", "pricing.json", "factory.json"):
            shutil.copy(REPO / "factory" / "config" / f, self.tmp / "factory" / "config" / f)
        models = json.loads((self.tmp / "factory/config/models.json").read_text(encoding="utf-8"))
        models["providers"]["claude-code"]["requires"] = {}  # tests must not depend on the CLI being installed
        (self.tmp / "factory/config/models.json").write_text(json.dumps(models), encoding="utf-8")
        (self.tmp / "workspace" / "control" / "inbox").mkdir(parents=True)
        os.environ["FACTORY_TRANSCRIPTS_DIR"] = str(self.tmp / "transcripts")
        fx.set_root(self.tmp)

    def tearDown(self):
        fx.set_root(REPO)
        os.environ.pop("FACTORY_TRANSCRIPTS_DIR", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ----------------------------------------------------------- #
    def fx(self, *args, ok=True) -> str:
        buf, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            try:
                code = fx.main([str(a) for a in args])
            except SystemExit as e:
                code = e.code or 0
        if ok and code != 0:
            self.fail(f"factoryctl {' '.join(map(str, args))} failed ({code}): {err.getvalue()}{buf.getvalue()}")
        if not ok and code == 0:
            self.fail(f"factoryctl {' '.join(map(str, args))} should have been refused but succeeded")
        return buf.getvalue() + err.getvalue()

    def refused(self, *args, contains: str = ""):
        msg = self.fx(*args, ok=False)
        if contains:
            self.assertIn(contains.lower(), msg.lower(), msg)
        return msg

    def jout(self, *args) -> dict:
        return json.loads(self.fx(*args))

    def rundir_of(self, run=RUN) -> Path:
        return self.tmp / "workspace" / "runs" / run

    @property
    def rundir(self) -> Path:
        return self.rundir_of()

    def state(self, run=RUN) -> dict:
        return json.loads((self.rundir_of(run) / "state.json").read_text(encoding="utf-8"))

    def artifact(self, rel: str, text: str = "x", run=RUN) -> str:
        p = self.rundir_of(run) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return rel

    def agent(self, name, stages, outputs=None, worktree=None, status="completed", run=RUN, extra=()):
        args = ["invoke-start", run, "--agent", name, "--stages", stages, "--task", f"{name} work", *extra]
        if worktree:
            args += ["--worktree", worktree]
        res = self.jout(*args)
        end = ["invoke-end", run, res["invocation"], "--status", status, "--summary", "done"]
        if outputs:
            end += ["--outputs", ",".join(outputs)]
        self.fx(*end)
        return res

    def commit(self, branch: str, filename: str, text: str, run=RUN):
        wt = next(w for w in self.state(run)["git"]["worktrees"] if w["branch"] == branch)
        Path(wt["path"], filename).write_text(text, encoding="utf-8")
        subprocess.run(["git", "-C", wt["path"], "add", filename], check=True, capture_output=True)
        subprocess.run(["git", "-C", wt["path"], "commit", "-m", f"feat: {filename}"], check=True, capture_output=True)

    def stories(self, stories=STORIES, run=RUN):
        self.artifact("stories/stories.json", json.dumps(stories), run=run)

    def to_backlog(self, run=RUN, problem="A tiny to-do list", project="default", stories=STORIES):
        """Discovery (one agent, no specialists) and requirements."""
        self.fx("init", "--problem", problem, "--run-id", run, "--project", project)
        self.agent("product-discovery", "product_discovery", [self.artifact("discovery/discovery.md", run=run)], run=run)
        self.stories(stories, run=run)
        self.agent("business-analyst", "brd_preparation,user_stories",
                   [self.artifact("brd/brd.md", run=run), "stories/stories.json"], run=run)

    def through_design(self, run=RUN):
        """Design + QA preparation for the whole backlog; no human design gate."""
        self.agent("ui-ux", "uiux_design", [self.artifact("designs/v1/design-spec.md", run=run)], run=run)
        self.agent("qa", "qa_analysis", [self.artifact("qa/test-cases.json", "[]", run=run)], run=run)
        self.fx("review", run, "--loop", "design", "--reviewer", "product-ux-reviewer", "--verdict", "PASS",
                "--report", self.artifact("reviews/design-v1.md", run=run))

    def final_qa(self, story, run=RUN):
        qa = self.jout("invoke-start", run, "--agent", "qa", "--stages", "final_qa", "--task", f"verify {story}")
        ev = self.artifact(f"qa/execution/{story}/evidence/TC-1.txt", "ok", run=run)
        res = {"story": story, "tested_commits": fx.repo_heads(self.state(run)), "verdict": "PASS",
               "test_cases": [{"id": f"{story}-TC-1", "story": story, "status": "pass", "evidence": [ev]}], "defects": []}
        self.artifact(f"qa/execution/{story}/results.json", json.dumps(res), run=run)
        self.fx("qa-ingest", run, "--file", f"qa/execution/{story}/results.json")
        self.fx("invoke-end", run, qa["invocation"], "--status", "completed", "--outputs", f"qa/execution/{story}/results.json")

    def story_cycle(self, story, slug, run=RUN, repo="backend"):
        """One started story through decomposition, a single-branch build, 5/5 PR, merge, build + smoke
        and final QA, up to the human delivery gate."""
        dev, other, branch = f"{repo}-developer", ("frontend" if repo == "backend" else "backend"), f"feature/{slug}"
        plan = {"story": story, "branches": [{"branch": branch, "repo": repo, "agent": dev, "tasks": [f"{story}-T01"],
                                              "owned_files": [f"{slug}.py"], "depends_on": []}]}
        self.agent("builder", "task_decomposition", [self.artifact(f"implementation/{story}/tasks.json", json.dumps(plan), run=run),
                                                     self.artifact(f"implementation/{story}/plan.md", run=run)], run=run)
        self.assertEqual(self.jout("worktree-plan", run)["created"], [f"{repo}:{branch}"])
        self.fx("stage", run, "worktree_creation", "completed")
        for s in (f"{other}_development", f"{other}_review"):
            self.fx("stage", run, s, "not_applicable", "--note", f"{story} needs no {other} change")
        self.agent(dev, f"{repo}_development", worktree=branch, run=run)
        self.commit(branch, f"{slug}.py", f"STORY = '{story}'\n", run=run)
        self.fx("review", run, "--loop", f"impl:{branch}", "--reviewer", f"{repo}-reviewer", "--verdict", "PASS",
                "--report", self.artifact(f"reviews/impl-{slug}.md", run=run))
        pr = self.jout("pr-open", run, "--branch", branch, "--title", story)
        self.fx("pr-check", run, "--pr", pr["id"], "--name", "unit", "--cmd", OK_CMD)
        self.fx("pr-review", run, "--pr", pr["id"], "--reviewer", "pull-request-reviewer", "--scores", FIVE,
                "--open-high", 0, "--unresolved", 0, "--report", self.artifact(f"pull-requests/{pr['id']}/review.md", run=run))
        self.fx("pr-merge", run, "--pr", pr["id"])
        self.fx("worktree-remove", run, "--branch", branch)
        self.fx("integrate", run, "--check", f"smoke={OK_CMD}")
        self.final_qa(story, run)
        self.fx("gate-request", run, "story_delivery", "--artifacts", self.artifact(f"reports/{story}-delivery.md", run=run))
        return pr


class LifecycleTests(FactoryTestCase):
    def test_full_v3_lifecycle_story_by_story(self):
        self.fx("init", "--problem", "Login for an e-commerce site", "--project", "Ecom")
        st = self.state()
        self.assertEqual((st["workflow_version"], st["project"]), (3, "ecom"))
        repos = st["git"]["repos"]
        self.assertEqual(set(repos), {"frontend", "backend"})
        for r in repos.values():  # two independent git repositories
            self.assertTrue((Path(r["path"]) / ".git").exists())
            self.assertEqual(r["pr_mode"], "local")
        self.assertNotIn("requirement-discovery", fx.AGENTS)  # discovery specialists are retired

        # 1. Discovery - one agent; 2. Requirements
        self.refused("invoke-start", RUN, "--agent", "business-analyst", "--stages", "brd_preparation",
                     "--task", "t", contains="prerequisites")
        self.agent("product-discovery", "product_discovery", [self.artifact("discovery/discovery.md")])
        self.assertEqual(self.state()["stages"]["product_discovery"]["status"], "completed")
        self.stories([{"id": "US-001", "title": "Login API", "priority": "should"},
                      {"id": "US-002", "title": "Login page", "priority": "must", "depends_on": ["US-001"]},
                      {"id": "US-003", "title": "Password rules", "priority": "must"}])
        self.agent("business-analyst", "brd_preparation,user_stories", [self.artifact("brd/brd.md"), "stories/stories.json"])

        # No story can start before design + QA preparation are done
        self.refused("story-start", RUN, *NEXT, contains="backlog to be ready")
        self.refused("invoke-start", RUN, "--agent", "builder", "--stages", "task_decomposition", "--task", "t",
                     contains="Next Story Selection")

        # 3. Design (UI/UX -> Product & UX Reviewer loop) and QA preparation in parallel, for the whole backlog
        ui = self.jout("invoke-start", RUN, "--agent", "ui-ux", "--stages", "uiux_design", "--task", "design")
        qa = self.jout("invoke-start", RUN, "--agent", "qa", "--stages", "qa_analysis", "--task", "qa prep")
        self.fx("invoke-end", RUN, ui["invocation"], "--status", "completed", "--outputs", self.artifact("designs/v1/spec.md"))
        self.fx("invoke-end", RUN, qa["invocation"], "--status", "completed", "--outputs", self.artifact("qa/test-cases.json", "[]"))
        self.refused("review", RUN, "--loop", "design", "--reviewer", "business-analyst", "--verdict", "PASS",
                     "--report", self.artifact("reviews/x.md"), contains="product-ux-reviewer")
        self.fx("review", RUN, "--loop", "design", "--reviewer", "product-ux-reviewer", "--verdict", "CHANGES_REQUIRED",
                "--report", self.artifact("reviews/design-v1.md"))
        self.assertEqual(self.state()["stages"]["uiux_design"]["status"], "rework_required")
        self.refused("story-start", RUN, *NEXT, contains="Product & UX Reviewer PASS")
        self.agent("ui-ux", "uiux_design", [self.artifact("designs/v2/spec.md")])
        self.fx("review", RUN, "--loop", "design", "--reviewer", "product-ux-reviewer", "--verdict", "PASS",
                "--report", self.artifact("reviews/design-v2.md"))

        # 4. "Work on next story": only on the human's command; the Orchestrator picks the next eligible story
        self.refused("story-start", RUN, contains="human decision")
        self.refused("story-start", RUN, "--story", "US-002", *NEXT, contains="depends on stories not delivered")
        res = self.jout("story-start", RUN, *NEXT)
        self.assertEqual((res["story"], res["tasks_file"]), ("US-003", "implementation/US-003/tasks.json"))
        self.assertEqual(res["remaining_after"], ["US-001"])  # US-002 waits for US-001
        st = self.state()
        self.assertEqual((st["current_story"], st["stages"]["story_selection"]["status"]), ("US-003", "completed"))
        self.refused("story-start", RUN, *NEXT, contains="still in progress")
        self.refused("invoke-start", RUN, "--agent", "builder", "--stages", "story_selection", "--task", "t",
                     contains="not by an agent")

        # Builder decomposes THIS story; the Git Worktree Manager isolates it (dependent branch deferred)
        plan = {"story": "US-003", "branches": [
            {"branch": "feature/pw-rules-api", "repo": "backend", "agent": "backend-developer",
             "tasks": ["US-003-T01"], "owned_files": ["rules.py"], "depends_on": []},
            {"branch": "feature/pw-rules-ui", "repo": "frontend", "agent": "frontend-developer",
             "tasks": ["US-003-T02"], "owned_files": ["rules.js"], "depends_on": ["feature/pw-rules-api"]}]}
        self.agent("builder", "task_decomposition", [self.artifact("implementation/US-003/tasks.json", json.dumps(plan)),
                                                     self.artifact("implementation/US-003/plan.md")])
        self.assertEqual(self.state()["invocations"][-1]["story"], "US-003")
        rep = self.jout("worktree-plan", RUN)
        self.assertEqual((rep["created"], rep["deferred"][0]["branch"]), (["backend:feature/pw-rules-api"], "feature/pw-rules-ui"))
        wt = next(w for w in self.state()["git"]["worktrees"] if w["branch"] == "feature/pw-rules-api")
        self.assertEqual(wt["story"], "US-003")
        self.assertIn(str(Path("worktrees") / "backend"), wt["path"])
        self.refused("worktree-add", RUN, "--branch", "feature/x", "--agent", "frontend-developer", "--repo", "backend",
                     "--tasks", "T", contains="frontend repository")
        self.fx("stage", RUN, "worktree_creation", "completed")

        # Backend: develop -> review -> PR 4/5 -> rework -> 5/5 -> merge
        dev = self.jout("invoke-start", RUN, "--agent", "backend-developer", "--stages", "backend_development",
                        "--task", "api", "--worktree", "feature/pw-rules-api")
        self.refused("invoke-start", RUN, "--agent", "backend-developer", "--stages", "backend_development",
                     "--task", "again", "--worktree", "feature/pw-rules-api", contains="already in use")
        self.commit("feature/pw-rules-api", "rules.py", "MIN = 8\n")
        self.fx("invoke-end", RUN, dev["invocation"], "--status", "completed")
        wt = next(w for w in self.state()["git"]["worktrees"] if w["branch"] == "feature/pw-rules-api")
        self.assertEqual((len(wt["commits"]), wt["changed_files"][0][1]), (1, "rules.py"))
        self.fx("review", RUN, "--loop", "impl:feature/pw-rules-api", "--reviewer", "backend-reviewer", "--verdict", "PASS",
                "--report", self.artifact("reviews/impl-api-1.md"))
        pr = self.jout("pr-open", RUN, "--branch", "feature/pw-rules-api", "--title", "Password rules API")
        self.assertEqual((pr["id"], pr["repo"], pr["story"]), ("LR-1", "backend", "US-003"))
        self.fx("pr-check", RUN, "--pr", "LR-1", "--name", "unit", "--cmd", OK_CMD)
        out = self.fx("pr-review", RUN, "--pr", "LR-1", "--reviewer", "pull-request-reviewer",
                      "--scores", "requirements=1,quality=1,correctness=1,testing=0,security=1",
                      "--open-high", 0, "--unresolved", 0, "--report", self.artifact("pull-requests/LR-1/review-1.md"))
        self.assertIn("4/5 FAIL", out)
        self.refused("pr-merge", RUN, "--pr", "LR-1", contains="only a 5/5")
        self.agent("backend-developer", "backend_development", worktree="feature/pw-rules-api")
        self.commit("feature/pw-rules-api", "test_rules.py", "def test(): pass\n")
        self.fx("review", RUN, "--loop", "impl:backend:feature/pw-rules-api", "--reviewer", "backend-reviewer",
                "--verdict", "PASS", "--report", self.artifact("reviews/impl-api-2.md"))
        self.fx("pr-check", RUN, "--pr", "LR-1", "--name", "unit", "--cmd", OK_CMD)
        self.fx("pr-review", RUN, "--pr", "LR-1", "--reviewer", "pull-request-reviewer", "--scores", FIVE,
                "--open-high", 0, "--unresolved", 0, "--report", self.artifact("pull-requests/LR-1/review-2.md"))
        self.fx("pr-merge", RUN, "--pr", "LR-1")
        st = self.state()
        self.assertTrue((Path(st["git"]["repos"]["backend"]["path"]) / "rules.py").exists())
        self.assertFalse((Path(st["git"]["repos"]["frontend"]["path"]) / "rules.py").exists())  # independent repos
        # 5. Integration waits for every planned branch, including the deferred one
        self.assertEqual(st["stages"]["merge_to_main"]["status"], "in_progress")
        self.refused("integrate", RUN, "--check", f"smoke={OK_CMD}", contains="frontend:feature/pw-rules-ui")
        self.fx("worktree-remove", RUN, "--branch", "feature/pw-rules-api")  # merged + clean -> safe
        self.assertEqual(self.jout("worktree-plan", RUN)["created"], ["frontend:feature/pw-rules-ui"])

        self.agent("frontend-developer", "frontend_development", worktree="feature/pw-rules-ui")
        self.commit("feature/pw-rules-ui", "rules.js", "export const MIN = 8;\n")
        self.refused("worktree-remove", RUN, "--branch", "feature/pw-rules-ui", contains="not merged")
        self.fx("review", RUN, "--loop", "impl:feature/pw-rules-ui", "--reviewer", "frontend-reviewer", "--verdict", "PASS",
                "--report", self.artifact("reviews/impl-ui-1.md"))
        self.jout("pr-open", RUN, "--branch", "feature/pw-rules-ui", "--title", "Password rules UI")
        self.fx("pr-check", RUN, "--pr", "LR-2", "--name", "unit", "--cmd", OK_CMD)
        self.fx("pr-review", RUN, "--pr", "LR-2", "--reviewer", "pull-request-reviewer", "--scores", FIVE,
                "--open-high", 0, "--unresolved", 0, "--report", self.artifact("pull-requests/LR-2/review-1.md"))
        self.fx("pr-merge", RUN, "--pr", "LR-2")
        self.assertEqual(self.state()["stages"]["merge_to_main"]["status"], "completed")
        self.fx("integrate", RUN,
                "--check", f'backend:build="{PY}" -c "import pathlib; assert pathlib.Path(\'rules.py\').exists()"',
                "--check", f'frontend:build="{PY}" -c "import pathlib; assert pathlib.Path(\'rules.js\').exists()"',
                "--check", f'smoke="{PY}" -c "import os; assert os.environ[\'FX_STORY\'] == \'US-003\'"')
        self.assertEqual(self.state()["git"]["integration"][-1]["story"], "US-003")

        # 6. Final QA of THIS story's acceptance criteria on both integrated main heads
        qa = self.jout("invoke-start", RUN, "--agent", "qa", "--stages", "final_qa", "--task", "verify US-003")
        heads = fx.repo_heads(self.state())
        ev = self.artifact("qa/execution/US-003/evidence/TC-1.txt", "ok")
        results = {"story": "US-001", "tested_commits": heads, "verdict": "PASS",
                   "test_cases": [{"id": "TC-1", "story": "US-003", "status": "pass", "evidence": [ev]}], "defects": []}
        path = "qa/execution/US-003/results.json"
        self.artifact(path, json.dumps(results))
        self.refused("qa-ingest", RUN, "--file", path, contains="not the story in progress")
        results.update(story="US-003", tested_commits={"backend": heads["backend"]})
        self.artifact(path, json.dumps(results))
        self.refused("qa-ingest", RUN, "--file", path, contains="frontend")
        results["tested_commits"]["frontend"] = heads["frontend"][:10]
        self.artifact(path, json.dumps(results))
        self.fx("qa-ingest", RUN, "--file", path)
        self.fx("invoke-end", RUN, qa["invocation"], "--status", "completed", "--outputs", path)

        # Learning never runs while a story is in progress
        self.refused("invoke-start", RUN, "--agent", "learning-agent", "--stages", "knowledge_capture", "--task", "t",
                     contains="not while a story is in progress")

        # 7. Delivery - the human's approval closes the story; the next one waits for their command
        self.fx("gate-request", RUN, "story_delivery", "--artifacts", self.artifact("reports/US-003-delivery.md"))
        self.assertEqual(self.state()["waiting"]["gate"], "story_delivery")
        self.fx("gate-decide", RUN, "story_delivery", "--decision", "approve", "--source", "chat", "--quote", "Ship US-003")
        st = self.state()
        self.assertEqual((st["stories"]["US-003"]["status"], st["current_story"], st["status"]),
                         ("delivered", None, "waiting_for_human"))
        self.assertEqual(st["waiting"]["kind"], "next_story")
        self.assertEqual(st["stories"]["US-003"]["history"][0]["prs"], ["LR-1", "LR-2"])
        self.refused("resume", RUN, "--note", "go", contains="story-start")

        # Learning may run between stories (outside the main flow)
        self.agent("learning-agent", "knowledge_capture", [self.artifact("learning/report.md")])
        self.assertEqual(self.state()["stages"]["knowledge_capture"]["status"], "completed")

        # Next story: stages 4-7 start over for it; US-002 still waits for US-001
        self.assertEqual(self.jout("story-start", RUN, *NEXT)["story"], "US-001")
        st = self.state()
        self.assertEqual({st["stages"][s]["status"] for s in ("task_decomposition", "pr_review", "final_qa",
                                                               "human_final_approval")}, {"not_started"})
        self.assertEqual(st["approvals"]["final_qa"]["status"], "pending")
        self.story_cycle("US-001", "login-api")
        self.fx("gate-decide", RUN, "story_delivery", "--decision", "approve", "--source", "chat", "--quote", "ok")
        self.assertIn("(1 left)", self.state()["waiting"]["reason"])
        self.assertEqual(self.jout("story-start", RUN, *NEXT)["story"], "US-002")  # its dependency is delivered now
        self.story_cycle("US-002", "login-page", repo="frontend")
        self.fx("gate-decide", RUN, "story_delivery", "--decision", "approve", "--source", "chat", "--quote", "ok")
        st = self.state()
        self.assertEqual(st["status"], "complete")  # every story delivered
        self.assertEqual({s["status"] for s in st["stories"].values()}, {"delivered"})
        self.refused("story-start", RUN, *NEXT, contains="complete")
        self.assertIn("integrity ok", self.fx("verify", RUN))

    def test_changes_reject_and_run_close(self):
        self.to_backlog(stories=[{"id": "US-001", "title": "A", "priority": "must"},
                                 {"id": "US-002", "title": "B", "priority": "should", "depends_on": ["US-001"]},
                                 {"id": "US-003", "title": "C", "priority": "could"}])
        self.through_design()
        self.assertEqual(self.jout("story-start", RUN, *NEXT)["story"], "US-001")
        self.story_cycle("US-001", "a")
        self.refused("gate-decide", RUN, "story_delivery", "--decision", "changes", "--request", "req-none",
                     contains="no pending dashboard request")
        self.fx("gate-decide", RUN, "story_delivery", "--decision", "changes", "--comment", "copy is wrong",
                "--route", "backend_development", "--source", "chat", "--quote", "fix the copy")
        st = self.state()
        self.assertEqual((st["current_story"], st["stages"]["backend_development"]["status"]), ("US-001", "rework_required"))
        self.fx("gate-request", RUN, "story_delivery", "--artifacts", "reports/US-001-delivery.md")
        self.fx("gate-decide", RUN, "story_delivery", "--decision", "reject", "--comment", "not what we need",
                "--source", "chat", "--quote", "reject it")
        st = self.state()
        self.assertEqual((st["stories"]["US-001"]["status"], st["waiting"]["kind"]), ("rejected", "next_story"))
        # US-002 depends on the rejected US-001, so only US-003 is eligible
        self.refused("story-start", RUN, "--story", "US-002", *NEXT, contains="depends on")
        self.refused("run-close", RUN, contains="human decision")
        self.fx("run-close", RUN, "--source", "chat", "--quote", "stop after this, close the run")
        st = self.state()
        self.assertEqual(st["status"], "complete")
        self.assertEqual(sorted(json.loads(
            (self.rundir / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1])["data"]["not_built"]),
            ["US-002", "US-003"])
        self.refused("story-start", RUN, *NEXT, contains="complete")


class KnowledgeTests(FactoryTestCase):
    def finished_run(self, run, problem, project="shop-a"):
        self.to_backlog(run, problem, project)
        self.fx("run-close", run, "--source", "chat", "--quote", "Stop, wrong idea")
        self.assertEqual(self.state(run)["status"], "complete")  # a final state

    def test_learning_lifecycle_and_targeted_reuse(self):
        self.finished_run("factory-run-001", "Online shop with product listing and checkout")
        review = self.artifact("reviews/design-v1.md", "missing empty states", run="factory-run-001")
        proposed = {"lessons": [
            {"category": "ui_ux", "scope": "general", "title": "Design every list with an empty state",
             "description": "Product listing screens were sent back because empty and loading states were missing.",
             "applies_to": {"agents": ["ui-ux"], "stages": ["uiux_design"]}, "tags": ["listing", "empty-state"],
             "kind": "verified", "confidence": "high", "evidence": [{"artifact": review, "detail": "CHANGES_REQUIRED v1"}]},
            {"category": "development", "scope": "project", "title": "Checkout needs idempotent order creation",
             "description": "Duplicate orders appeared when the pay button was double-clicked.",
             "applies_to": {"agents": ["backend-developer"]}, "kind": "verified", "confidence": "medium",
             "evidence": [{"artifact": "discovery/discovery.md", "detail": "risk noted in discovery"}]},
            {"category": "qa_coverage", "scope": "general", "title": "Leaked key",
             "description": "use api_key = sk-ant-abcdefghijklmnopqrstuvwxyz123", "kind": "hypothesis",
             "confidence": "low", "evidence": [{"artifact": review}]},
            {"category": "qa_coverage", "scope": "general", "title": "No evidence", "description": "trust me",
             "kind": "verified", "confidence": "high", "evidence": [{"artifact": "nope.md"}]},
            {"category": "qa_coverage", "scope": "general", "title": "Old agent", "description": "x",
             "applies_to": {"agents": ["requirement-discovery"]}, "kind": "hypothesis", "confidence": "low",
             "evidence": [{"artifact": review}]},
        ], "improvement_proposals": [{"target": "agent", "name": "ui-ux", "proposal": "Add an empty-state checklist"}]}
        self.artifact("learning/lessons-proposed.json", json.dumps(proposed), run="factory-run-001")
        self.refused("kb-ingest", "factory-run-001", "--file", "nope.json", contains="does not exist")
        res = self.jout("kb-ingest", "factory-run-001")
        self.assertEqual(res["created"], ["LSN-0001", "LSN-0002"])
        self.assertEqual(len(res["rejected"]), 3)  # secret, missing evidence, retired agent - never stored
        self.assertIn("Checkout needs idempotent order creation", res["downgraded"])  # discovery isn't verification
        kb = json.loads((self.tmp / "workspace/knowledge/lessons.json").read_text())
        self.assertNotIn("sk-ant", json.dumps(kb))
        self.assertEqual({l["status"] for l in kb["lessons"]}, {"proposed"})
        self.assertEqual(kb["proposals"][0]["status"], "open")  # proposals are never auto-applied

        # Proposed lessons are not used until a human approves them
        self.to_backlog("factory-run-002", "Online shop product listing with filters", "shop-b")
        self.assertEqual(self.jout("kb-query", "factory-run-002", "--agent", "ui-ux", "--stages", "uiux_design"), [])
        self.refused("kb-approve", "LSN-0001", contains="human decision")
        self.fx("kb-approve", "LSN-0001", "--source", "chat", "--quote", "Yes, keep that lesson")
        self.fx("kb-approve", "LSN-0002", "--source", "chat", "--quote", "ok")
        got = self.jout("kb-query", "factory-run-002", "--agent", "ui-ux", "--stages", "uiux_design")
        self.assertEqual([l["id"] for l in got], ["LSN-0001"])  # only applicable lessons, not the whole base
        self.assertEqual(self.jout("kb-query", "factory-run-002", "--agent", "backend-developer",
                                   "--stages", "backend_development"), [])  # project lesson from another project

        # Use it in a run, then record whether it helped (only for lessons that were actually used)
        res = self.agent("ui-ux", "uiux_design", [self.artifact("designs/v1/spec.md", run="factory-run-002")],
                         run="factory-run-002", extra=("--with-lessons",))
        self.assertEqual([l["id"] for l in res["lessons"]], ["LSN-0001"])
        self.assertEqual(self.state("factory-run-002")["invocations"][-1]["lessons"], ["LSN-0001"])
        self.fx("review", "factory-run-002", "--loop", "design", "--reviewer", "product-ux-reviewer", "--verdict", "PASS",
                "--report", self.artifact("reviews/d.md", run="factory-run-002"))
        self.refused("kb-ingest", "factory-run-002", contains="after a story delivery")  # run still open, nothing delivered
        self.fx("run-close", "factory-run-002", "--source", "chat", "--quote", "stop")
        self.artifact("learning/lessons-proposed.json", json.dumps({"lessons": [
            {"category": "ui_ux", "scope": "general", "title": "Design every list with an empty state.",
             "description": "Product listing screens were sent back because empty and loading states were missing!",
             "kind": "verified", "confidence": "high", "evidence": [{"artifact": "reviews/d.md"}]}],
            "lesson_feedback": [{"lesson": "LSN-0001", "outcome": "helped", "detail": "design passed first time"},
                                {"lesson": "LSN-0002", "outcome": "helped"}]}), run="factory-run-002")
        res = self.jout("kb-ingest", "factory-run-002")
        self.assertEqual(res["merged"], ["LSN-0001"])  # duplicate merged, not added again
        self.assertEqual(res["feedback"], ["LSN-0001:helped"])  # LSN-0002 was never used there
        l1 = next(l for l in json.loads((self.tmp / "workspace/knowledge/lessons.json").read_text())["lessons"]
                  if l["id"] == "LSN-0001")
        self.assertEqual((l1["reuse_count"], l1["outcomes"]["helped"], len(l1["runs"])), (1, 1, 2))

        # Deactivate / delete / clear are human actions with an audit trail and versions
        self.fx("kb-deactivate", "LSN-0001", "--source", "chat", "--quote", "pause it")
        self.assertEqual(self.jout("kb-query", "factory-run-002", "--agent", "ui-ux", "--stages", "uiux_design"), [])
        self.fx("kb-delete", "LSN-0002", "--source", "chat", "--quote", "remove")
        self.refused("kb-clear", "--confirm", "yes", "--source", "chat", "--quote", "clear", contains="CLEAR KNOWLEDGE BASE")
        self.fx("kb-clear", "--confirm", fx.KB_CONFIRM, "--source", "chat", "--quote", "clear it all")
        kb = json.loads((self.tmp / "workspace/knowledge/lessons.json").read_text())
        self.assertEqual(kb["lessons"], [])
        hist = [json.loads(x)["action"] for x in (self.tmp / "workspace/knowledge/history.jsonl").read_text().splitlines()]
        self.assertEqual(hist[-4:], ["ingest", "deactivate", "delete", "clear"])
        self.assertTrue(list((self.tmp / "workspace/knowledge/versions").glob("v*.json")))

    def test_dashboard_kb_requests_are_applied_by_sync(self):
        self.finished_run("factory-run-001", "shop")
        self.artifact("learning/lessons-proposed.json", json.dumps({"lessons": [
            {"category": "cost_optimization", "scope": "general", "title": "Use sonnet for discovery",
             "description": "Discovery notes were short; a smaller model would do.", "kind": "hypothesis",
             "confidence": "low", "evidence": [{"artifact": "discovery/discovery.md"}]}]}))
        self.fx("kb-ingest", RUN)
        inbox = self.tmp / "workspace/control/inbox"
        (inbox / "req-1.json").write_text(json.dumps({"id": "req-1", "type": "kb_approve", "lesson": "LSN-0001"}))
        (inbox / "req-2.json").write_text(json.dumps({"id": "req-2", "type": "approval", "run": RUN, "gate": "story_delivery"}))
        (inbox / "req-3.json").write_text(json.dumps({"id": "req-3", "type": "story_next", "run": RUN}))
        out = self.fx("sync")
        self.assertIn("LSN-0001: proposed -> approved", out)
        # decisions and "work on next story" are never applied by sync - only by the Orchestrator's own command
        self.assertTrue((inbox / "req-2.json").exists() and (inbox / "req-3.json").exists())


class SafetyTests(FactoryTestCase):
    def test_retry_limit_escalates(self):
        self.to_backlog()
        self.agent("ui-ux", "uiux_design", [self.artifact("designs/v1/s.md")])
        for n in range(3):
            self.fx("review", RUN, "--loop", "design", "--reviewer", "product-ux-reviewer", "--verdict",
                    "CHANGES_REQUIRED", "--report", self.artifact(f"reviews/d-{n}.md"))
            if n < 2:
                self.agent("ui-ux", "uiux_design", [self.artifact(f"designs/v{n + 2}/s.md")])
        st = self.state()
        self.assertEqual(st["loops"]["design"]["status"], "escalated")
        self.assertEqual(st["approvals"]["escalation:design"]["status"], "waiting")
        self.refused("invoke-start", RUN, "--agent", "ui-ux", "--stages", "uiux_design", "--task", "t",
                     contains="waiting for a human")
        self.refused("story-start", RUN, *NEXT, contains="resolve that first")
        self.fx("gate-decide", RUN, "escalation:design", "--decision", "approve", "--source", "chat", "--quote", "3 more")
        self.assertEqual(self.state()["loops"]["design"]["allowance"], 6)

    def test_tampering_is_detected(self):
        self.fx("init", "--problem", "p")
        p = self.rundir / "state.json"
        st = json.loads(p.read_text(encoding="utf-8"))
        st["approvals"]["story_delivery"]["status"] = "approved"
        p.write_text(json.dumps(st), encoding="utf-8")
        self.refused("stage", RUN, "product_discovery", "in_progress", contains="outside factoryctl")
        self.assertIn("INTEGRITY FAILURE", self.fx("verify", RUN, ok=False))

    def test_runs_are_never_overwritten_and_count_resets_after_archiving(self):
        self.fx("init", "--problem", "p")
        self.refused("init", "--problem", "q", "--run-id", RUN, contains="never overwritten")
        self.assertEqual(self.jout("init", "--problem", "q")["run_id"], "factory-run-002")
        arch = self.tmp / "workspace" / "archive" / "old"
        arch.mkdir(parents=True)
        for r in ("factory-run-001", "factory-run-002"):
            shutil.move(str(self.rundir_of(r)), str(arch / r))
        self.assertEqual(self.jout("init", "--problem", "fresh")["run_id"], "factory-run-001")  # count reset
        self.assertTrue((arch / "factory-run-001" / "state.json").exists())  # history kept

    def test_earlier_workflow_runs_stay_readable_but_read_only(self):
        for version in (1, 2):
            run = f"factory-run-00{version}"
            self.fx("init", "--problem", "p", "--run-id", run)
            st = self.state(run)
            st["workflow_version"] = version
            (self.rundir_of(run) / "state.json").write_text(json.dumps(st), encoding="utf-8")
            self.fx("verify", run, "--rebaseline", "--reason", f"test: simulate an archived v{version} run")
            self.assertIn(f"workflow=v{version}", self.fx("status", run))
            self.refused("stage", run, "product_discovery", "in_progress", contains="read-only")

    def test_existing_repositories_can_be_used(self):
        fe = self.tmp / "ext" / "fe"
        fe.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main", str(fe)], check=True, capture_output=True)
        (fe / "a.txt").write_text("x")
        subprocess.run(["git", "-C", str(fe), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(fe), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "i"],
                       check=True, capture_output=True)
        res = self.jout("init", "--problem", "p", "--frontend-repo", str(fe))
        self.assertEqual(res["repos"]["frontend"]["target"], "existing")
        self.assertEqual(res["repos"]["backend"]["target"], "new")


class UsageAndModelTests(FactoryTestCase):
    def test_usage_comes_from_transcript_metadata_only(self):
        self.fx("init", "--problem", "p")
        inv = self.jout("invoke-start", RUN, "--agent", "product-discovery", "--stages", "product_discovery", "--task", "t")
        sub = self.tmp / "transcripts" / fx.project_slug(self.tmp) / "session-1" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-abc123.meta.json").write_text(json.dumps({"description": inv["description"]}))
        usage = {"input_tokens": 10, "output_tokens": 100, "cache_read_input_tokens": 1000,
                 "cache_creation_input_tokens": 2000,
                 "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 0}}
        # timestamps are relative to NOW: the collector only accepts a transcript that began after the invocation started, so fixed
        # dates would make this test pass or fail depending on the clock
        import datetime as _dt
        base = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=30)

        def ts(seconds):
            return (base + _dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        lines = [
            {"type": "user", "timestamp": ts(0), "message": {"role": "user"}},
            {"type": "assistant", "timestamp": ts(2.5),
             "message": {"id": "msg_1", "model": "claude-sonnet-5-5", "usage": usage}},
            {"type": "assistant", "timestamp": ts(3),
             "message": {"id": "msg_1", "model": "claude-sonnet-5-5", "usage": usage}},
            {"type": "assistant", "timestamp": ts(9),
             "message": {"id": "msg_2", "model": "claude-unpriced-x", "usage": {"input_tokens": 5, "output_tokens": 7}}},
        ]
        (sub / "agent-abc123.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
        self.fx("invoke-end", RUN, inv["invocation"], "--status", "completed",
                "--outputs", self.artifact("discovery/discovery.md"))
        recs = [json.loads(x) for x in (self.rundir / "usage.jsonl").read_text().splitlines()]
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["total_tokens"], 3110)
        self.assertEqual(recs[0]["response_ms"], 2500)
        self.assertAlmostEqual(recs[0]["cost_usd"], (10 * 2 + 100 * 10 + 2000 * 2.5 + 1000 * 0.2) / 1e6)
        self.assertIsNone(recs[1]["cost_usd"])
        self.assertIsNone(self.state()["usage_totals"]["cost_usd"])

    def test_reused_run_id_never_inherits_an_old_transcript(self):
        self.fx("init", "--problem", "p")
        inv = self.jout("invoke-start", RUN, "--agent", "product-discovery", "--stages", "product_discovery", "--task", "t")
        sub = self.tmp / "transcripts" / fx.project_slug(self.tmp) / "old-session" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-old1.meta.json").write_text(json.dumps({"description": inv["description"]}))  # same description
        (sub / "agent-old1.jsonl").write_text(json.dumps(
            {"type": "assistant", "timestamp": "2020-01-01T00:00:00.000Z",
             "message": {"id": "m_old", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 999, "output_tokens": 999}}}) + "\n")
        self.fx("invoke-end", RUN, inv["invocation"], "--status", "completed",
                "--outputs", self.artifact("discovery/discovery.md"))
        self.assertEqual((self.rundir / "usage.jsonl").read_text(), "")  # an older run's transcript is ignored

    def test_model_requests_are_validated_and_applied(self):
        inbox = self.tmp / "workspace/control/inbox"
        builder_before = fx.resolve_model("builder")["model"]  # whatever the shipped config says; the request must not change it
        (inbox / "req-1.json").write_text(json.dumps({"id": "req-1", "type": "model_assign", "agent": "learning-agent",
                                                      "provider": "claude-code", "model": "sonnet"}))
        self.fx("inbox-apply", "req-1")
        self.assertEqual(fx.resolve_model("learning-agent")["model"], "sonnet")
        self.assertEqual(fx.resolve_model("builder")["model"], builder_before)
        (inbox / "req-2.json").write_text(json.dumps({"id": "req-2", "type": "model_assign", "agent": "qa",
                                                      "provider": "claude-code", "model": "gpt-imaginary"}))
        self.refused("inbox-apply", "req-2", contains="not a supported model")
        (inbox / "req-4.json").write_text(json.dumps({"id": "req-4", "type": "model_assign", "agent": "technical-discovery",
                                                      "provider": "claude-code", "model": "sonnet"}))
        self.refused("inbox-apply", "req-4", contains="unknown agent")  # retired in v3
        (inbox / "req-3.json").write_text(json.dumps({"id": "req-3", "type": "model_reset"}))
        self.fx("inbox-apply", "req-3")
        self.assertEqual(fx.resolve_model("learning-agent")["model"], "inherit")

    def test_model_config_lists_exactly_the_v3_agents(self):
        cfg = json.loads((REPO / "factory/config/models.json").read_text(encoding="utf-8"))
        self.assertEqual(set(cfg["agents"]), set(fx.AGENTS))
        self.assertEqual(set(cfg["factory_defaults"]["agents"]), set(fx.AGENTS))
        for a in fx.AGENTS:  # every agent has a definition file
            self.assertTrue((REPO / "factory" / "retired-agents" / "v3" / f"{a}.md").exists(), a)


class GuardTests(unittest.TestCase):
    def guard(self, event: dict) -> str:
        r = subprocess.run([PY, str(REPO / "factory" / "tools" / "guard.py")], input=json.dumps(event),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_subagents_cannot_touch_control_files_state_or_knowledge(self):
        sub = {"agent_id": "a1", "agent_type": "learning-agent", "cwd": str(REPO)}
        for target in ("factory/workflow.md", ".claude/agents/qa.md", "workspace/runs/factory-run-001/state.json",
                       "workspace/knowledge/lessons.json"):
            self.assertIn('"deny"', self.guard({**sub, "tool_name": "Write", "tool_input": {"file_path": str(REPO / target)}}),
                          target)
        self.assertIn('"deny"', self.guard({**sub, "tool_name": "Bash", "tool_input": {
            "command": "python factory/tools/factoryctl.py story-start factory-run-001"}}))
        self.assertEqual("", self.guard({**sub, "tool_name": "Write", "tool_input": {
            "file_path": str(REPO / "workspace/runs/factory-run-001/learning/lessons-proposed.json")}}))

    def test_developers_stay_off_main(self):
        dev = {"agent_id": "a2", "agent_type": "backend-developer", "cwd": str(REPO), "tool_name": "Bash"}
        self.assertIn('"deny"', self.guard({**dev, "tool_input": {"command": "git checkout main"}}))
        self.assertIn('"deny"', self.guard({**dev, "tool_input": {"command": "git push origin feature/x"}}))
        for main_checkout in ("application/backend/api.py", "app/api.py"):
            self.assertIn('"deny"', self.guard({**dev, "tool_name": "Write", "tool_input": {
                "file_path": str(REPO / "workspace/runs/factory-run-001" / main_checkout)}}), main_checkout)
        self.assertEqual("", self.guard({**dev, "tool_input": {"command": "git commit -m 'feat: api'"}}))

    def test_main_session_must_use_factoryctl_for_state(self):
        main = {"cwd": str(REPO), "tool_name": "Write"}
        for target in ("workspace/runs/factory-run-001/events.jsonl", "workspace/knowledge/lessons.json"):
            self.assertIn('"deny"', self.guard({**main, "tool_input": {"file_path": str(REPO / target)}}), target)
        self.assertEqual("", self.guard({**main, "tool_input": {"file_path": str(REPO / "factory/workflow.md")}}))


if __name__ == "__main__":
    unittest.main()
