"""
Dashboard server tests: read-only views over a real (temporary) factory run, and the
request inbox's validation and security rules. Run with the factoryctl tests:
    python -m unittest discover -s factory/tests -v
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from test_factoryctl import FactoryTestCase, REPO, RUN  # noqa: F401  (shared temp-root fixture)

sys.path.insert(0, str(REPO / "factory" / "dashboard"))
import app as dash  # noqa: E402
import factoryctl as fx  # noqa: E402


class DashboardTests(FactoryTestCase):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), dash.Handler)
        self.srv.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.status, r.headers, r.read().decode("utf-8")

    def getj(self, path):
        return json.loads(self.get(path)[2])

    def post(self, body, token=None, origin=None):
        data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + "/api/requests", data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Factory-Token": token if token is not None else dash.TOKEN,
                                              **({"Origin": origin} if origin else {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_views_reflect_real_state_only(self):
        ov = self.getj("/api/overview")
        self.assertEqual(ov["cards"]["total_runs"], 0)  # empty factory -> nothing invented
        self.to_backlog()
        self.through_design()
        ov = self.getj("/api/overview")
        self.assertEqual(ov["cards"]["total_runs"], 1)
        self.assertEqual(ov["cards"]["total_tokens"], 0)
        self.assertIsNone(ov["cards"]["total_cost_usd"])
        self.assertEqual((ov["runs"][0]["stages_total"], ov["runs"][0]["stories_delivered"]), (19, 0))
        run = self.getj(f"/api/runs/{RUN}")
        self.assertEqual(run["run"]["workflow_version"], 3)
        self.assertEqual(len(run["stages"]), 19)
        self.assertEqual(len(run["agents"]), 12)
        stories = run["stories"]
        self.assertEqual([s["id"] for s in stories["rows"]], ["US-001", "US-002"])
        self.assertEqual((stories["next"]["can_start"], stories["next"]["eligible"]), (True, ["US-001"]))
        st = {s["id"]: s for s in run["stages"]}
        self.assertEqual(st["design_review"]["status"], "completed")
        self.assertEqual(st["design_review"]["review"]["attempts"], 1)
        self.assertEqual({r["name"] for r in run["git"]["repos"]}, {"frontend", "backend"})
        ui = next(a for a in run["agents"] if a["agent"] == "ui-ux")
        self.assertEqual(ui["status"], "completed")
        self.assertIsNone(ui["usage"])  # no transcript -> unavailable, not guessed
        status, headers, html = self.get("/")
        self.assertIn(dash.TOKEN, html)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])

    def test_work_on_next_story_request(self):
        self.fx("init", "--problem", "p")
        nxt = {"type": "story_next", "run": RUN}
        code, j = self.post(nxt)
        self.assertEqual(code, 400)
        self.assertIn("needs Product Discovery", j["error"])  # discovery/requirements/design/QA prep not done
        self.to_backlog(run="factory-run-002")
        self.through_design(run="factory-run-002")
        nxt = {"type": "story_next", "run": "factory-run-002"}
        self.assertEqual(self.post(nxt, token="wrong")[0], 403)
        self.assertEqual(self.post(nxt, origin="http://evil.example")[0], 403)
        self.assertIn("not eligible", self.post({**nxt, "story": "US-002"})[1]["error"])  # depends on US-001
        code, j = self.post(nxt)
        self.assertEqual(code, 201)
        self.assertEqual(self.post(nxt)[0], 400)  # one pending command at a time
        # The dashboard started nothing itself
        self.assertIsNone(self.state("factory-run-002")["current_story"])
        self.assertTrue(self.getj("/api/runs/factory-run-002")["stories"]["next"]["pending_request"])
        out = self.jout("story-start", "factory-run-002", "--request", j["request"]["id"])
        self.assertEqual(out["story"], "US-001")
        self.assertEqual(fx.pending_requests("factory-run-002"), [])  # archived with its outcome
        ev = [json.loads(x) for x in (self.rundir_of("factory-run-002") / "events.jsonl").read_text().splitlines()]
        self.assertEqual(ev[-1]["data"]["source"], "dashboard")

    def test_story_delivery_approval_request(self):
        self.to_backlog()
        self.through_design()
        self.fx("story-start", RUN, "--source", "chat", "--quote", "work on next story")
        base = {"type": "approval", "run": RUN, "gate": "story_delivery", "decision": "approve"}
        self.assertIn("not waiting", self.post(base)[1]["error"])
        self.story_cycle("US-001", "sign-in")
        self.assertIn("comment", self.post({**base, "decision": "reject"})[1]["error"])
        appr = next(a for a in self.getj(f"/api/runs/{RUN}")["approvals"] if a["gate"] == "story_delivery")
        self.assertEqual((appr["status"], appr["story"]), ("waiting", "US-001"))
        self.assertTrue(any(r["label"] == "Final QA" and r["status"] == "PASS" for r in appr["reviews"]))
        code, j = self.post({**base, "comment": "Looks good"})
        self.assertEqual((code, j["request"]["story"]), (201, "US-001"))
        self.assertEqual(self.state()["approvals"]["story_delivery"]["status"], "waiting")  # not decided by the dashboard
        self.fx("gate-decide", RUN, "story_delivery", "--decision", "approve", "--request", j["request"]["id"])
        run = self.getj(f"/api/runs/{RUN}")
        self.assertEqual(next(s for s in run["stories"]["rows"] if s["id"] == "US-001")["status"], "delivered")
        self.assertEqual(run["stories"]["next"]["eligible"], ["US-002"])
        self.assertEqual(run["run"]["waiting"]["kind"], "next_story")

    def test_archived_workflow_runs_are_read_only_for_requests(self):
        self.fx("init", "--problem", "p")
        st = self.state()
        st["workflow_version"] = 2
        (self.rundir / "state.json").write_text(json.dumps(st), encoding="utf-8")
        self.fx("verify", RUN, "--rebaseline", "--reason", "test: simulate an archived v2 run")
        self.assertIn("read-only", self.post({"type": "story_next", "run": RUN})[1]["error"])
        self.assertEqual(len(self.getj(f"/api/runs/{RUN}")["agents"]), 17)  # v2 runs show their own agents

    def test_knowledge_requests_are_validated(self):
        self.to_backlog()
        self.fx("run-close", RUN, "--source", "chat", "--quote", "stop")
        self.artifact("learning/lessons-proposed.json", json.dumps({"lessons": [
            {"category": "qa_coverage", "scope": "general", "title": "Test empty lists", "description": "Lists were untested when empty.",
             "kind": "hypothesis", "confidence": "low", "evidence": [{"artifact": "discovery/discovery.md"}]}]}))
        self.fx("kb-ingest", RUN)
        kv = self.getj("/api/knowledge")
        self.assertEqual((kv["counts"]["proposed"], kv["lessons"][0]["id"]), (1, "LSN-0001"))
        self.assertEqual(self.post({"type": "kb_deactivate", "lesson": "LSN-0001"})[0], 400)  # not approved yet
        self.assertEqual(self.post({"type": "kb_approve", "lesson": "LSN-9999"})[0], 400)
        self.assertIn("CLEAR KNOWLEDGE BASE", self.post({"type": "kb_clear", "confirm": "yes"})[1]["error"])
        code, j = self.post({"type": "kb_approve", "lesson": "LSN-0001"})
        self.assertEqual(code, 201)
        self.assertEqual(self.post({"type": "kb_delete", "lesson": "LSN-0001"})[0], 400)  # one pending per lesson
        self.assertEqual(self.getj("/api/knowledge")["lessons"][0]["status"], "proposed")  # not applied by the dashboard
        self.fx("sync")
        self.assertEqual(self.getj("/api/knowledge")["lessons"][0]["status"], "approved")
        self.assertEqual(self.getj("/api/overview")["cards"]["lessons_approved"], 1)

    def test_model_requests_are_validated(self):
        self.assertEqual(self.post({"type": "model_assign", "agent": "qa", "provider": "claude-code", "model": "imaginary"})[0], 400)
        for retired in ("product-manager", "scope-dependency-discovery"):
            self.assertEqual(self.post({"type": "model_assign", "agent": retired, "provider": "claude-code",
                                        "model": "opus"})[0], 400)  # retired agents
        code, j = self.post({"type": "model_assign", "agent": "product-discovery", "provider": "claude-code", "model": "opus"})
        self.assertEqual(code, 201)
        models = self.getj("/api/models")
        self.assertEqual(len(models["pending"]), 1)
        self.fx("inbox-apply", j["request"]["id"])
        models = self.getj("/api/models")
        self.assertEqual(next(a for a in models["agents"] if a["agent"] == "product-discovery")["effective"]["model"], "opus")

    def test_artifacts_are_sandboxed_and_contained(self):
        self.fx("init", "--problem", "p")
        self.artifact("designs/v1/screens/home.html", "<script>alert(1)</script>")
        self.artifact("brd/brd.md", "token: api_key = sk-ant-THISISNOTAREALKEY1234567890")
        _, headers, _ = self.get(f"/api/runs/{RUN}/artifact?path=designs/v1/screens/home.html&mode=raw")
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        _, _, body = self.get(f"/api/runs/{RUN}/artifact?path=brd/brd.md")
        self.assertNotIn("sk-ant-THISISNOTAREALKEY", body)
        self.assertIn("[REDACTED]", body)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get(f"/api/runs/{RUN}/artifact?path=../../../factory/config/models.json")
        self.assertEqual(cm.exception.code, 404)
        cm.exception.close()
        paths = [a["path"] for a in self.getj(f"/api/runs/{RUN}/artifacts")]
        self.assertIn("brd/brd.md", paths)
        self.assertNotIn("state.json", paths)


if __name__ == "__main__":
    import unittest
    unittest.main()
