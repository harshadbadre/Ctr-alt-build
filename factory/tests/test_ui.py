"""Tests for the dashboard backend (ui/server.py) and the run-management commands behind it."""
import http.client
import importlib.util
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "factory" / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import jobctl  # noqa: E402
import test_jobctl  # noqa: E402

spec = importlib.util.spec_from_file_location("ui_server", REPO / "ui" / "server.py")
ui_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui_server)

KEY = "test-key"


class DashboardBase(test_jobctl.VerifyBase):
    def setUp(self):
        super().setUp()  # a job whose Builder stage is PASSED, inside a temporary factory root
        self.spawned = []
        self.patch = mock.patch.object(ui_server.Writer, "spawn",
                                       lambda w, args, log: self.spawned.append(args) or mock.Mock(poll=lambda: None))
        self.patch.start()
        self.srv = ui_server.make_server(None, 0, True, key=KEY)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{ui_server.Handler.port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.patch.stop()
        super().tearDown()

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return json.loads(r.read())

    def get_err(self, path):
        try:
            urllib.request.urlopen(self.base + path)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
        self.fail("expected an HTTP error")

    def post(self, path, body=None, key=KEY):
        req = urllib.request.Request(self.base + path, data=json.dumps(body or {}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **({"X-Action-Key": key} if key else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def usage(self, job, rows):
        p = self.root / "factory" / "jobs" / job / "logs" / "usage.jsonl"
        p.parent.mkdir(exist_ok=True)
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


class ReadApiTests(DashboardBase):
    def test_overview_and_detail_reflect_the_real_state(self):
        o = self.get("/api/overview")
        j = o["jobs"][0]
        self.assertEqual((j["id"], j["status"], o["current"]), ("job-001", "RUNNING", "job-001"))
        self.assertEqual(j["progress"], {"done": 3, "total": 5})
        self.assertEqual(j["tasks"]["done"], 1)
        self.assertFalse(j["driver_alive"])
        d = self.get("/api/jobs/job-001")
        self.assertEqual([s["id"] for s in d["stages"]], jobctl.STAGE_IDS)
        b = next(s for s in d["stages"] if s["id"] == "builder")
        self.assertEqual(b["status"], "PASSED")
        self.assertIn("build.md", [a["path"] for a in b["artifacts"]])
        self.assertEqual(d["builder"]["worktrees"][0]["commits"][0]["subject"], "feat: frontend-developer")
        self.assertEqual(d["qa"]["test_cases"], 2)
        self.assertIsNone(d["verification"]["totals"])  # nothing executed yet: nothing invented
        self.assertIn("Original requirement", d["requirement"])
        self.end_exec(self.execute([("TC-1", "PASS", None), ("TC-2", "FAIL", "high")], 1), 1)
        v = self.get("/api/jobs/job-001")["verification"]
        self.assertEqual(v["totals"], {"total": 2, "passed": 1, "failed": 1, "blocked": 0, "not_executed": 0})
        self.assertEqual(v["defects"][0]["id"], "DEF-2")
        self.assertFalse(v["defects"][0]["resolved"])
        self.assertEqual(self.get_err("/api/jobs/job-999")[0], 404)

    def test_tokens_are_per_job_and_never_estimated(self):
        self.usage("job-001", [
            {"agent_id": "planner", "subagent_id": "inv-001", "stage": "planner", "invocation": "inv-001", "task_id": "plan",
             "actual_model": "m1", "input_tokens": 100, "output_tokens": 20, "cached_tokens": 40, "duration": 3.5,
             "status": "ok", "provider": "openai-compatible"},
            {"agent_id": "planner", "subagent_id": "inv-001", "stage": "planner", "invocation": "inv-001", "task_id": "plan",
             "actual_model": "m1", "input_tokens": None, "output_tokens": None, "cached_tokens": None, "duration": 1.0,
             "status": "ok", "provider": "openai-compatible"}])
        t = self.get("/api/jobs/job-001/tokens")
        self.assertEqual((t["totals"]["input"], t["totals"]["output"], t["totals"]["total"], t["totals"]["calls"]),
                         (100, 20, 120, 2))
        self.assertEqual(t["unreported_calls"], 1)  # counted, not estimated
        self.assertFalse(t["cost"]["available"])
        self.assertEqual(t["by_agent"][0]["agent"], "planner")
        self.assertEqual(t["models"][0]["model"], "m1")
        jobctl.main(["init", "second job", "--job", "job-002"])
        t2 = self.get("/api/jobs/job-002/tokens")  # another run: never combined
        self.assertFalse(t2["available"])
        self.assertIsNone(t2["totals"]["input"])
        self.assertEqual(self.get("/api/jobs/job-001/tokens")["totals"]["input"], 100)

    def test_file_endpoint_hides_state_blocks_traversal_and_masks_secrets(self):
        (self.d / "notes.md").write_text("token llm_abcdefghijklmnopqrstuvwx and plain text")
        f = self.get("/api/jobs/job-001/file?path=notes.md")
        self.assertNotIn("llm_abcdefghijklmnop", f["text"])
        self.assertIn("plain text", f["text"])
        self.assertEqual(self.get_err("/api/jobs/job-001/file?path=state.json")[0], 404)
        self.assertEqual(self.get_err("/api/jobs/job-001/file?path=../job-002/state.json")[0], 404)
        self.assertEqual(self.get_err("/api/jobs/job-001/file?path=../../../factory/config/job-models.json")[0], 404)

    def test_static_files_are_confined_and_host_header_is_checked(self):
        port = ui_server.Handler.port
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", "/../../factory/tools/guard.py")
        self.assertEqual(c.getresponse().status, 404)
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request("GET", "/api/overview", headers={"Host": "evil.example"})
        self.assertEqual(c.getresponse().status, 403)  # DNS-rebinding protection
        if (REPO / "ui" / "static" / "index.html").exists():
            c = http.client.HTTPConnection("127.0.0.1", port)
            c.request("GET", "/")
            r = c.getresponse()
            self.assertEqual(r.status, 200)
            self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))

    def test_settings_never_contain_secrets(self):
        with mock.patch.dict(os.environ, {"FACTORY_LLM_API_KEY": "llm_abcdefghijklmnopqrstuvwx",
                                          "FACTORY_LLM_BASE_URL": "http://h/v1", "FACTORY_LLM_MODEL": "qwen-test"}):
            s = self.get("/api/settings")
        self.assertNotIn("llm_abcdefghijklmnop", json.dumps(s))
        self.assertTrue(s["endpoint"]["key_present"])
        self.assertEqual(s["endpoint"]["base_url"], "http://h/v1")
        self.assertEqual(s["runtime_mode"], "buildathon")

    def test_pid_liveness_check_is_safe(self):
        self.assertTrue(jobctl.pid_alive(os.getpid()))
        self.assertFalse(jobctl.pid_alive(999999))
        self.assertFalse(jobctl.pid_alive(0))


class WriteApiTests(DashboardBase):
    def test_writes_need_the_action_key(self):
        self.assertEqual(self.post("/api/jobs/job-001/cancel", {}, key=None)[0], 403)
        self.assertEqual(self.post("/api/jobs/job-001/cancel", {}, key="wrong")[0], 403)
        self.assertEqual(self.get("/api/jobs/job-001")["status"], "RUNNING")

    def test_there_is_no_decide_endpoint_and_ship_is_reported_in_the_job_detail(self):
        self.pass_everything()
        code, _ = self.post("/api/jobs/job-001/decide", {"decision": "approve", "confirm": "job-001"})
        self.assertEqual(code, 404)  # no approval step exists any more
        d = self.get("/api/jobs/job-001")
        self.assertNotIn("human", d)
        self.assertEqual(d["ship"], {"status": "PENDING", "at": None, "merge_commits": [], "error": None, "package": None})
        self.assertEqual(self.get("/api/overview")["jobs"][0]["ship"], {"status": "PENDING"})
        self.assertEqual([x["id"] for x in d["stages"]][-1], "ship")
        jobctl.main(["ship", "--job", self.job])
        d = self.get("/api/jobs/job-001")
        self.assertEqual((d["status"], d["ship"]["status"], d["ship"]["package"]), ("COMPLETED", "COMPLETED", "ship.md"))
        self.assertEqual(d["ship"]["merge_commits"][0]["repo"], "app")
        self.assertFalse(d["ship"]["merge_commits"][0]["pushed"])
        self.assertEqual(self.git(self.repo, "show", "main:fe.txt"), "x")
        self.assertIn("Ship", self.get("/api/jobs/job-001/file?path=ship.md")["text"])

    def test_learning_is_visible_and_can_be_cleared_only_with_the_exact_confirmation(self):
        import brain
        self.assertEqual(self.get("/api/learning")["summary"]["lessons"], 0)  # empty is fine
        kb = brain.load()
        brain.add_lesson(kb, ["planner"], "planning", "Name repos", "Name the repository in every task file you write for the plan.", "mined", "job-001/inv-001")
        brain.save(kb, "test", {})
        d = self.get("/api/learning")
        self.assertEqual((d["summary"]["lessons"], d["summary"]["active"]), (1, 1))
        self.assertEqual(d["lessons"][0]["agents"], ["planner"])
        self.assertEqual(self.post("/api/learning/clear", {"confirm": "CLEAR LESSONS"}, key=None)[0], 403)  # needs the action key
        self.assertEqual(self.post("/api/learning/clear", {"confirm": "yes"})[0], 400)
        self.assertEqual(self.get("/api/learning")["summary"]["lessons"], 1)
        code, r = self.post("/api/learning/clear", {"confirm": "CLEAR LESSONS"})
        self.assertEqual((code, r["removed"]), (200, 1))
        self.assertEqual(self.get("/api/learning")["summary"]["lessons"], 0)

    def test_cancel_then_delete_removes_only_that_job_and_keeps_the_repository(self):
        self.assertEqual(self.post("/api/jobs/job-001/delete", {"confirm": "job-001"})[0], 400)  # active run
        code, r = self.post("/api/jobs/job-001/cancel", {"reason": "test"})
        self.assertEqual((code, self.state()["status"]), (200, "CANCELLED"))
        ip = Path(self.state()["repos"]["app"]["integration_path"])
        prev = self.get("/api/jobs/job-001/delete-preview")
        self.assertTrue(prev["deletable"], prev["blockers"])
        self.assertTrue(any(a["path"] == "plan.md" for a in prev["artifacts"]))
        self.assertTrue(any(w["path"] == str(ip) for w in prev["worktrees"]))
        (ip / "fe.txt").write_text("a tracked file edited by hand")  # tracked work must block deletion
        self.assertFalse(self.get("/api/jobs/job-001/delete-preview")["deletable"])
        self.assertEqual(self.post("/api/jobs/job-001/delete", {"confirm": "job-001"})[0], 400)
        self.git(ip, "checkout", "--", "fe.txt")
        (ip / "build-output.tmp").write_text("untracked build output")  # untracked output must not block
        self.assertEqual(self.post("/api/jobs/job-001/delete", {"confirm": "nope"})[0], 400)  # typed id required
        code, r = self.post("/api/jobs/job-001/delete", {"confirm": "job-001"})
        self.assertEqual(code, 200, r)
        self.assertFalse(self.d.exists())
        self.assertFalse(ip.exists())
        self.assertIn("job-001-integration", self.git(self.repo, "branch", "--list"))  # history stays in the repo
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.main_sha)
        self.assertTrue((self.repo / "app.txt").exists())
        audit = (self.root / "factory" / "history" / "deletions.jsonl").read_text()
        self.assertIn("job-001", audit)
        self.assertEqual(self.get("/api/overview")["jobs"], [])

    def test_clear_past_runs_excludes_active_runs_and_needs_exact_confirmation(self):
        jobctl.main(["cancel", "--job", "job-001", "--reason", "done with it"])
        jobctl.main(["init", "still working", "--job", "job-002"])
        p = self.get("/api/runs/clear-preview")
        self.assertEqual((p["count"], [j["id"] for j in p["jobs"]], p["excluded_active"]), (1, ["job-001"], ["job-002"]))
        self.assertEqual(self.post("/api/runs/clear", {"confirm": "CLEAR 2"})[0], 400)
        self.assertEqual(self.post("/api/runs/clear", {"confirm": "yes"})[0], 400)
        self.assertTrue(self.d.exists())
        code, r = self.post("/api/runs/clear", {"confirm": "CLEAR 1"})
        self.assertEqual((code, r["deleted"]), (200, ["job-001"]))
        self.assertFalse(self.d.exists())
        self.assertTrue((self.root / "factory" / "jobs" / "job-002").exists())  # the active run is untouched
        self.assertTrue((self.repo / "app.txt").exists())  # source repositories untouched
        self.assertTrue((self.root / "factory" / "config" / "job-models.json").exists())  # configuration untouched

    def test_model_overrides_respect_the_buildathon_policy_and_are_audited(self):
        cfg = json.loads((self.root / "factory/config/job-models.json").read_text())
        cfg["profiles"] = {"openai-compatible": {"provider": "openai-compatible", "default_model_env": "FACTORY_LLM_MODEL", "agents": {}}}
        (self.root / "factory/config/job-models.json").write_text(json.dumps(cfg))
        with mock.patch.dict(os.environ, {"FACTORY_RUNTIME_MODE": "buildathon", "FACTORY_LLM_MODEL": "qwen-test"}):
            code, r = self.post("/api/settings/model", {"agent": "planner", "model": "claude-sonnet-5-5"})
            self.assertEqual(code, 400)
            self.assertIn("not allowed in buildathon mode", r["error"])
            self.assertEqual(self.post("/api/settings/model", {"agent": "planner", "model": "qwen3-coder-next"})[0], 200)
            a = {x["agent"]: x for x in self.get("/api/settings")["agents"]}
            self.assertEqual((a["planner"]["model"], a["planner"]["source"]), ("qwen3-coder-next", "override"))
            self.assertEqual(a["builder"]["source"], "default")
            self.assertEqual(self.post("/api/settings/model", {"agent": "planner", "model": None})[0], 200)
            self.assertEqual({x["agent"]: x for x in self.get("/api/settings")["agents"]}["planner"]["source"], "default")
            self.assertEqual(self.post("/api/settings/model", {"agent": "nobody", "model": "x"})[0], 400)
        self.assertIn("set-model", (self.root / "factory/history/config.jsonl").read_text())

    def test_start_validates_before_launching_anything(self):
        self.assertEqual(self.post("/api/runs/start", {"requirement": "", "repos": []})[0], 400)
        code, r = self.post("/api/runs/start", {"requirement": "x", "repos": [{"name": "app", "path": str(self.root / "nope")}],
                                                "build_cmds": {"app": "echo"}})
        self.assertEqual(code, 400)
        self.assertIn("not a git repository", r["error"])
        code, r = self.post("/api/runs/start", {"requirement": "x", "repos": [{"name": "app", "path": str(self.repo)}],
                                                "build_cmds": {}})
        self.assertIn("build/test command", r["error"])
        self.assertEqual(self.spawned, [])

    def test_resume_of_a_verified_job_restarts_the_driver_so_it_can_ship(self):
        self.pass_everything()
        code, _ = self.post("/api/jobs/job-001/resume", {})
        self.assertEqual(code, 200)
        self.assertEqual(self.spawned, [["resume", "--job", "job-001"]])


if __name__ == "__main__":
    unittest.main()
