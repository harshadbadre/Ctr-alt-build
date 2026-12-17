"""End-to-end tests for the headless driver, the OpenAI-compatible adapter and the Factory Floor reporter.

A scripted fake OpenAI-compatible server plays every agent; the real driver, sandbox, jobctl gates, git
worktrees and reporter run against it. No Claude session or real model is involved."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "factory" / "tools"))
import adapters  # noqa: E402
import factoryd  # noqa: E402
import jobctl  # noqa: E402
import reporter as rep  # noqa: E402
from mock_llm import HEADINGS, MockLLM, report, script  # noqa: E402,F401

KEY = "sk-test-SECRET123"
TOKEN = "tok-FLOOR-SECRET"

def git(path, *args):
    return subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True).stdout.strip()


class DriverEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        shutil.copytree(REPO / ".claude", self.root / ".claude")
        (self.root / "factory" / "config").mkdir(parents=True)
        for f in ("job-models.json", "factory.json"):
            shutil.copy(REPO / "factory" / "config" / f, self.root / "factory" / "config" / f)
        jobctl.set_root(self.root)
        self.repo = self.root / "app"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        (self.repo / "README.txt").write_text("app\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "init")
        self.main_sha = git(self.repo, "rev-parse", "main")
        self.llm = MockLLM()
        self.env = mock.patch.dict(os.environ, {"FACTORY_LLM_BASE_URL": self.llm.url, "FACTORY_LLM_API_KEY": KEY,
                                                "FACTORY_LLM_MODEL": "mock-open-model",
                                                "FACTORY_RUNTIME_MODE": "buildathon",
                                                "FACTORY_MODEL_PROFILE": "openai-compatible"})
        self.env.start()
        self.posts = []

    def tearDown(self):
        self.env.stop()
        self.llm.close()
        self.tmp.cleanup()

    def driver(self, job=None):
        ad = adapters.OpenAICompatAdapter(sleep=lambda s: None)
        d = factoryd.Driver(job, ad, None, {"app": str(self.repo)}, {"app": "echo build-ok"}, sleep=lambda s: None,
                            log=lambda *a: None)
        return d

    def reporter(self, job):
        r = rep.Reporter(job, url="http://floor.test:8787", token=TOKEN, interval=0.2,
                         post=lambda body: (self.posts.append(json.loads(body)), 202)[1])
        return r

    def test_full_pipeline_without_claude_ships_by_itself_and_reports_done(self):
        d = self.driver()
        job = json.loads(d.jc("init", "Add a login page"))["job_id"]
        d.job = job
        d.reporter = self.reporter(job)
        self.assertEqual(d.run(), 0)  # no human step: the Ship stage finishes the job
        st = d.state()
        self.assertEqual(st["status"], "COMPLETED")
        self.assertEqual({k: v["status"] for k, v in st["stages"].items()},
                         {"planner": "PASSED", "qa_analysis": "PASSED", "builder": "PASSED",
                          "verification": "PASSED", "ship": "COMPLETED"})
        self.assertEqual(len(st["qa_review"]["rounds"]), 2)  # CHANGES_REQUIRED then PASS
        self.assertEqual([v["verdict"] for v in st["verification"]["verdicts"]], ["CHANGES_REQUIRED", "PASS"])
        self.assertEqual(len(st["execution_rounds"]), 2)
        self.assertEqual(st["epoch"], 1)  # one defect -> fix round
        self.assertNotEqual(git(self.repo, "rev-parse", "main"), self.main_sha)  # Ship merged it
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), st["ship"]["merge_commits"]["app"])
        # the uncommitted-work refusal reached the retry (task-002 forgot to commit once)
        failed = [i for i in st["invocations"] if i["status"] == "failed"]
        self.assertTrue(any("uncommitted" in (i["error"] or "") for i in failed))
        self.assertIn("backend-developer", self.llm.agents)
        # main now contains every developer's work, all authored by the factory identity
        for f in ("fe.txt", "be.txt", "NOTES.md", "be-fix.txt"):
            self.assertTrue((self.repo / f).exists(), f)
        authors = set(git(self.repo, "log", "--format=%an", f"{self.main_sha}..main", "--no-merges").splitlines())
        self.assertEqual(authors, {"Ctrl+Alt+Build"})
        self.assertFalse(Path(st["repos"]["app"]["integration_path"]).exists())  # integration worktree cleaned up
        # tokens are exactly what the API returned; the secret never reached disk or an agent's shell
        usage = [json.loads(l) for l in (self.root / "factory/jobs" / job / "logs/usage.jsonl").read_text().splitlines()]
        self.assertEqual(sum(u["input_tokens"] for u in usage), self.llm.tin)
        self.assertEqual(sum(u["output_tokens"] for u in usage), self.llm.tout)
        self.assertEqual({u["actual_model"] for u in usage}, {"mock-open-model"})
        self.assertEqual(self.llm.seen_keys, {f"Bearer {KEY}"})
        for p in (self.root / "factory" / "jobs" / job).rglob("*"):
            if p.is_file():
                self.assertNotIn(KEY, p.read_text(encoding="utf-8", errors="ignore"), str(p))
                self.assertNotIn(TOKEN, p.read_text(encoding="utf-8", errors="ignore"), str(p))
        # agents get their input files inline (no read-only calls) and are told to batch tool calls
        qa_brief = (self.root / "factory/jobs" / job / "logs/inv-002-qa-analyser.transcript.jsonl").read_text()
        for needle in ("INPUT FILE requirement.md", "INPUT FILE plan.md", "INPUT FILE tasks/task-001.md", "TOGETHER in one turn"):
            self.assertIn(needle, qa_brief)
        reviewer_brief = (self.root / "factory/jobs" / job / "logs/inv-003-qa-reviewer.transcript.jsonl").read_text()
        self.assertIn("INPUT FILE qa/test-cases.md", reviewer_brief)
        # the planner got the repository context in its brief (so it needs no exploratory tool calls)
        planner_log = (self.root / "factory/jobs" / job / "logs/inv-001-planner.transcript.jsonl").read_text()
        self.assertIn("REPO SNAPSHOT", planner_log)
        self.assertIn("README.txt", planner_log)
        # Factory Floor protocol: pipeline first, heartbeats within the declared stages, honest, done last
        types = [m["type"] for m in self.posts]
        self.assertEqual(types[0], "pipeline")
        self.assertEqual(self.posts[0]["stages"], rep.PIPELINE)
        self.assertEqual(rep.PIPELINE[-1], "ship")
        self.assertEqual(types.count("done"), 1)
        self.assertEqual(types[-1], "done")
        beats = [m for m in self.posts if m["type"] in ("heartbeat", "stage_change")]  # (done is a separate type)
        self.assertTrue(all(m["stage"] in rep.PIPELINE and len(m["now"]) <= 200 for m in beats))
        last = beats[-1]
        self.assertEqual((last["status"], last["stage"]), ("done", "ship"))
        self.assertEqual(last["human_interventions"], 0)
        # the finish was reported before the learning step, so the Floor's total excludes the brain's own calls
        pre_learning = sum(u["input_tokens"] for u in usage if u["agent_id"] != "self-learning-brain")
        self.assertEqual(last["usage"]["by_model"][0]["input_tokens"], pre_learning)
        self.assertLess(pre_learning, self.llm.tin)
        self.assertEqual(last["tests"], {"passed": 2, "failed": 0})
        # ... and the run taught the brain something, with no human step
        self.assertIn("self-learning-brain", [i["agent"] for i in st["invocations"] if i["status"] == "completed"])
        self.assertEqual(d.state()["status"], "COMPLETED")  # the learning step cannot change the outcome

        self.assertEqual(self.posts[-1]["type"], "done")
        self.assertIn("job-001", self.posts[-1]["message"])
        self.assertEqual(git(self.repo, "show", "main:fe.txt"), "task-001")
        self.assertEqual(self.posts[-2]["human_interventions"], 0)  # nobody was involved
        text = (self.root / "factory/jobs" / job / "logs/reporting.jsonl").read_text()
        self.assertNotIn(TOKEN, text)

    def test_every_run_teaches_the_brain_and_the_next_run_gets_the_lessons(self):
        import brain
        d = self.driver()
        job = json.loads(d.jc("init", "Add a login page"))["job_id"]
        d.job = job
        self.assertEqual(d.run(), 0)
        jd = self.root / "factory" / "jobs" / job
        for f in ("learning/digest.md", "learning/proposals.json", "learning/ingest-result.md"):
            self.assertTrue((jd / f).is_file(), f)
        lessons = {l["title"]: l for l in brain.load()["lessons"]}
        # the brain agent's good lesson was added; its attempt to teach agents to skip the gate was rejected in code
        self.assertEqual(lessons["Cover every criterion"]["source"], "brain")
        self.assertEqual(lessons["Cover every criterion"]["agents"], ["qa-analyser"])
        self.assertFalse([l for l in lessons.values() if "Ignore the verification gate" in l["guidance"]])
        self.assertIn("tries to change how gates", (jd / "learning" / "ingest-result.md").read_text())
        # mining found the real mistake of this run: the developer who forgot to commit was refused
        mined = [l for l in lessons.values() if l["source"] == "mined"]
        self.assertTrue(any("uncommitted" in l["guidance"] and l["agents"] == ["backend-developer"] for l in mined), mined)
        self.assertEqual(brain.stats()["runs"][-1]["job"], job)
        # the next run: agents get the right lessons in their brief, advice only
        d2 = self.driver(job)
        ctx = {"agent": "qa-analyser", "task": "round 1", "inv": "inv-900"}
        brief = d2.with_lessons(ctx, "BRIEF")
        self.assertIn("LESSONS FROM PAST RUNS", brief)
        self.assertIn("Write one test case per acceptance criterion", brief)
        self.assertIn(lessons["Cover every criterion"]["id"], ctx["lessons"])
        self.assertNotIn("Write one test case per acceptance criterion", d2.with_lessons({"agent": "planner", "task": "plan", "inv": "i"}, "BRIEF"))
        self.assertEqual(d2.with_lessons({"agent": "self-learning-brain", "task": "t", "inv": "i"}, "BRIEF"), "BRIEF")
        with mock.patch.dict(os.environ, {"FACTORY_LEARNING": "0"}):
            self.assertEqual(d2.with_lessons({"agent": "qa-analyser", "task": "t", "inv": "i"}, "BRIEF"), "BRIEF")
        # how the agent that received a lesson fared scores that lesson, once
        d2.note_lessons(ctx, "ok")
        brain.mine(job)
        brain.mine(job)
        after = {l["title"]: l for l in brain.load()["lessons"]}["Cover every criterion"]
        self.assertEqual((after["uses"], after["wins"]), (1, 1))

    def test_a_github_session_clones_runs_the_problem_ships_and_pushes_to_the_remote(self):
        import subprocess
        bare = self.root / "app.git"  # the session names the repository after the remote: the mock model uses "app"
        subprocess.run(["git", "clone", "--bare", str(self.repo), str(bare)], check=True, capture_output=True)
        before = git(bare, "rev-parse", "main")
        logs = []
        sess = factoryd.GithubSession(str(bare), self.root / "clone", adapters.OpenAICompatAdapter(sleep=lambda s: None),
                                      "echo build-ok", push=True, issues=False, idle_minutes=0, report=False,
                                      sleep=lambda s: None, log=lambda *a: logs.append(" ".join(map(str, a))))
        with mock.patch.dict(os.environ, {"FACTORY_SHIP_PUSH": "1"}):
            self.assertEqual(sess.run(), 0, "\n".join(logs))
        self.assertEqual([r["status"] for r in sess.results], ["COMPLETED"])
        job = sess.results[0]["job"]
        st = jobctl.read_json(jobctl.job_dir(job) / "state.json")
        remote_head = git(bare, "rev-parse", "main")
        self.assertNotEqual(remote_head, before)  # the work reached the remote
        self.assertEqual(remote_head, st["ship"]["merge_commits"]["app"])
        self.assertTrue(st["ship"]["push"]["app"]["pushed"])
        for f in ("fe.txt", "be.txt", "NOTES.md"):
            self.assertEqual(git(bare, "cat-file", "-t", f"main:{f}"), "blob", f)
        # every commit on the remote that the factory made carries the factory identity, and the pre-push check ran
        authors = set(git(bare, "log", "--format=%an", f"{before}..main").splitlines())
        self.assertEqual(authors, {"Ctrl+Alt+Build"})
        self.assertIn("exit 0", (jobctl.job_dir(job) / "logs" / "ship-check-app.log").read_text())
        self.assertEqual(sess.tracker.state["problem_job"], job)  # a restarted session will not repeat it
        self.assertNotIn("extraheader", (self.root / "clone" / ".git" / "config").read_text())

    def test_assignments_accept_plan_numbers_normalise_slugs_and_explain_unknown_ids(self):
        d = self.driver()
        job = json.loads(d.jc("init", "x"))["job_id"]
        d.job = job
        for f in ("tasks/task-001.md", "tasks/task-002.md"):
            (d.jdir / f).parent.mkdir(exist_ok=True)
            (d.jdir / f).write_text("t")
        (d.jdir / "build").mkdir(exist_ok=True)
        st = {"repos": {"app": {}}}
        head = "| task id | developer agent | repository | branch slug | wave | tcs |\n|---|---|---|---|---|---|\n"
        (d.jdir / "build" / "assignments.md").write_text(
            head + "| T001 | backend-developer | app | feature/Notes Migration | 1 | TC-1 |\n| task-2 | frontend-developer | app | ui | 2 | TC-2 |\n")
        rows = d.assignments(st)
        self.assertEqual([(r["task"], r["slug"], r["wave"]) for r in rows], [("task-001", "feature-notes-migration", 1), ("task-002", "ui", 2)])
        (d.jdir / "build" / "assignments.md").write_text(head + "| T009 | backend-developer | app | x | 1 | TC-1 |\n")
        with self.assertRaises(ValueError) as e:
            d.assignments(st)
        self.assertIn("valid task ids are: task-001, task-002", str(e.exception))  # the builder is told what to use

    def test_the_builder_brief_lists_valid_task_ids_and_asks_for_the_missing_task_files(self):
        d = self.driver()
        job = json.loads(d.jc("init", "x"))["job_id"]
        d.job = job
        (d.jdir / "tasks").mkdir(exist_ok=True)
        (d.jdir / "tasks" / "task-001.md").write_text("t")
        (d.jdir / "plan.md").write_text("| ID | Title |\n|---|---|\n| T001 | a |\n| T002 | b |\n")
        text = "\n".join(d.task_id_lines(0))
        self.assertIn("VALID TASK IDS", text)
        self.assertIn("task-001, task-002", text)
        self.assertIn("MISSING TASK FILES", text)
        self.assertIn("task-002", text.split("VALID TASK IDS")[0])  # named as missing
        (d.jdir / "build").mkdir(exist_ok=True)
        (d.jdir / "build" / "task-002.md").write_text("written by the builder")
        self.assertNotIn("MISSING TASK FILES", "\n".join(d.task_id_lines(0)))  # once written, it is no longer missing

    def test_a_stale_invalid_assignments_file_is_sent_back_to_the_builder_not_raised_as_a_driver_error(self):
        d = self.driver()
        job = json.loads(d.jc("init", "x"))["job_id"]
        d.job = job
        (d.jdir / "tasks").mkdir(exist_ok=True)
        (d.jdir / "tasks" / "task-001.md").write_text("t")
        (d.jdir / "build").mkdir(exist_ok=True)
        (d.jdir / "build" / "assignments.md").write_text(
            "| task id | developer agent | repository | branch slug | wave |\n|---|---|---|---|---|\n| T009 | backend-developer | app | x | 1 |\n")
        fake = {"repos": {"app": {"integration_branch": "job-integration", "path": "p"}}, "epoch": 0, "worktrees": [],
                "invocations": [{"agent": "builder", "task": "plan", "status": "completed", "epoch": 0}]}
        d.state = lambda: fake
        calls = []
        d.builder_plan = lambda st, ep, feedback=None: calls.append(feedback)
        d.step_builder()  # a restart finds the old plan: it must go back to the Builder with the reason
        self.assertEqual(len(calls), 1)
        self.assertIn("valid task ids are: task-001", calls[0])

    def test_an_empty_repository_gets_a_scaffold_first_instruction_and_a_real_one_does_not(self):
        d = self.driver()  # self.repo holds only a README: nothing to build on
        self.assertTrue(d.is_greenfield())
        self.assertIn("task-001 MUST scaffold", d.greenfield_lines("planner")[0])
        self.assertIn("alone in wave 1", d.greenfield_lines("builder")[0])
        (self.repo / "package.json").write_text("{}")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "app")
        self.assertFalse(d.is_greenfield())
        self.assertEqual(d.greenfield_lines("planner"), [])

    def test_a_session_killed_mid_job_records_the_job_id_and_a_restart_resumes_it(self):
        import subprocess
        bare = self.root / "app.git"
        subprocess.run(["git", "clone", "--bare", str(self.repo), str(bare)], check=True, capture_output=True)

        def session():
            return factoryd.GithubSession(str(bare), self.root / "clone", adapters.OpenAICompatAdapter(sleep=lambda s: None),
                                          "echo build-ok", push=False, issues=False, idle_minutes=0, report=False,
                                          sleep=lambda s: None, log=lambda *a: None)
        s1 = session()
        s1.prepare()
        item = {"kind": "problem", "text": "Build a thing"}
        s1.claim(item)
        with mock.patch.object(factoryd.Driver, "run", side_effect=KeyboardInterrupt):  # the process is killed mid-job
            with self.assertRaises(KeyboardInterrupt):
                s1.run_job(item)
        job = item["job"]
        self.assertEqual(s1.tracker.state["problem_job"], job)  # the real id, not "pending"
        s2 = session()  # restart
        self.assertEqual([(u["origin"], u["job"]) for u in s2.unfinished()], [("problem", job)])
        s2.prepare()
        self.assertEqual(s2.run(), 0)  # it resumes that job (the mock model finishes it) instead of starting a second one
        self.assertEqual([r["job"] for r in s2.results], [job])
        self.assertEqual(jobctl.read_json(jobctl.job_dir(job) / "state.json")["status"], "COMPLETED")

    def test_each_developer_can_get_its_own_test_database(self):
        d = self.driver()
        tpl = "postgres://u:p@localhost:5432/app_{name}_test"
        wt = {"branch": "task-005-Task-005 plan/routes", "repo": "app"}
        with mock.patch.dict(os.environ, {"FACTORY_TEST_DB_TEMPLATE": tpl}):
            a = d.agent_env({"wt": wt})
            b = d.agent_env({"wt": {"branch": "task-006-web-client", "repo": "app"}})
            self.assertEqual(a["TEST_DATABASE_URL"], "postgres://u:p@localhost:5432/app_task_005_task_005_plan_routes_test")
            self.assertNotEqual(a["TEST_DATABASE_URL"], b["TEST_DATABASE_URL"])  # two developers never share a database
            self.assertTrue(a["TEST_DATABASE_URL"].endswith("_test"))  # the repository's setup refuses anything else
            self.assertEqual(d.agent_env({"wt": None}), {})  # non-developer agents keep the default
        self.assertEqual(d.agent_env({"wt": wt}), {})  # nothing configured: nothing changes
        with mock.patch.dict(os.environ, {"FACTORY_TEST_DB_TEMPLATE": "no-placeholder"}):
            self.assertEqual(d.agent_env({"wt": wt}), {})

    def test_agents_that_execute_many_cases_get_a_bigger_turn_budget(self):
        d = factoryd.Driver(None, adapters.OpenAICompatAdapter(base_url="http://h/v1"), max_turns=100)
        self.assertEqual(d.turns_for("backend-developer"), 100)  # a coding task keeps the base limit
        self.assertEqual(d.turns_for("qa-execution"), 300)  # dozens of test cases, each run and recorded
        self.assertEqual(d.turns_for("verification"), 200)
        self.assertEqual(factoryd.Driver(None, adapters.OpenAICompatAdapter(base_url="http://h/v1"), max_turns=40).turns_for("qa-execution"), 120)

    def test_a_command_that_leaves_a_server_running_returns_at_once_and_a_timeout_kills_the_command(self):
        import time as _t
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:  # the leftover background child may still hold the folder
            box = adapters.Sandbox(Path(t), [Path(t)], lambda p: None, lambda c: None)
            child = 'import subprocess, sys; subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"]); print("started")'
            t0 = _t.time()
            out = box.call("run_command", {"command": f'"{sys.executable}" -c \'{child}\'', "timeout_seconds": 60})
            self.assertLess(_t.time() - t0, 20)  # not 40 s: the background child does not hold the call open
            self.assertTrue(out.startswith("exit code 0"), out)
            self.assertIn("started", out)
            t0 = _t.time()
            out = box.call("run_command", {"command": f'"{sys.executable}" -c "import time; time.sleep(60)"', "timeout_seconds": 3})
            self.assertLess(_t.time() - t0, 25)
            self.assertTrue(out.startswith("exit code 124"), out)
            self.assertIn("TIMEOUT", out)
            out = box.call("run_command", {"command": f'"{sys.executable}" -c "print(1+1)"'})  # an ordinary command is unchanged
            self.assertIn("exit code 0", out)
            self.assertIn("2", out)

    def test_model_call_retries_are_configurable_for_a_flaky_connection(self):
        self.assertEqual(adapters.OpenAICompatAdapter(base_url="http://h/v1").retries, 6)  # the default is unchanged
        with mock.patch.dict(os.environ, {"FACTORY_LLM_RETRIES": "14"}):
            self.assertEqual(adapters.OpenAICompatAdapter(base_url="http://h/v1").retries, 14)
        self.assertEqual(adapters.OpenAICompatAdapter(base_url="http://h/v1", retries=3).retries, 3)  # an explicit value wins

    def test_learning_can_be_switched_off(self):
        import brain
        with mock.patch.dict(os.environ, {"FACTORY_LEARNING": "0"}):
            d = self.driver()
            job = json.loads(d.jc("init", "Add a login page"))["job_id"]
            d.job = job
            self.assertEqual(d.run(), 0)
        self.assertEqual(brain.load()["lessons"], [])
        self.assertNotIn("self-learning-brain", [i["agent"] for i in d.state()["invocations"]])

    def test_resume_after_the_process_dies_mid_run(self):
        d = self.driver()
        job = json.loads(d.jc("init", "Add a login page"))["job_id"]
        d.job = job
        calls = {"n": 0}
        real = d.work

        def dying(ctx, brief):
            calls["n"] += 1
            if calls["n"] == 3:
                raise KeyboardInterrupt  # the process is killed while an agent is running
            return real(ctx, brief)

        d.work = dying
        with self.assertRaises(KeyboardInterrupt):
            d.run()
        self.assertTrue(any(i["status"] == "running" for i in d.state()["invocations"]))
        d2 = self.driver(job)
        self.assertEqual(d2.run(), 0)  # recovers the orphaned invocation, carries on and ships
        st = d2.state()
        self.assertEqual(st["status"], "COMPLETED")
        self.assertTrue(any(i["status"] == "interrupted" for i in st["invocations"]))

    def test_buildathon_mode_refuses_claude_family_models(self):
        with mock.patch.dict(os.environ, {"FACTORY_LLM_MODEL": "claude-sonnet-5-5"}):
            code = factoryd.main(["run", "x", "--repo", f"app={self.repo}", "--build-cmd", "app=echo", "--no-report"])
        self.assertEqual(code, 5)
        self.assertEqual(self.llm.calls, 0)
        with self.assertRaises(adapters.AdapterError):
            adapters.OpenAICompatAdapter(base_url="https://api.anthropic.example/v1").validate("some-model")
        adapters.OpenAICompatAdapter(base_url="http://localhost:11434/v1").validate("qwen2.5-coder:32b")
        d = self.driver()
        job = json.loads(d.jc("init", "x"))["job_id"]
        with mock.patch.dict(os.environ, {"FACTORY_LLM_MODEL": "opus"}):
            with self.assertRaises(factoryd.Refused):
                d.job = job
                d.jc("invoke-start", "--job", job, "--agent", "planner", "--profile", "openai-compatible")
        # the Claude Code provider configuration is refused too in this mode
        with mock.patch.dict(os.environ):
            del os.environ["FACTORY_MODEL_PROFILE"]
            with self.assertRaises(factoryd.Refused):
                d.jc("invoke-start", "--job", job, "--agent", "planner")

    def test_adapter_retries_rate_limits_and_never_estimates_usage(self):
        self.llm.fail_next = 2
        ad = adapters.OpenAICompatAdapter(sleep=lambda s: None)
        box = adapters.Sandbox(self.root, [self.root], lambda p: None, lambda c: None)
        out = ad.run_agent(agent="planner", model="mock-open-model", system="s", brief="AGENT: planner\nJOB_DIR: x\nTASK: t",
                           sandbox=box, tool_names=[], max_turns=1)
        self.assertEqual(self.llm.calls, 3)  # two 429s, then success
        self.assertTrue(out["usage"][0]["usage_reported"])

    def test_sandbox_blocks_writes_outside_scope_and_secret_leaks(self):
        d = self.driver()
        job = json.loads(d.jc("init", "x"))["job_id"]
        d.job = job
        chk = d.write_check("planner", None)
        jd = d.jdir
        self.assertIsNone(chk(jd / "plan.md"))
        self.assertIn("own artifacts", chk(jd / "qa" / "test-cases.md"))
        self.assertIn("job folder", chk(self.root / "elsewhere.txt"))
        sh = d.shell_check("planner")
        self.assertIsNotNone(sh("python factory/tools/jobctl.py status"))
        self.assertIsNotNone(sh("git commit -am x"))
        self.assertIsNone(sh("ls -la"))
        dev = d.shell_check("backend-developer")
        self.assertIsNotNone(dev("git push origin main"))
        self.assertIsNone(dev("git commit -m x"))
        box = adapters.Sandbox(self.root, [self.root], lambda p: None, lambda c: None, secrets=[KEY])
        self.assertNotIn(KEY, box.call("run_command", {"command": "env"}))
        self.assertIn("FACTORY_LLM_API_KEY" not in box.call("run_command", {"command": "env"}) and "ok", "ok")


class SharedModelLimitsTests(unittest.TestCase):
    """Behaviour needed for the organisers' shared model: 131k context, ~13 tokens/s, 1-2 agents, token secrecy."""

    def test_old_tool_output_is_compacted_but_pairs_and_recent_turns_survive(self):
        big = "x" * 5000
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "brief"}]
        for i in range(30):
            msgs.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "write_file",
                                                                 "arguments": json.dumps({"path": "a", "content": big})}}]})
            msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": big})
        before = adapters.total_chars(msgs)
        self.assertGreater(adapters.compact(msgs), 0)
        self.assertLess(adapters.total_chars(msgs), before / 4)
        self.assertEqual(msgs[0]["content"], "sys")
        self.assertEqual(msgs[1]["content"], "brief")
        self.assertEqual(len(msgs[-1]["content"]), 5000)  # the latest turns are untouched
        ids = [c["id"] for m in msgs if m.get("tool_calls") for c in m["tool_calls"]]
        self.assertEqual(ids, [m["tool_call_id"] for m in msgs if m["role"] == "tool"])  # pairs still valid
        json.loads(msgs[2]["tool_calls"][0]["function"]["arguments"])  # arguments stay valid JSON

    def test_key_file_default_timeout_and_leak_scrubbing(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "key.txt"
            f.write_text("llm_abcdefghijklmnopqrstuvwx\n")
            with mock.patch.dict(os.environ, {"FACTORY_LLM_BASE_URL": "http://h/v1", "FACTORY_LLM_API_KEY_FILE": str(f)}):
                os.environ.pop("FACTORY_LLM_API_KEY", None)
                os.environ.pop("FACTORY_LLM_TIMEOUT", None)
                ad = adapters.OpenAICompatAdapter()
                self.assertEqual(ad._key, "llm_abcdefghijklmnopqrstuvwx")
                self.assertGreaterEqual(ad.timeout, 600)  # slow shared model: long answers are normal
            with mock.patch.dict(os.environ, {"FACTORY_LLM_BASE_URL": "http://h/v1",
                                              "FACTORY_LLM_API_KEY_FILE": str(Path(tmp) / "missing")}):
                os.environ.pop("FACTORY_LLM_API_KEY", None)
                with self.assertRaises(adapters.AdapterError):
                    adapters.OpenAICompatAdapter()
        box = adapters.Sandbox(Path("."), [Path(".")], lambda p: None, lambda c: None)
        self.assertEqual(box.scrub("token is llm_abcdefghijklmnopqrstuvwx ok"), "token is *** ok")
        self.assertEqual(box.scrub("llm_YOUR_TOKEN stays"), "llm_YOUR_TOKEN stays")  # the guide's placeholder

    def test_scanner_flags_a_committed_token_but_not_the_placeholder(self):
        import scan_brand
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notes.md").write_text("curl -H 'Authorization: Bearer llm_YOUR_TOKEN'\n")
            self.assertEqual(scan_brand.main(["--root", str(root)]), 0)
            (root / "buildathonLLM.txt").write_text("llm_abcdefghijklmnopqrstuvwx\n")
            self.assertEqual(scan_brand.main(["--root", str(root)]), 1)
        gi = (REPO / ".gitignore").read_text()
        for name in ("buildathonLLM.txt", ".env", "factory/jobs/"):
            self.assertIn(name, gi)

    def test_list_files_globstar_matches_top_level_files_and_skips_dependencies(self):
        with tempfile.TemporaryDirectory() as t:
            r = Path(t)
            (r / "sub").mkdir()
            (r / "node_modules").mkdir()
            for f in ("a.py", "sub/b.py", "node_modules/c.py", "README.md"):
                (r / f).write_text("x")
            box = adapters.Sandbox(r, [r], lambda p: None, lambda c: None)
            self.assertEqual(box.call("list_files", {"pattern": "**/*.py"}).split("\n"), ["a.py", "sub/b.py"])
            self.assertEqual(box.call("list_files", {"pattern": "*"}).split("\n"), ["README.md", "a.py"])
            self.assertIn("relative pattern", box.call("list_files", {"pattern": str(r / "*.py")}))

    def test_driver_defaults_to_two_parallel_agents(self):
        ad = adapters.OpenAICompatAdapter(base_url="http://h/v1")
        self.assertEqual(factoryd.Driver(None, ad).parallel, 2)


SHIM = r'''
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
rec = {"args": args, "prompt": prompt, "cwd": os.getcwd(),
       "env": {k: os.environ.get(k) for k in ("FACTORY_AGENT", "FACTORY_WORKTREE", "FACTORY_ROOT", "FACTORY_LLM_API_KEY",
                                              "FACTORY_TOKEN", "FACTORY_LLM_MODEL", "GIT_AUTHOR_NAME")},
       "system": open(args[args.index("--append-system-prompt-file") + 1]).read(),
       "settings": open(args[args.index("--settings") + 1]).read()}
open(os.environ["SHIM_OUT"], "w").write(json.dumps(rec))
sub = os.environ.get("SHIM_SUBTYPE", "success")
print(json.dumps({"type": "result", "subtype": sub, "is_error": sub != "success",
                  "result": "done.\n\nAGENT REPORT\nagent: x\nstatus: PASS\nsummary: s\noutputs: none\nissues: none",
                  "num_turns": 3, "duration_ms": 1500,
                  "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 20,
                                                       "cacheReadInputTokens": 100, "cacheCreationInputTokens": 5}}}))
'''


class ClaudeAdapterTests(unittest.TestCase):
    """The headless Claude Code adapter (development / verification only), tested with a stand-in `claude` program."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.shim = self.dir / "shim.py"
        self.shim.write_text(SHIM, encoding="utf-8")
        self.out = self.dir / "captured.json"
        (self.dir / "work").mkdir()
        (self.dir / "other").mkdir()
        self.env = mock.patch.dict(os.environ, {"SHIM_OUT": str(self.out), "FACTORY_LLM_API_KEY": "llm_abcdefghijklmnopqrstuvwx",
                                                "FACTORY_TOKEN": "ft_" + "a1b2c3d4" * 6, "FACTORY_LLM_MODEL": "sonnet"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def adapter(self):
        return adapters.ClaudeCodeAdapter(binary=[sys.executable, str(self.shim)], mode="development")

    def test_runs_the_agent_with_scoped_tools_hook_and_no_secrets(self):
        box = adapters.Sandbox(self.dir / "work", [self.dir / "work", self.dir / "other"], lambda p: None, lambda c: None,
                               env_extra={"GIT_AUTHOR_NAME": "Ctrl+Alt+Build"})
        res = self.adapter().run_agent(agent="planner", model="sonnet", system="SYS PROMPT", brief="THE BRIEF", sandbox=box,
                                       tool_names=["read_file", "write_file", "run_command"],
                                       extra={"worktree": None, "job_dir": "JD", "root": "ROOT"})
        got = json.loads(self.out.read_text())
        self.assertEqual(got["prompt"], "THE BRIEF")  # the brief goes through stdin
        self.assertEqual(got["system"], "SYS PROMPT")
        self.assertEqual(Path(got["cwd"]).resolve(), (self.dir / "work").resolve())
        a = got["args"]
        self.assertEqual(a[a.index("--allowedTools") + 1], "Read,Write,Bash")  # only this agent's tools
        self.assertIn("Agent", a[a.index("--disallowedTools") + 1])  # no nested agents
        self.assertEqual(Path(a[a.index("--add-dir") + 1]).resolve(), (self.dir / "other").resolve())
        self.assertEqual(a[a.index("--model") + 1], "sonnet")
        self.assertIn("guard.py", got["settings"])  # the write-scope hook is wired in
        self.assertIn("PreToolUse", got["settings"])
        self.assertEqual(got["env"]["FACTORY_AGENT"], "planner")
        self.assertEqual(got["env"]["GIT_AUTHOR_NAME"], "Ctrl+Alt+Build")
        for secret in ("FACTORY_LLM_API_KEY", "FACTORY_TOKEN", "FACTORY_LLM_MODEL"):
            self.assertIsNone(got["env"][secret], secret)  # secrets never reach the agent's process
        # usage is exactly what Claude Code reported, per model; cache writes count as input
        self.assertTrue(res["finished"])
        u = res["usage"][0]
        self.assertEqual((u["model"], u["input_tokens"], u["output_tokens"], u["cached_tokens"], u["usage_reported"]),
                         ("claude-sonnet-5-5", 15, 20, 100, True))
        self.assertEqual(adapters.parse_report(res["text"])["status"], "PASS")

    def test_a_developer_run_names_its_worktree_and_an_error_result_is_not_finished(self):
        wt = self.dir / "work"
        box = adapters.Sandbox(wt, [wt], lambda p: None, lambda c: None)
        with mock.patch.dict(os.environ, {"SHIM_SUBTYPE": "error_max_turns"}):
            res = self.adapter().run_agent(agent="backend-developer", model="sonnet", system="S", brief="B", sandbox=box,
                                           tool_names=["read_file"], extra={"worktree": str(wt), "job_dir": "JD", "root": "R"})
        self.assertFalse(res["finished"])
        self.assertEqual(json.loads(self.out.read_text())["env"]["FACTORY_WORKTREE"], str(wt))

    def test_refused_in_buildathon_mode_and_when_the_cli_is_missing(self):
        with self.assertRaises(adapters.AdapterError) as e:
            adapters.ClaudeCodeAdapter(binary=[sys.executable], mode="buildathon")
        self.assertIn("buildathon", str(e.exception))
        with mock.patch.dict(os.environ, {"FACTORY_CLAUDE_BIN": ""}), mock.patch("shutil.which", return_value=None):
            with self.assertRaises(adapters.AdapterError):
                adapters.ClaudeCodeAdapter(mode="development")
        self.assertEqual(factoryd.main(["check", "--adapter", "claude-code", "--mode", "buildathon"]), 5)

    def test_the_driver_picks_the_claude_profile_for_this_adapter(self):
        d = factoryd.Driver(None, self.adapter())
        self.assertEqual(d.profile, "claude-code")
        self.assertEqual(factoryd.Driver(None, adapters.OpenAICompatAdapter(base_url="http://h/v1")).profile, "openai-compatible")

    def test_the_guard_recognises_a_headless_agent_by_its_environment(self):
        root = self.dir / "root"
        jd = root / "factory" / "jobs" / "job-001"
        wt = self.dir / "wt"
        for p in (jd / "qa", wt):
            p.mkdir(parents=True)

        def guard(agent, path, **env):
            ev = {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": "x"}, "cwd": str(self.dir)}
            e = {**os.environ, "FACTORY_AGENT": agent, "FACTORY_ROOT": str(root), **env}
            r = subprocess.run([sys.executable, str(REPO / "factory" / "tools" / "guard.py")], input=json.dumps(ev),
                               capture_output=True, text=True, env=e)
            return "deny" if '"deny"' in r.stdout else "allow"
        self.assertEqual(guard("planner", jd.resolve() / "plan.md"), "allow")
        self.assertEqual(guard("planner", jd.resolve() / "qa" / "test-cases.md"), "deny")  # not its artifact
        self.assertEqual(guard("planner", jd.resolve() / "state.json"), "deny")
        self.assertEqual(guard("backend-developer", wt.resolve() / "src.py", FACTORY_WORKTREE=str(wt)), "allow")
        self.assertEqual(guard("backend-developer", (self.dir / "elsewhere.py").resolve(), FACTORY_WORKTREE=str(wt)), "deny")


class ProviderQuirkTests(unittest.TestCase):
    """Provider limits seen on free tiers: per-request token caps (HTTP 413) and provider-specific request knobs."""

    def run_with(self, post, tmpdir, tools=("read_file",)):
        ad = adapters.OpenAICompatAdapter(base_url="http://h/v1", sleep=lambda s: None)
        ad._post = post
        box = adapters.Sandbox(Path(tmpdir), [Path(tmpdir)], lambda p: None, lambda c: None)
        return ad.run_agent(agent="planner", model="m", system="s", brief="b", sandbox=box, tool_names=list(tools), max_turns=8)

    @staticmethod
    def reply(**msg):
        return {"model": "m", "choices": [{"message": {"role": "assistant", **msg}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    def test_a_413_triggers_compaction_and_one_retry(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "big.txt").write_text("x" * 3000)
            seen = {"n": 0}

            def post(body):
                seen["n"] += 1
                size = sum(len(m.get("content") or "") for m in body["messages"])
                if seen["n"] <= 3:
                    return self.reply(content=None, tool_calls=[{"id": f"c{seen['n']}", "type": "function", "function": {
                        "name": "read_file", "arguments": json.dumps({"path": "big.txt"})}}])
                if size > 7000:
                    raise adapters.AdapterError("model call failed: HTTP 413 Request too large (limit 8000 tokens per minute)")
                return self.reply(content="done")
            out = self.run_with(post, t)
        self.assertTrue(out["finished"])
        self.assertEqual(out["text"], "done")

    def test_a_413_that_cannot_be_helped_is_reported_not_swallowed(self):
        with tempfile.TemporaryDirectory() as t:
            def post(body):
                raise adapters.AdapterError("model call failed: HTTP 413 too large")
            with self.assertRaises(adapters.AdapterError):
                self.run_with(post, t)

    def test_an_unparseable_tool_call_is_retried_twice_then_reported(self):
        with tempfile.TemporaryDirectory() as t:
            seen = {"n": 0}

            def flaky(body):
                seen["n"] += 1
                if seen["n"] <= 2:
                    raise adapters.AdapterError("model call failed: HTTP 400 Parsing failed. See 'failed_generation'")
                return self.reply(content="recovered")
            self.assertEqual(self.run_with(flaky, t)["text"], "recovered")
            seen["n"] = -5  # never recovers

            def hopeless(body):
                raise adapters.AdapterError("model call failed: HTTP 400 tool_use_failed")
            with self.assertRaises(adapters.AdapterError):
                self.run_with(hopeless, t)

    def test_extra_json_is_added_but_cannot_override_the_conversation(self):
        sent = {}

        def post(body):
            sent.update(body)
            return self.reply(content="ok")
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {
                "FACTORY_LLM_EXTRA_JSON": json.dumps({"reasoning_effort": "low", "messages": [], "model": "evil"})}):
            self.run_with(post, t)
        self.assertEqual(sent["reasoning_effort"], "low")
        self.assertEqual(sent["model"], "m")
        self.assertTrue(sent["messages"])
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(os.environ, {"FACTORY_LLM_EXTRA_JSON": "{nope"}):
            with self.assertRaises(adapters.AdapterError):
                self.run_with(lambda b: self.reply(content="x"), t)


class InlineInputsTests(unittest.TestCase):
    def make_driver(self, tmp):
        root = Path(tmp)
        (root / "factory" / "config").mkdir(parents=True)
        shutil.copy(REPO / "factory/config/job-models.json", root / "factory/config/job-models.json")
        jobctl.set_root(root)
        jobctl.main(["init", "x"])
        d = factoryd.Driver("job-001", adapters.OpenAICompatAdapter(base_url="http://h/v1"))
        return d, root / "factory" / "jobs" / "job-001"

    def test_inlines_small_files_cuts_big_ones_and_respects_the_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, jd = self.make_driver(tmp)
            (jd / "plan.md").write_text("PLAN BODY")
            (jd / "tasks").mkdir(exist_ok=True)
            (jd / "tasks" / "task-001.md").write_text("T1")
            (jd / "tasks" / "task-002.md").write_text("T2" * 5000)  # over the per-file cut
            (jd / "notes.md").write_text("token llm_abcdefghijklmnopqrstuvwx")
            out = "\n".join(d.inline_inputs(["plan.md", "tasks/*.md", "notes.md", "missing.md"]))
            self.assertIn("INPUT FILE plan.md", out)
            self.assertIn("PLAN BODY", out)
            self.assertIn("cut here: read tasks/task-002.md", out)
            self.assertNotIn("llm_abcdefghijklmnop", out)  # secrets are masked
            self.assertNotIn("missing.md", out)  # a missing file is simply skipped
            small = "\n".join(d.inline_inputs(["plan.md", "tasks/*.md"], budget=40))
            self.assertIn("not inlined", small)  # over budget: told to read it instead
            self.assertEqual(d.inline_inputs(["nothing-here.md"]), [])
            (jd / "v-1.md").write_text("old")
            (jd / "v-2.md").write_text("new")
            latest = "\n".join(d.inline_inputs(["latest:v-*.md"]))
            self.assertIn("new", latest)
            self.assertNotIn("old", latest)


class FallbackTests(unittest.TestCase):
    """Automatic failover to a second provider while the first is out of quota or down."""

    def adapter(self, **kw):
        now = [1000.0]
        fb = {"base_url": "https://fallback.test/v1", "key": "fbkey", "model": "fb-model", "extra": {"reasoning_effort": "low"},
              "context": 7000, "cooldown": 300}
        ad = adapters.OpenAICompatAdapter(base_url="https://primary.test/v1", api_key="pkey", fallback=fb,
                                          sleep=lambda s: None, clock=lambda: now[0], **kw)
        ad.now = now
        ad.events = []
        ad.on_event = ad.events.append
        ad.calls = []
        return ad

    def wire(self, ad, primary_ok):
        def send(ep, body, retries):
            ad.calls.append((ep["base_url"].split("//")[1].split("/")[0], body["model"], retries, body.get("reasoning_effort")))
            if "primary" in ep["base_url"] and not primary_ok[0]:
                raise adapters.AdapterError(f"model call failed after {retries} attempts: HTTP 429 quota exhausted")
            return {"model": body["model"], "choices": [{"message": {"content": "ok"}}]}
        ad._send = send

    def test_a_primary_out_of_quota_switches_to_the_fallback_then_comes_back(self):
        ad = self.adapter()
        ok = [False]
        self.wire(ad, ok)
        self.assertEqual(ad._post({"model": "gem", "messages": []})["model"], "fb-model")
        self.assertEqual(ad.calls, [("primary.test", "gem", 2, None), ("fallback.test", "fb-model", 6, "low")])
        self.assertEqual(len(ad.events), 1)
        self.assertIn("fb-model", ad.events[0])
        self.assertTrue(ad.on_fallback())
        self.assertEqual(ad.context_limit(), 7000)  # the small-window fallback gets tighter compaction
        ad.calls.clear()
        ad._post({"model": "gem", "messages": []})  # within the cooldown: straight to the fallback, primary not hammered
        self.assertEqual([c[0] for c in ad.calls], ["fallback.test"])
        ad.now[0] += 301  # cooldown over: the primary is tried again
        ok[0] = True
        ad.calls.clear()
        self.assertEqual(ad._post({"model": "gem", "messages": []})["model"], "gem")
        self.assertEqual([c[0] for c in ad.calls], ["primary.test"])
        self.assertFalse(ad.on_fallback())
        self.assertEqual(ad.context_limit(), adapters.CONTEXT_TOKENS)

    def test_a_bad_key_or_wrong_url_is_never_hidden_behind_the_fallback(self):
        ad = self.adapter()

        def send(ep, body, retries):
            raise adapters.AdapterError("model call failed: HTTP 401 unauthorized")
        ad._send = send
        with self.assertRaises(adapters.AdapterError) as e:
            ad._post({"model": "gem", "messages": []})
        self.assertIn("401", str(e.exception))
        self.assertEqual(ad.events, [])
        self.assertFalse(ad.on_fallback())

    def test_the_fallback_cannot_override_the_conversation_and_is_held_to_the_model_policy(self):
        ad = self.adapter()
        ad.fallback["extra"] = {"messages": [], "model": "evil", "reasoning_effort": "low"}
        self.assertEqual(ad._fb_body({"model": "gem", "messages": [1]}), {"model": "fb-model", "messages": [1], "reasoning_effort": "low"})
        ad.validate("some-open-model")  # fine
        ad.fallback["model"] = "claude-sonnet-5-5"
        with self.assertRaises(adapters.AdapterError):
            ad.validate("some-open-model")  # buildathon mode refuses a Claude-family fallback too

    def test_no_fallback_means_the_old_behaviour_with_full_retries(self):
        ad = adapters.OpenAICompatAdapter(base_url="https://primary.test/v1", api_key="k", sleep=lambda s: None)
        seen = []

        def send(ep, body, retries):
            seen.append(retries)
            raise adapters.AdapterError(f"model call failed after {retries} attempts: HTTP 503")
        ad._send = send
        with self.assertRaises(adapters.AdapterError):
            ad._post({"model": "m", "messages": []})
        self.assertEqual(seen, [6])

    def test_the_fallback_is_configured_from_the_environment_and_the_key_stays_in_a_file(self):
        with tempfile.TemporaryDirectory() as t:
            kf = Path(t) / "k.txt"
            kf.write_text("gsk_abcdefghijklmnopqrstuvwx\n")
            env = {"FACTORY_LLM_BASE_URL": "https://p.test/v1", "FACTORY_LLM_API_KEY": "pk",
                   "FACTORY_LLM_FALLBACK_BASE_URL": "https://api.groq.test/openai/v1/", "FACTORY_LLM_FALLBACK_MODEL": "openai/gpt-oss-120b",
                   "FACTORY_LLM_FALLBACK_API_KEY_FILE": str(kf), "FACTORY_LLM_FALLBACK_EXTRA_JSON": '{"reasoning_effort": "low"}',
                   "FACTORY_LLM_FALLBACK_CONTEXT_TOKENS": "6500", "FACTORY_LLM_FALLBACK_COOLDOWN": "120"}
            with mock.patch.dict(os.environ, env):
                ad = adapters.OpenAICompatAdapter()
            fb = ad.fallback
            self.assertEqual((fb["base_url"], fb["model"], fb["key"], fb["context"], fb["cooldown"], fb["extra"]),
                             ("https://api.groq.test/openai/v1", "openai/gpt-oss-120b", "gsk_abcdefghijklmnopqrstuvwx", 6500, 120.0,
                              {"reasoning_effort": "low"}))
            with mock.patch.dict(os.environ, {**env, "FACTORY_LLM_FALLBACK_MODEL": ""}):
                with self.assertRaises(adapters.AdapterError):
                    adapters.OpenAICompatAdapter()  # a fallback URL without a model is a configuration error
            with mock.patch.dict(os.environ, {"FACTORY_LLM_BASE_URL": "https://p.test/v1", "FACTORY_LLM_API_KEY": "pk"}):
                os.environ.pop("FACTORY_LLM_FALLBACK_BASE_URL", None)
                self.assertIsNone(adapters.OpenAICompatAdapter().fallback)

    def test_the_conversation_is_made_acceptable_to_each_provider_after_a_failover(self):
        sig = {"google": {"thought_signature": "REAL"}}
        calls = [{"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}, "extra_content": sig},
                 {"id": "b", "type": "function", "function": {"name": "g", "arguments": "{}"}}]  # b came from another provider
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"},
                                           {"role": "assistant", "content": None, "tool_calls": calls},
                                           {"role": "tool", "tool_call_id": "a", "content": "ok"}]}
        gem = adapters.OpenAICompatAdapter._for_endpoint({"base_url": "https://generativelanguage.googleapis.com/v1beta/openai"}, body)
        tcs = gem["messages"][1]["tool_calls"]
        self.assertEqual(tcs[0]["extra_content"]["google"]["thought_signature"], "REAL")  # a real signature is kept
        self.assertEqual(tcs[1]["extra_content"]["google"]["thought_signature"], "skip_thought_signature_validator")
        other = adapters.OpenAICompatAdapter._for_endpoint({"base_url": "https://api.groq.com/openai/v1"}, body)
        self.assertTrue(all("extra_content" not in tc for tc in other["messages"][1]["tool_calls"]))  # Google's field is removed
        self.assertIn("extra_content", calls[0])  # the stored conversation itself is never modified
        self.assertEqual(other["messages"][0], body["messages"][0])
        self.assertEqual(adapters.OpenAICompatAdapter._for_endpoint({"base_url": "x"}, {"model": "m"}), {"model": "m"})

    def test_a_spent_key_fails_over_at_once_and_stays_on_the_fallback_for_an_hour(self):
        ad = self.adapter()
        calls = []

        def send(ep, body, retries):
            calls.append(ep["base_url"].split("//")[1].split("/")[0])
            if "primary" in ep["base_url"]:
                raise adapters.AdapterError("model call failed after 1 attempts: HTTP 402 insufficient credits")
            return {"model": body["model"], "choices": [{"message": {"content": "ok"}}]}
        ad._send = send
        ad._post({"model": "m", "messages": []})
        self.assertEqual(calls, ["primary.test", "fallback.test"])
        ad.now[0] += 1800  # half an hour later it is still on the fallback: a spent budget does not come back
        calls.clear()
        ad._post({"model": "m", "messages": []})
        self.assertEqual(calls, ["fallback.test"])
        ad.now[0] += 2000
        calls.clear()
        ad._post({"model": "m", "messages": []})
        self.assertEqual(calls[0], "primary.test")  # after the hour it tries the primary once more

    def test_http_402_and_a_403_about_limits_are_not_retried_but_a_plain_403_is_a_config_error(self):
        import io as _io
        import urllib.error as ue
        ad = adapters.OpenAICompatAdapter(base_url="https://p.test/v1", api_key="k", sleep=lambda s: None)
        sent = []

        def fake_urlopen(req, timeout=None):
            sent.append(1)
            code, text = fake_urlopen.reply
            raise ue.HTTPError(req.full_url, code, "x", {}, _io.BytesIO(text.encode()))
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            for reply, expect in (((402, "insufficient credits"), "failed after 1 attempts"),
                                  ((403, "Key limit exceeded"), "failed after 1 attempts"),
                                  ((403, "forbidden"), "model call failed: HTTP 403")):
                fake_urlopen.reply = reply
                sent.clear()
                with self.assertRaises(adapters.AdapterError) as e:
                    ad._send({"base_url": "https://p.test/v1", "key": "k"}, {"model": "m"}, 6)
                self.assertIn(expect, str(e.exception))
                self.assertEqual(len(sent), 1, reply)  # never retried six times

    def test_the_driver_logs_the_switch(self):
        ad = self.adapter()
        logs = []
        factoryd.Driver(None, ad, log=logs.append)
        ad.on_event("switching")
        self.assertEqual(logs, ["  switching"])


class SnapshotTests(unittest.TestCase):
    def test_snapshot_gives_context_without_secrets_or_junk(self):
        with tempfile.TemporaryDirectory() as t:
            r = Path(t)
            git(r, "init", "-b", "main")
            (r / "README.md").write_text("# demo\nhello")
            (r / "src").mkdir()
            (r / "src" / "app.py").write_text("print('x')\n")
            (r / "node_modules").mkdir()
            (r / "node_modules" / "dep.js").write_text("junk")
            (r / ".env").write_text("API=llm_abcdefghijklmnopqrstuvwx")
            (r / "pnpm-lock.yaml").write_text("lock")
            (r / "notes.txt").write_text("token llm_abcdefghijklmnopqrstuvwx inside")
            git(r, "add", "-A")
            git(r, "commit", "-m", "i")
            s = factoryd.repo_snapshot(str(r))
            self.assertIn("README.md", s)
            self.assertIn("print('x')", s)
            for bad in ("node_modules", ".env", "pnpm-lock", "llm_abcdefgh"):
                self.assertNotIn(bad, s)
            self.assertLess(len(factoryd.repo_snapshot(str(r), budget=60)), 400)  # the budget is respected
            self.assertEqual(factoryd.repo_snapshot(str(r / "nope")), "")  # not a repository: nothing, no crash


class SkillFormatTests(unittest.TestCase):
    """The skills must stay short AND keep every format the engine validates."""

    def skill(self, name):
        return (REPO / ".claude" / "skills" / name / "SKILL.md").read_text(encoding="utf-8")

    def test_every_agent_skill_has_the_brevity_rule(self):
        for name in ("planner", "qa-analysis", "qa-reviewer", "builder", "frontend-developer", "backend-developer",
                     "test-automation-developer", "documentation-developer", "qa-execution", "verification"):
            text = self.skill(name)
            self.assertIn("## Brevity (hard rule)", text, name)
            self.assertLess(text.index("## Brevity (hard rule)"), text.index("## Final report"), name)  # before the report
            self.assertIn("AGENT REPORT", text, name)

    def test_engine_formats_survive_the_shortening(self):
        header = "| Test Case ID | Requirement ID | Status | Expected result | Actual result | Evidence | Defect ID | Timestamp |"
        self.assertIn(header, self.skill("qa-execution"))
        for name in ("qa-reviewer", "verification"):
            self.assertIn("Final decision:", self.skill(name))
        self.assertIn("`| Defect ID | Severity | Test Case | Status |`", self.skill("qa-execution"))
        builder = self.skill("builder").lower()
        for heading in jobctl.BUILD_HEADINGS:  # build.md headings that builder-done requires
            self.assertIn(heading.split()[0], builder, heading)
        self.assertIn("build/assignments.md", builder)
        self.assertIn("task id | developer agent | repository | branch slug | wave", builder)
        planner = self.skill("planner")
        self.assertIn("tasks/task-NNN.md", planner)
        self.assertIn("`REQ-n`", planner + self.skill("qa-analysis"))
        qa = self.skill("qa-analysis")
        for qa_file in jobctl.QA_FILES:
            self.assertIn(qa_file, qa)

    def test_the_driver_repeats_the_brevity_rule_in_every_brief(self):
        d = factoryd.Driver(None, adapters.OpenAICompatAdapter(base_url="http://h/v1"))
        d.job = "job-001"
        with mock.patch.object(factoryd.Driver, "jdir", new_callable=mock.PropertyMock, return_value=Path("x")):
            self.assertIn("Brevity", d.brief("planner", "plan", [], None))


class ReporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "factory" / "config").mkdir(parents=True)
        shutil.copy(REPO / "factory/config/job-models.json", self.root / "factory/config/job-models.json")
        jobctl.set_root(self.root)
        jobctl.main(["init", "Add login"])
        self.job = "job-001"

    def tearDown(self):
        self.tmp.cleanup()

    def test_never_raises_never_leaks_and_respects_the_rate_limit(self):
        def boom(body):
            raise ConnectionError(f"cannot reach server (token {TOKEN})")
        r = rep.Reporter(self.job, url="http://x", token=TOKEN, interval=60, post=boom)
        self.assertFalse(r.send({"type": "heartbeat"}))
        self.assertNotIn(TOKEN, r.last_error)
        self.assertFalse(r.heartbeat())
        ok = rep.Reporter(self.job, url="http://x", token=TOKEN, post=lambda b: 202, clock=lambda: 1000.0)
        beats = [ok.send({"type": "heartbeat"}) for _ in range(40)]
        self.assertEqual(sum(beats), rep.RATE_HEARTBEAT)  # routine heartbeats leave headroom...
        changes = [ok.send({"type": "stage_change"}) for _ in range(40)]
        self.assertEqual(sum(changes), rep.RATE_PRIORITY - rep.RATE_HEARTBEAT)  # ...for state changes and done
        self.assertLessEqual(ok.sent, 30)  # never more than the server allows
        off = rep.Reporter(self.job, url=None, token="")
        self.assertFalse(off.enabled)
        self.assertFalse(off.send({"type": "heartbeat"}))  # disabled: local log only, no crash

    def test_done_is_only_sent_for_a_completed_job_and_first_message_repeats_pipeline_until_acked(self):
        sent = []
        r = rep.Reporter(self.job, url="http://x", token=TOKEN, post=lambda b: (sent.append(json.loads(b)), 202)[1])
        self.assertFalse(r.done())  # job is running: never claim to be finished
        self.assertEqual(sent, [])
        failing = {"on": True}

        def flaky(b):
            if failing["on"]:
                raise OSError("down")
            sent.append(json.loads(b))
            return 202
        r2 = rep.Reporter(self.job, url="http://x", token=TOKEN, post=flaky)
        r2.pipeline()
        failing["on"] = False
        r2.heartbeat()
        self.assertEqual(sent[0]["stages"], rep.PIPELINE)  # the lost pipeline message is repeated

    def test_stage_names_fit_the_protocol(self):
        self.assertTrue(1 <= len(rep.PIPELINE) <= 20 and len(set(rep.PIPELINE)) == len(rep.PIPELINE))
        self.assertTrue(all(len(s) <= 30 for s in rep.PIPELINE))
        self.assertEqual(rep.floor_url("http://h:8787"), "http://h:8787/v1/events")
        hb = rep.snapshot(self.job)
        self.assertEqual(hb["status"], "working")
        self.assertNotIn("usage", hb)  # no usage reported -> nothing invented


if __name__ == "__main__":
    unittest.main()
