"""Tests for jobctl (workflow v4, Phase 1): stage gates, QA review loop, recovery, cancel."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "factory" / "tools"))
import jobctl  # noqa: E402

MODELS = {"providers": {"claude-code": {"models": [{"id": "opus"}, {"id": "sonnet"}, {"id": "inherit"}]}},
          "agents": {a: {"provider": "claude-code", "model": "sonnet"} for a in jobctl.AGENTS}}


class JobBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "factory" / "config").mkdir(parents=True)
        (root / "factory" / "config" / "job-models.json").write_text(json.dumps(MODELS))
        (root / "factory" / "config" / "factory.json").write_text(json.dumps({"qa_review_rounds": 2}))
        jobctl.set_root(root)
        self.root = root
        self.job = "job-001"
        self.run_cli("init", "Add login")
        self.d = root / "factory" / "jobs" / self.job

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = jobctl.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args):
        code, out, err = self.run_cli(*args)
        self.assertEqual(code, 0, err)
        return out

    def refused(self, *args, text=""):
        code, _, err = self.run_cli(*args)
        self.assertEqual(code, 2, f"expected REFUSED for {args}")
        self.assertIn(text, err)

    def state(self):
        return json.loads((self.d / "state.json").read_text())

    def write(self, rel, text="content\n"):
        p = self.d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def start(self, agent, task=""):
        out = json.loads(self.ok("invoke-start", "--job", self.job, "--agent", agent, "--task", task))
        return out["invocation"]

    def plan(self):
        inv = self.start("planner")
        for f in ("requirement.md", "plan.md", "tasks/task-001.md"):
            self.write(f)
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", "plan.md")

    def analyse(self):
        inv = self.start("qa-analyser")
        for f in jobctl.QA_FILES:
            self.write(f, f"v{len(self.state()['invocations'])}\nTC-1 a\nTC-2 b\n")
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", ",".join(jobctl.QA_FILES))

    def review(self, verdict, n):
        inv = self.start("qa-reviewer")
        self.write(f"qa/review-round-{n}.md", f"Findings {n}\nFinal decision: {verdict}\n")
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", f"qa/review-round-{n}.md")
        return inv

class JobTests(JobBase):
    def test_stage_order_is_enforced(self):
        self.refused("invoke-start", "--job", self.job, "--agent", "qa-analyser", text="Planner is PENDING")
        self.refused("invoke-start", "--job", self.job, "--agent", "builder", text="Builder never starts")
        self.refused("invoke-start", "--job", self.job, "--agent", "verification", text="")

    def test_planner_needs_real_artifacts(self):
        inv = self.start("planner")
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", text="--outputs")
        self.write("plan.md")
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", "plan.md",
                     text="requirement.md")
        self.assertEqual(self.state()["stages"]["planner"]["status"], "RUNNING")  # missing != PASS

    def test_builder_blocked_until_qa_pass_then_allowed(self):
        self.plan()
        self.analyse()
        self.assertEqual(self.state()["stages"]["qa_analysis"]["status"], "WAITING_FOR_REVIEW")
        self.refused("invoke-start", "--job", self.job, "--agent", "builder", text="not PASSED")
        inv = self.review("PASS", 1)
        self.assertEqual(self.state()["stages"]["qa_analysis"]["status"], "WAITING_FOR_REVIEW")  # no verdict yet
        self.refused("invoke-start", "--job", self.job, "--agent", "builder", text="not PASSED")
        self.ok("review", "--job", self.job, "--verdict", "PASS", "--inv", inv)
        self.assertEqual(self.state()["stages"]["qa_analysis"]["status"], "PASSED")
        self.start("builder")
        self.assertEqual(self.state()["stages"]["builder"]["status"], "RUNNING")

    def test_review_loop_keeps_every_round_and_blocks_at_limit(self):
        self.plan()
        self.analyse()
        inv1 = self.review("CHANGES_REQUIRED", 1)
        self.ok("review", "--job", self.job, "--verdict", "CHANGES_REQUIRED", "--inv", inv1)
        self.assertEqual(self.state()["stages"]["qa_analysis"]["status"], "CHANGES_REQUIRED")
        self.analyse()
        r1 = (self.d / "qa" / "review-round-1.md").read_text()
        inv2 = self.review("CHANGES_REQUIRED", 2)
        self.ok("review", "--job", self.job, "--verdict", "CHANGES_REQUIRED", "--inv", inv2)
        s = self.state()  # limit 2 reached
        self.assertEqual((s["status"], s["stages"]["qa_analysis"]["status"]), ("BLOCKED", "BLOCKED"))
        self.assertEqual((self.d / "qa" / "review-round-1.md").read_text(), r1)
        self.assertEqual(len(s["qa_review"]["rounds"]), 2)
        self.refused("invoke-start", "--job", self.job, "--agent", "qa-analyser", text="BLOCKED")
        self.refused("unblock", "--job", self.job, "--note", "more", text="--quote")
        self.ok("unblock", "--job", self.job, "--source", "chat", "--quote", "go ahead", "--note", "ok")
        self.analyse()
        self.assertEqual(self.state()["stages"]["qa_analysis"]["status"], "WAITING_FOR_REVIEW")

    def test_verdict_must_match_report_and_reviewer_response(self):
        self.plan()
        self.analyse()
        inv = self.review("CHANGES_REQUIRED", 1)
        self.refused("review", "--job", self.job, "--verdict", "PASS", "--inv", inv, text="Final decision")
        self.refused("review", "--job", self.job, "--verdict", "PASS", "--inv", "inv-001", text="qa-reviewer")
        self.assertEqual(self.state()["stages"]["qa_analysis"]["status"], "WAITING_FOR_REVIEW")

    def test_duplicate_execution_and_recovery(self):
        self.start("planner", "t")
        self.refused("invoke-start", "--job", self.job, "--agent", "planner", "--task", "t", text="duplicate")
        self.ok("recover", "--job", self.job)
        s = self.state()
        self.assertEqual(s["invocations"][0]["status"], "interrupted")
        self.assertEqual(s["stages"]["planner"]["status"], "FAILED")
        self.start("planner", "t")  # controlled retry works

    def test_tamper_detection_and_cancel(self):
        self.ok("verify", "--job", self.job)
        st = self.state()
        st["status"] = "COMPLETED"
        (self.d / "state.json").write_text(json.dumps(st))
        self.refused("cancel", "--job", self.job, "--reason", "x", text="outside jobctl")

    def test_cancel_preserves_history_and_blocks_further_work(self):
        self.start("planner")
        self.ok("cancel", "--job", self.job, "--reason", "stop")
        s = self.state()
        self.assertEqual(s["status"], "CANCELLED")
        self.assertEqual(s["invocations"][0]["status"], "cancelled")
        self.refused("invoke-start", "--job", self.job, "--agent", "planner", text="CANCELLED")
        board = json.loads((self.root / "factory" / "board.json").read_text())
        self.assertEqual(board["jobs"][0]["status"], "CANCELLED")

    def test_missing_model_config_is_an_error_not_a_fallback(self):
        cfg = json.loads((self.root / "factory" / "config" / "job-models.json").read_text())
        del cfg["agents"]["planner"]
        (self.root / "factory" / "config" / "job-models.json").write_text(json.dumps(cfg))
        self.refused("invoke-start", "--job", self.job, "--agent", "planner", text="configuration error")


class GitBase(JobBase):
    """Phase 2: worktree isolation, dynamic developers, integration, build gate."""

    def setUp(self):
        super().setUp()
        for n in (2, 3):  # extra tasks for the planner's output
            self.write(f"tasks/task-00{n}.md")
        self.repo = self.root / "app"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "app.txt").write_text("line1\nline2\nline3\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "init")
        self.main_sha = self.git(self.repo, "rev-parse", "main")
        self.plan()
        self.analyse()
        inv = self.review("PASS", 1)
        self.ok("review", "--job", self.job, "--verdict", "PASS", "--inv", inv)
        self.ok("repo-add", "--job", self.job, "--name", "app", "--path", str(self.repo))
        b = self.start("builder", "plan")
        self.write("build/assignments.md")
        self.ok("invoke-end", b, "--job", self.job, "--status", "completed", "--outputs", "build/assignments.md")

    @staticmethod
    def git(path, *args):
        r = subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                           capture_output=True, text=True)
        return r.stdout.strip()

    def wt_add(self, task, agent, slug=None):
        args = ["worktree-add", "--job", self.job, "--task", task, "--agent", agent]
        if slug:
            args += ["--slug", slug]
        return json.loads(self.ok(*args))

    def dev(self, agent, wt, files, commit=True, status="completed"):
        out = json.loads(self.ok("invoke-start", "--job", self.job, "--agent", agent, "--worktree", wt["branch"]))
        self.assertEqual(out["worktree_path"], wt["path"])
        for name, text in files.items():
            (Path(wt["path"]) / name).write_text(text)
        if commit:
            self.git(wt["path"], "add", "-A")
            self.git(wt["path"], "commit", "-m", f"feat: {agent}")
        return out["invocation"], status

    def end(self, inv, status="completed"):
        return self.ok("invoke-end", inv, "--job", self.job, "--status", status, "--summary", "s")

    def start_integration(self):
        self.ok("integration-start", "--job", self.job)

class GitFlowTests(GitBase):
    def test_parallel_developers_integrate_and_builder_completes(self):
        self.refused("worktree-add", "--job", self.job, "--task", "task-001", "--agent", "frontend-developer",
                     text="integration-start")
        self.start_integration()
        fe = self.wt_add("task-001", "frontend-developer")
        be = self.wt_add("task-002", "backend-developer")
        self.assertNotEqual(fe["path"], be["path"])
        self.assertEqual((fe["branch"], be["branch"]), ("task-001-frontend", "task-002-backend"))
        i1, _ = self.dev("frontend-developer", fe, {"fe.txt": "fe\n"})
        i2, _ = self.dev("backend-developer", be, {"be.txt": "be\n"})
        self.refused("integrate", "--job", self.job, text="wait for every developer")  # parallel work not finished
        self.end(i1)
        self.refused("integrate", "--job", self.job, text="wait for every developer")
        self.end(i2)
        res = json.loads(self.ok("integrate", "--job", self.job))
        self.assertEqual({r["result"] for r in res}, {"MERGED"})
        ip = Path(self.state()["repos"]["app"]["integration_path"])
        self.assertTrue((ip / "fe.txt").exists() and (ip / "be.txt").exists())
        self.refused("builder-done", "--job", self.job, text="passing build check")
        self.refused("build-check", "--job", self.job, "--cmd", "exit 1", text="build check failed")
        self.ok("build-check", "--job", self.job, "--cmd", "echo ok")
        self.refused("builder-done", "--job", self.job, text="'report' invocation")
        r = self.start("builder", "report")
        self.write("build.md", "# Build\n## Tasks completed\n## Agents used\n")
        self.ok("invoke-end", r, "--job", self.job, "--status", "completed", "--outputs", "build.md")
        self.refused("builder-done", "--job", self.job, text="build.md section")
        self.write("build.md", "\n".join(f"## {h.title()}" for h in jobctl.BUILD_HEADINGS))
        out = json.loads(self.ok("builder-done", "--job", self.job))
        s = self.state()
        self.assertEqual(s["stages"]["builder"]["status"], "PASSED")
        self.assertEqual(sorted(out["worktrees_cleaned"]), ["task-001-frontend", "task-002-backend"])
        self.assertFalse(Path(fe["path"]).exists())
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)  # never merged to main
        self.assertEqual(len(s["commits"]), 2)

    def test_uncommitted_work_blocks_completion_and_is_preserved(self):
        self.start_integration()
        fe = self.wt_add("task-001", "frontend-developer")
        inv, _ = self.dev("frontend-developer", fe, {"x.txt": "wip\n"}, commit=False)
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", text="uncommitted")
        self.end(inv, "failed")
        s = self.state()
        self.assertEqual(s["stages"]["builder"]["status"], "RUNNING")  # a failed developer does not fail the stage
        self.assertTrue((Path(fe["path"]) / "x.txt").exists())
        self.assertEqual(s["worktrees"][0]["status"], "active")
        self.assertTrue(s["worktrees"][0]["uncommitted"])

    def test_conflicts_are_detected_and_resolved_by_the_developer(self):
        self.start_integration()
        fe = self.wt_add("task-001", "frontend-developer")
        be = self.wt_add("task-002", "backend-developer")
        i1, _ = self.dev("frontend-developer", fe, {"app.txt": "line1\nFE\nline3\n"})
        i2, _ = self.dev("backend-developer", be, {"app.txt": "line1\nBE\nline3\n"})
        self.end(i1)
        self.end(i2)
        res = {r["branch"]: r["result"] for r in json.loads(self.ok("integrate", "--job", self.job))}
        self.assertEqual(res, {"task-001-frontend": "MERGED", "task-002-backend": "CONFLICT"})
        self.assertEqual(len(self.state()["integration_conflicts"]), 1)
        self.refused("builder-done", "--job", self.job, text="conflict")
        self.ok("worktree-reopen", "--job", self.job, "--branch", "task-002-backend", "--reason", "conflict")
        out = json.loads(self.ok("invoke-start", "--job", self.job, "--agent", "backend-developer",
                                 "--worktree", "task-002-backend"))
        self.git(be["path"], "merge", f"{self.job}-integration")  # conflicts
        (Path(be["path"]) / "app.txt").write_text("line1\nFE+BE\nline3\n")
        self.git(be["path"], "add", "-A")
        self.git(be["path"], "commit", "-m", "resolve")
        self.end(out["invocation"])
        res = json.loads(self.ok("integrate", "--job", self.job))
        self.assertEqual(res[0]["result"], "MERGED")
        self.assertTrue(all(c["resolved"] for c in self.state()["integration_conflicts"]))

    def test_build_artifacts_in_the_integration_worktree_do_not_block_integration(self):
        self.start_integration()
        fe = self.wt_add("task-001", "frontend-developer")
        be = self.wt_add("task-002", "backend-developer")
        i1, _ = self.dev("frontend-developer", fe, {"fe.txt": "fe"})
        self.end(i1)
        self.ok("integrate", "--job", self.job)
        ip = Path(self.state()["repos"]["app"]["integration_path"])
        (ip / "__pycache__").mkdir()
        (ip / "__pycache__" / "x.pyc").write_text("build artifact")  # what a build/test run leaves behind
        i2, _ = self.dev("backend-developer", be, {"be.txt": "be"})
        self.end(i2)
        self.assertEqual(json.loads(self.ok("integrate", "--job", self.job))[0]["result"], "MERGED")
        (ip / "fe.txt").write_text("a tracked file edited by hand")  # tracked edits must still block
        self.assertTrue(jobctl.dirty(str(ip)))
        self.assertTrue(jobctl.dirty(str(ip), untracked=False))

    def test_isolation_and_assignment_rules(self):
        self.start_integration()
        fe = self.wt_add("task-001", "frontend-developer")
        self.refused("worktree-add", "--job", self.job, "--task", "task-001", "--agent", "frontend-developer",
                     text="already")
        self.refused("worktree-add", "--job", self.job, "--task", "task-009", "--agent", "backend-developer",
                     text="task-009.md")
        self.refused("worktree-add", "--job", self.job, "--task", "task-002", "--agent", "planner",
                     text="worktrees are assigned")
        self.refused("invoke-start", "--job", self.job, "--agent", "frontend-developer", text="--worktree")
        self.refused("invoke-start", "--job", self.job, "--agent", "backend-developer", "--worktree",
                     fe["branch"], text="assigned to frontend-developer")
        inv, _ = self.dev("frontend-developer", fe, {"a.txt": "a\n"}, commit=False)
        self.refused("invoke-start", "--job", self.job, "--agent", "frontend-developer", "--worktree",
                     fe["branch"], text="already")
        self.assertNotEqual(self.git(fe["path"], "branch", "--show-current"), "main")
        self.git(fe["path"], "add", "-A")
        self.git(fe["path"], "commit", "-m", "x")
        self.end(inv)
        self.ok("worktree-abandon", "--job", self.job, "--branch", fe["branch"], "--reason", "not needed")
        self.assertTrue(Path(fe["path"]).exists())  # abandoned work is preserved, never deleted

    def test_developers_need_the_builder_plan(self):
        j2 = "job-002"
        self.ok("init", "second", "--job", j2)
        self.refused("invoke-start", "--job", j2, "--agent", "frontend-developer", text="not PASSED")
        self.refused("repo-add", "--job", self.job, "--name", "Bad Name", "--path", str(self.repo),
                     text="lowercase")
        self.refused("repo-add", "--job", self.job, "--name", "x", "--path", str(self.root / "nope"),
                     text="not a directory")


class RestartInTheBuilderTests(GitBase):
    def test_a_restart_in_the_middle_of_the_builder_keeps_it_running_and_the_developer_can_be_retried(self):
        self.start_integration()
        fe = self.wt_add("task-001", "frontend-developer")
        inv, _ = self.dev("frontend-developer", fe, {"fe.txt": "fe\n"}, commit=False)
        self.assertEqual(self.state()["stages"]["builder"]["status"], "RUNNING")
        self.ok("recover", "--job", self.job)  # the session died while the developer was working
        s = self.state()
        self.assertEqual(s["stages"]["builder"]["status"], "RUNNING")  # between agents, not failed
        self.assertEqual([i["status"] for i in s["invocations"] if i["id"] == inv], ["interrupted"])
        out = json.loads(self.ok("invoke-start", "--job", self.job, "--agent", "frontend-developer", "--worktree", fe["branch"]))
        self.assertEqual(out["worktree_path"], fe["path"])  # the same worktree, retried
        self.assertTrue((Path(fe["path"]) / "fe.txt").exists())  # its partial work was kept


class RecoverStillFailsAnInterruptedFirstAgentTests(JobBase):
    def test_an_interrupted_planner_is_marked_failed_so_it_can_be_retried(self):
        self.start("planner")
        self.ok("recover", "--job", self.job)
        st = self.state()["stages"]["planner"]
        self.assertEqual((st["status"], st["note"]), ("FAILED", "interrupted - retry"))
        self.start("planner")  # retry is allowed from FAILED


class VerifyBase(GitBase):
    """Phase 3 helpers: a job whose Builder stage is PASSED (one integrated frontend task)."""

    def setUp(self):
        super().setUp()
        self.build_round("fe.txt", "task-001", "frontend-developer", first=True)

    def build_round(self, fname, task, agent, slug=None, first=False):
        if first:
            self.start_integration()
        if task.startswith("fix-"):
            self.write(f"build/{task}.md")
        wt = self.wt_add(task, agent, slug)
        inv, _ = self.dev(agent, wt, {fname: "x\n"})
        self.end(inv)
        self.ok("integrate", "--job", self.job)
        self.ok("build-check", "--job", self.job, "--cmd", "echo ok")
        r = self.start("builder", "report")
        self.write("build.md", "\n".join(f"## {h.title()}" for h in jobctl.BUILD_HEADINGS)
                   + f"\nbuild {len(self.state()['builds'])}\n")
        self.ok("invoke-end", r, "--job", self.job, "--status", "completed", "--outputs", "build.md")
        self.ok("builder-done", "--job", self.job)

    def execute(self, rows, rnd, evidence=True):
        inv = self.start("qa-execution")
        ev = f"verification/evidence/round-{rnd}"
        lines = ["| Test Case ID | Requirement ID | Status | Expected result | Actual result | Evidence | Defect ID | Timestamp |",
                 "|---|---|---|---|---|---|---|---|"]
        defs = ["| Defect ID | Severity | Test Case | Status |", "|---|---|---|---|"]
        for tc, status, sev in rows:
            evid, did = "", ""
            if status in ("PASS", "FAIL"):
                if evidence:
                    self.write(f"{ev}/{tc.lower()}.log", "real output\n")
                evid = f"{ev}/{tc.lower()}.log"
            if status == "FAIL":
                did = f"DEF-{tc[3:]}"
                defs.append(f"| {did} | {sev} | {tc} | open |")
            lines.append(f"| {tc} | REQ-1 | {status} | exp | act | {evid} | {did} | 2026-12-12T10:00:00Z |")
        self.write(f"verification/test-execution-round-{rnd}.md", "\n".join(lines) + "\n")
        self.write(f"verification/defects-round-{rnd}.md", "\n".join(defs) + "\n")
        if rnd > 1:
            self.write(f"verification/retest-round-{rnd - 1}.md", "retest\n")
        return inv

    def end_exec(self, inv, rnd):
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs",
                f"verification/test-execution-round-{rnd}.md")

    def verify(self, decision, rnd, final=False):
        inv = self.start("verification")
        self.write(f"verification/verification-round-{rnd}.md", f"analysis\nFinal decision: {decision}\n")
        if final:
            self.write("verification/final-verification.md", f"Risks: none\nFinal decision: {decision}\n")
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs",
                f"verification/verification-round-{rnd}.md")
        return inv

    def pass_everything(self):
        self.end_exec(self.execute([("TC-1", "PASS", None), ("TC-2", "PASS", None)], 1), 1)
        inv = self.verify("PASS", 1, final=True)
        self.ok("verdict", "--job", self.job, "--verdict", "PASS", "--inv", inv)


class VerificationTests(VerifyBase):
    def test_execution_needs_real_evidence_and_all_cases(self):
        inv = self.execute([("TC-1", "PASS", None), ("TC-2", "PASS", None)], 1, evidence=False)
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs",
                     "verification/test-execution-round-1.md", text="without an existing evidence file")
        self.assertEqual(self.state()["stages"]["verification"]["status"], "RUNNING")  # nothing was recorded
        self.write("verification/evidence/round-1/tc-1.log", "ok\n")
        self.write("verification/evidence/round-1/tc-2.log", "ok\n")
        self.end_exec(inv, 1)
        self.assertEqual(self.state()["stages"]["verification"]["status"], "WAITING_FOR_REVIEW")

    def test_missing_cases_and_untraceable_failures_are_rejected(self):
        inv = self.execute([("TC-1", "PASS", None)], 1)
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs",
                     "verification/test-execution-round-1.md", text="TC-2")
        self.write("verification/test-execution-round-1.md",
                   "| Test Case ID | Status | Actual result | Evidence | Defect ID | Timestamp |\n|---|---|---|---|---|---|\n"
                   "| TC-1 | PASS | a | verification/evidence/round-1/tc-1.log | | t |\n"
                   "| TC-2 | FAIL | a | verification/evidence/round-1/tc-1.log | DEF-9 | t |\n")
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs",
                     "verification/test-execution-round-1.md", text="Defect ID")

    def test_pass_is_refused_while_a_mandatory_test_fails(self):
        self.end_exec(self.execute([("TC-1", "PASS", None), ("TC-2", "FAIL", "high")], 1), 1)
        inv = self.verify("PASS", 1, final=True)  # the agent says PASS, the gate disagrees
        self.refused("verdict", "--job", self.job, "--verdict", "PASS", "--inv", inv, text="TC-2 failed")
        self.refused("verdict", "--job", self.job, "--verdict", "CHANGES_REQUIRED", "--inv", inv,
                     text="Final decision")
        self.assertEqual(self.state()["stages"]["verification"]["status"], "WAITING_FOR_REVIEW")
        self.refused("ship", "--job", self.job, text="Verification PASSED")  # nothing ships before the gate

    def test_blocked_mandatory_test_needs_a_human_exception(self):
        self.end_exec(self.execute([("TC-1", "PASS", None), ("TC-2", "BLOCKED", None)], 1), 1)
        inv = self.verify("PASS", 1, final=True)
        self.refused("verdict", "--job", self.job, "--verdict", "PASS", "--inv", inv, text="no human-approved exception")
        self.refused("exception-add", "--job", self.job, "--case", "TC-2", "--reason", "env", text="--quote")
        self.ok("exception-add", "--job", self.job, "--case", "TC-2", "--reason", "env down", "--source", "chat",
                "--quote", "accept the risk on TC-2")
        self.ok("verdict", "--job", self.job, "--verdict", "PASS", "--inv", inv)
        self.assertEqual(self.state()["stages"]["verification"]["status"], "PASSED")

    def test_defect_fix_retest_and_automatic_ship(self):
        r1 = self.execute([("TC-1", "PASS", None), ("TC-2", "FAIL", "high")], 1)
        self.end_exec(r1, 1)
        round1 = (self.d / "verification" / "test-execution-round-1.md").read_text()
        v1 = self.verify("CHANGES_REQUIRED", 1)
        self.ok("verdict", "--job", self.job, "--verdict", "CHANGES_REQUIRED", "--inv", v1)
        self.refused("invoke-start", "--job", self.job, "--agent", "qa-execution", text="fix-start")
        self.ok("fix-start", "--job", self.job)
        self.assertEqual(self.state()["stages"]["builder"]["status"], "RUNNING")
        self.refused("fix-start", "--job", self.job, text="already started")
        b = self.start("builder", "plan")
        self.write("build/assignments.md", "fix")
        self.ok("invoke-end", b, "--job", self.job, "--status", "completed", "--outputs", "build/assignments.md")
        self.refused("builder-done", "--job", self.job, text="nothing was integrated")
        self.build_round("be.txt", "fix-1-1", "backend-developer", "backend")
        self.assertEqual(self.state()["stages"]["builder"]["status"], "PASSED")
        self.end_exec(self.execute([("TC-2", "PASS", None)], 2), 2)  # only the failed case is required again
        self.ok("verdict", "--job", self.job, "--verdict", "PASS", "--inv", self.verify("PASS", 2, final=True))
        self.assertEqual((self.d / "verification" / "test-execution-round-1.md").read_text(), round1)  # preserved
        self.assertEqual(self.state()["stages"]["ship"]["status"], "PENDING")
        (self.repo / "dirty.txt").write_text("x")  # an unclean target checkout must stop the merge
        self.refused("ship", "--job", self.job, text="uncommitted")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)
        self.assertEqual(self.state()["status"], "RUNNING")  # nothing happened, the job is not stuck
        (self.repo / "dirty.txt").unlink()
        pkg = self.ok("ship", "--job", self.job)  # no human step: the stage merges and commits by itself
        for h in ("Merged", "Original requirement", "Retest history", "Defects", "Verification decision"):
            self.assertIn(h, pkg)
        self.assertIn("DEF-2 [high] TC-2: resolved", pkg)
        s = self.state()
        self.assertEqual((s["status"], s["stages"]["ship"]["status"]), ("COMPLETED", "COMPLETED"))
        self.assertNotEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)
        self.assertEqual(self.git(self.repo, "show", "main:fe.txt"), "x")
        self.assertEqual(self.git(self.repo, "show", "main:be.txt"), "x")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), s["ship"]["merge_commits"]["app"])
        self.assertIn("No human step", (self.d / "ship.md").read_text())
        self.assertEqual(s["human"]["history"], [])  # nobody was involved
        self.refused("ship", "--job", self.job, text="COMPLETED")  # a shipped job cannot ship twice
        self.assertFalse((self.d / "approval.md").exists())


    def test_a_failing_second_check_undoes_the_merge_and_pushes_nothing(self):
        import subprocess
        bare = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        self.pass_everything()
        self.refused("ship", "--job", self.job, "--push", "--check", "app=exit 3", text="pre-push check for app failed")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)  # the merge was undone
        self.assertEqual(subprocess.run(["git", "-C", str(bare), "branch"], capture_output=True, text=True).stdout.strip(), "")
        s = self.state()
        self.assertEqual((s["status"], s["stages"]["ship"]["status"]), ("BLOCKED", "BLOCKED"))
        self.assertIn("exit 3", (self.d / "logs" / "ship-check-app.log").read_text())
        self.assertTrue((self.d / "verification" / "test-execution-round-1.md").exists())  # nothing else was lost

    def test_a_passing_second_check_lets_the_ship_and_the_push_through(self):
        import subprocess
        bare = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        self.pass_everything()
        self.ok("ship", "--job", self.job, "--push", "--check", "app=exit 0")
        s = self.state()
        self.assertEqual(s["status"], "COMPLETED")
        self.assertTrue(s["ship"]["push"]["app"]["pushed"])
        self.assertIn("exit 0", (self.d / "logs" / "ship-check-app.log").read_text())
        self.refused("ship", "--job", self.job, "--check", "nonsense", text="COMPLETED")

    def test_a_malformed_check_is_refused_before_anything_is_merged(self):
        self.pass_everything()
        self.refused("ship", "--job", self.job, "--check", "no-equals-sign", text="name=command")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)
        self.assertEqual(self.state()["status"], "RUNNING")

    def test_there_is_no_approval_stage_or_command(self):
        self.assertEqual(jobctl.STAGE_IDS, ["planner", "qa_analysis", "builder", "verification", "ship"])
        self.assertNotIn("human_approval", self.state()["stages"])
        for cmd in ("request-approval", "decide"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):  # the commands no longer exist
                jobctl.main([cmd, "--job", self.job])
        self.assertEqual(jobctl.STAGE_LABEL["ship"], "Ship")
        self.assertEqual(jobctl.AGENT_STAGE.get("ship"), None)  # Ship is code, not an agent

    def test_ship_runs_only_after_verification_and_is_never_an_agent_action(self):
        self.refused("ship", "--job", self.job, text="Verification PASSED")
        self.pass_everything()
        self.assertEqual(self.state()["stages"]["ship"]["status"], "PENDING")
        self.assertIn("`ship`", self.ok("next", "--job", self.job))
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)  # verification alone merges nothing
        self.ok("ship", "--job", self.job)
        self.assertEqual(self.state()["status"], "COMPLETED")
        self.assertTrue((self.d / "verification" / "test-execution-round-1.md").exists())  # every round kept

    def test_ship_pushes_only_when_asked_and_a_failed_push_is_recorded(self):
        import subprocess
        bare = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        self.pass_everything()
        self.ok("ship", "--job", self.job)  # default: commit locally, do not push
        s = self.state()
        self.assertFalse(s["ship"]["push"]["app"]["pushed"])
        self.assertEqual(subprocess.run(["git", "-C", str(bare), "branch"], capture_output=True, text=True).stdout.strip(), "")

    def test_ship_push_sends_the_merge_to_origin(self):
        import subprocess
        bare = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)], check=True)
        self.pass_everything()
        self.ok("ship", "--job", self.job, "--push")
        s = self.state()
        self.assertTrue(s["ship"]["push"]["app"]["pushed"])
        remote = subprocess.run(["git", "-C", str(bare), "rev-parse", "main"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(remote, s["ship"]["merge_commits"]["app"])

    def test_fix_round_limit_blocks_for_a_human(self):
        for n in (1, 2, 3):
            if n > 1:
                b = self.start("builder", "plan")
                self.write("build/assignments.md", f"fix{n}")
                self.ok("invoke-end", b, "--job", self.job, "--status", "completed", "--outputs",
                        "build/assignments.md")
                self.build_round(f"f{n}.txt", f"fix-{n - 1}-1", "backend-developer", f"b{n}")
            self.end_exec(self.execute([("TC-1", "PASS", None), ("TC-2", "FAIL", "high")] if n == 1
                                       else [("TC-2", "FAIL", "high")], n), n)
            self.ok("verdict", "--job", self.job, "--verdict", "CHANGES_REQUIRED", "--inv", self.verify("CHANGES_REQUIRED", n))
            if n < 3:
                self.ok("fix-start", "--job", self.job)
        s = self.state()
        self.assertEqual((s["status"], s["stages"]["verification"]["status"]), ("BLOCKED", "BLOCKED"))
        self.refused("fix-start", "--job", self.job, text="BLOCKED")
        self.ok("unblock", "--job", self.job, "--source", "chat", "--quote", "try again")
        self.assertEqual(self.state()["stages"]["verification"]["status"], "CHANGES_REQUIRED")
        self.ok("fix-start", "--job", self.job)


class BrandRuleTests(unittest.TestCase):
    NAME = "Cod" + "itas"  # built at run time so this file stays clean

    def guard(self, tool, **inp):
        ev = {"tool_name": tool, "tool_input": inp, "cwd": str(REPO)}
        r = subprocess.run([sys.executable, str(REPO / "factory" / "tools" / "guard.py")], input=json.dumps(ev),
                           capture_output=True, text=True)
        return "deny" if '"deny"' in r.stdout else "allow"

    def test_guard_blocks_the_name_in_the_repo_but_not_in_workspace_or_elsewhere(self):
        doc = str(REPO / "README.md")
        self.assertEqual(self.guard("Write", file_path=doc, content=f"built at {self.NAME}"), "deny")
        self.assertEqual(self.guard("Edit", file_path=doc, old_string="a", new_string=self.NAME.upper()), "deny")
        self.assertEqual(self.guard("Write", file_path=str(REPO / f"{self.NAME}.md"), content="x"), "deny")
        self.assertEqual(self.guard("Bash", command=f'git commit -m "{self.NAME} demo"'), "deny")
        self.assertEqual(self.guard("Write", file_path=doc, content="a clean sentence"), "allow")
        # the target application lives in workspace/ and may use the client's package names
        self.assertEqual(self.guard("Write", file_path=str(REPO / "workspace" / "worktrees" / "j" / "package.json"),
                                    content=f"@{self.NAME.lower()}-ai/ui"), "allow")
        self.assertEqual(self.guard("Write", file_path=str(Path.home() / ".npmrc"), content=self.NAME), "allow")

    def test_scanner_finds_content_names_history_and_ignores_workspace(self):
        import scan_brand
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.md").write_text("clean")
            (root / "workspace").mkdir()
            (root / "workspace" / "app.json").write_text(self.NAME)
            self.assertEqual(scan_brand.main(["--root", str(root)]), 0)
            (root / "doc.md").write_text(f"line\nmade by {self.NAME.upper()}\n")
            (root / f"{self.NAME.lower()}-notes.txt").write_text("x")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(scan_brand.main(["--root", str(root)]), 1)
            self.assertIn("doc.md:2", out.getvalue())
            self.assertIn("FILE NAME", out.getvalue())
            self.assertEqual(scan_brand.main(["--root", str(root), "--extra", "madeup"]), 1)

    def test_this_repository_is_clean(self):
        import scan_brand
        out = io.StringIO()
        with redirect_stdout(out):
            code = scan_brand.main(["--root", str(REPO)])
        self.assertEqual(code, 0, out.getvalue())


class GuardV4Tests(unittest.TestCase):
    def guard(self, agent, tool, **inp):
        import subprocess
        ev = {"tool_name": tool, "tool_input": inp, "agent_id": "x1", "agent_type": agent, "cwd": str(REPO)}
        r = subprocess.run([sys.executable, str(REPO / "factory" / "tools" / "guard.py")], input=json.dumps(ev),
                           capture_output=True, text=True)
        return "deny" if '"deny"' in r.stdout else "allow"

    def test_agents_write_only_their_own_artifacts(self):
        j = REPO / "factory" / "jobs" / "job-001"
        self.assertEqual(self.guard("planner", "Write", file_path=str(j / "plan.md")), "allow")
        self.assertEqual(self.guard("planner", "Write", file_path=str(j / "qa" / "test-cases.md")), "deny")
        self.assertEqual(self.guard("qa-reviewer", "Write", file_path=str(j / "qa" / "review-round-1.md")), "allow")
        self.assertEqual(self.guard("qa-analyser", "Write", file_path=str(j / "qa" / "review-round-1.md")), "deny")
        self.assertEqual(self.guard("frontend-developer", "Write", file_path=str(j / "plan.md")), "deny")

    def test_state_and_engine_are_protected(self):
        j = REPO / "factory" / "jobs" / "job-001"
        for name in ("state.json", "events.jsonl"):
            self.assertEqual(self.guard("planner", "Write", file_path=str(j / name)), "deny")
        self.assertEqual(self.guard("builder", "Write", file_path=str(REPO / "factory" / "board.json")), "deny")
        self.assertEqual(self.guard("builder", "Bash", command="python factory/tools/jobctl.py status"), "deny")

    def test_every_v4_agent_has_a_skill_and_a_model(self):
        cfg = json.loads((REPO / "factory" / "config" / "job-models.json").read_text())
        for a in jobctl.AGENTS:
            self.assertIn(a, cfg["agents"], a)
        for a in jobctl.AGENT_STAGE:
            agent_md = (REPO / ".claude" / "agents" / f"{a}.md").read_text()
            import re
            skill_name = re.search(r"skills:\s*\n\s*-\s*(\S+)", agent_md).group(1)
            self.assertTrue((REPO / ".claude" / "skills" / skill_name / "SKILL.md").exists(), a)
            self.assertNotIn("\nmodel:", agent_md)  # models come from central config only
        self.assertTrue((REPO / ".claude" / "skills" / "factory" / "SKILL.md").exists())


class PlannerGateTests(JobBase):
    PLAN = ("# Plan\n\n## Tasks\n| ID | Title | Developer | Depends | Parallel |\n|---|---|---|---|---|\n"
            "| T001 | Migration | backend-developer | none | yes |\n| T002 | API | backend-developer | T001 | yes |\n"
            "| T003 | UI | frontend-developer | T002 | yes |\n")

    def finish_planner(self):
        inv = self.start("planner")
        self.write("requirement.md")
        self.write("plan.md", self.PLAN)
        return inv

    def test_a_plan_with_tasks_that_have_no_file_is_sent_back_with_the_missing_names(self):
        inv = self.finish_planner()
        self.write("tasks/task-001.md")
        self.refused("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", "plan.md",
                     text="tasks/task-002.md, tasks/task-003.md")
        self.assertEqual(self.state()["stages"]["planner"]["status"], "RUNNING")  # not passed

    def test_a_complete_plan_passes_and_the_numbers_are_read_from_t001_or_task_1_alike(self):
        inv = self.finish_planner()
        for n in (1, 2, 3):
            self.write(f"tasks/task-00{n}.md")
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", "plan.md")
        self.assertEqual(self.state()["stages"]["planner"]["status"], "PASSED")
        self.assertEqual(jobctl.plan_task_numbers(self.d), [1, 2, 3])
        self.write("plan.md", "| Task | x |\n|---|---|\n| task-4 | a |\n| `5` | b |\n")
        self.assertEqual(jobctl.plan_task_numbers(self.d), [4, 5])

    def test_a_plan_without_a_numbered_task_table_is_not_blocked_by_the_check(self):
        inv = self.start("planner")
        self.write("requirement.md")
        self.write("plan.md", "# Plan\nJust prose, no table.\n")
        self.write("tasks/task-001.md")
        self.ok("invoke-end", inv, "--job", self.job, "--status", "completed", "--outputs", "plan.md")


if __name__ == "__main__":
    unittest.main()
