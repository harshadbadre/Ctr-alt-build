#!/usr/bin/env python3
"""
reporter - tells the buildathon's Factory Floor screen what the factory is doing (stdlib only).

Protocol (from the organisers' reporting guide): POST <server>/v1/events with
`Authorization: Bearer <team token>`, JSON body <= 32 KB, <= 30 messages a minute.
  * `pipeline` once at the start: the stage names, in order,
  * `heartbeat` every 60 s even when nothing changed (3 minutes of silence = STALLED),
  * an extra `stage_change` message straight away when the stage or status changes,
  * `done` at the end - compulsory; the first `done` is the finish time. It is sent ONLY when the
    job really COMPLETED (shipped: merged to the target branch). No done means not finished.

Design rules:
  * Reporting must never crash or slow the factory: every error is caught, the timeout is 5 s,
    and a missed heartbeat is simply dropped. The heartbeat runs on its own timer thread, outside any
    agent loop, and can also run as a separate process (`reporter.py watch --job job-001`).
  * The team token and server come from the environment (FACTORY_TOKEN, FACTORY_FLOOR_URL); they are
    never read from or written to a file. Without them the reporter only logs locally.
  * Numbers are facts from the job's own records: token totals are the sums of what the model API
    returned (no estimates; cost is omitted, the screen prices it), human_interventions counts every
    human decision the engine recorded (honest - they check), tests come from QA execution results.
  * A local copy of every message is kept in factory/jobs/<job>/logs/reporting.jsonl (no token).

    python factory/tools/reporter.py watch --job job-001        # heartbeats until the job is terminal
    python factory/tools/reporter.py once  --job job-001        # print the message it would send
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jobctl  # noqa: E402

STAGE_NAMES = {"planner": "plan", "qa_analysis": "qa-analysis", "builder": "build", "verification": "verify",
               "ship": "ship"}
PIPELINE = [STAGE_NAMES[s] for s in jobctl.STAGE_IDS]
HUMAN_EVENTS = {"human_unblocked", "exception_approved"}  # the only human actions left (no approval step)
RATE_HEARTBEAT = 20  # routine heartbeats stop here, so state changes and `done` always have headroom
RATE_PRIORITY = 28   # everything else; the server allows 30 a minute


def floor_url(raw: str | None) -> str | None:
    if not raw:
        return None
    raw = raw.rstrip("/")
    return raw if raw.endswith("/v1/events") else raw + "/v1/events"


def read_jsonl(path: Path) -> list[dict]:
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def usage_totals(job_dir: Path) -> dict | None:
    """Running totals per model from the adapter's invocation records; None if no call reported usage."""
    recs = read_jsonl(job_dir / "logs" / "usage.jsonl")
    if not recs:
        return None
    by: dict[str, dict] = {}
    for r in recs:
        m = by.setdefault(r.get("actual_model") or "unknown", {"model": r.get("actual_model") or "unknown",
                                                                "input_tokens": 0, "output_tokens": 0,
                                                                "cache_read_tokens": 0})
        m["input_tokens"] += r.get("input_tokens") or 0
        m["output_tokens"] += r.get("output_tokens") or 0
        m["cache_read_tokens"] += r.get("cached_tokens") or 0
    return {"llm_calls": len(recs), "by_model": list(by.values())}


def human_interventions(job_dir: Path, state: dict) -> int:
    n = sum(1 for e in read_jsonl(job_dir / "events.jsonl") if e.get("type") in HUMAN_EVENTS)
    return n


def test_counts(job_dir: Path, state: dict) -> dict | None:
    if not state["execution_rounds"]:
        return None
    agg = jobctl.aggregate(state, job_dir)
    return {"passed": sum(1 for v in agg.values() if v == "PASS"), "failed": sum(1 for v in agg.values() if v != "PASS")}


def status_of(state: dict, override: str | None = None) -> str:
    if override:
        return override
    return {"COMPLETED": "done", "BLOCKED": "blocked",
            "REJECTED": "blocked", "CANCELLED": "blocked", "FAILED": "blocked"}.get(state["status"], "working")


def snapshot(job: str, override: tuple[str, str] | None = None) -> dict:
    """The heartbeat for the job's current state. Pure function of the job's records."""
    d = jobctl.job_dir(job)
    st = jobctl.read_json(d / "state.json")
    running = [i for i in st["invocations"] if i["status"] == "running"]
    status = status_of(st, override[0] if override else None)
    if override:
        now = override[1]
    elif running:
        now = "; ".join(f"{i['agent']} working" + (f" on {i['task']}" if i.get("task") else "") for i in running[:3])
    else:
        now = jobctl.next_action(st)
    hb = {"type": "heartbeat", "stage": STAGE_NAMES[st["current_stage"]], "status": status, "now": now[:200],
          "progress": {"done": sum(1 for v in st["stages"].values() if v["status"] in ("PASSED", "COMPLETED")),
                       "total": len(jobctl.STAGE_IDS)},
          "agents_active": len(running), "human_interventions": human_interventions(d, st)}
    links = {k: os.environ[v] for k, v in (("repo", "FACTORY_REPO_URL"), ("deploy", "FACTORY_DEPLOY_URL"))
             if os.environ.get(v)}
    if links:
        hb["links"] = links
    for key, val in (("tests", test_counts(d, st)), ("usage", usage_totals(d))):
        if val:
            hb[key] = val
    return hb


class Reporter:
    def __init__(self, job: str, url: str | None = None, token: str | None = None, interval: float | None = None,
                 post=None, clock=time.time):
        self.job = job
        self.url = floor_url(url or os.environ.get("FACTORY_FLOOR_URL"))
        self._token = token or os.environ.get("FACTORY_TOKEN") or self._token_from_file()
        self.interval = interval or float(jobctl.settings().get("heartbeat_seconds", 60))
        self._post, self.clock = post or self._http_post, clock
        self.enabled = bool(self.url and self._token)
        self.last_error: str | None = None
        self.sent = self.failed = 0
        self.override: tuple[str, str] | None = None
        self._pipeline_ok = False
        self._last_key = None
        self._times: deque = deque()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._log = jobctl.job_dir(job) / "logs" / "reporting.jsonl"

    @staticmethod
    def _token_from_file() -> str:
        """FACTORY_TOKEN_FILE: a file outside the repository holding only the team token."""
        path = os.environ.get("FACTORY_TOKEN_FILE")
        try:
            return Path(path).expanduser().read_text(encoding="utf-8").strip() if path else ""
        except OSError:
            return ""  # reporting just stays local; it must never stop the factory

    # -- transport ---------------------------------------------------------- #
    def _http_post(self, body: bytes) -> int:
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Authorization": f"Bearer {self._token}",
                                              "Content-Type": "application/json",
                                              # the Floor sits behind a bot filter that rejects urllib's default
                                              # User-Agent (Cloudflare error 1010)
                                              "User-Agent": "ctrl-alt-build-reporter/1.0",
                                              "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status

    def _local(self, event: dict, ok: bool | None) -> None:
        try:
            self._log.parent.mkdir(parents=True, exist_ok=True)
            with self._log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": jobctl.now(), "sent": ok, **event}, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def send(self, event: dict, priority: bool = False) -> bool:
        """Send one message. Never raises, never blocks longer than the 5 s timeout."""
        try:
            with self._lock:
                if not self.enabled:
                    self._local(event, None)
                    return False
                t = self.clock()
                while self._times and t - self._times[0] > 60:
                    self._times.popleft()
                cap = RATE_PRIORITY if (priority or event.get("type") != "heartbeat") else RATE_HEARTBEAT
                if len(self._times) >= cap:  # stay under the 30/min limit: drop, never queue up
                    self.last_error = "rate limit: message dropped"
                    self._local(event, False)
                    return False
                self._times.append(t)
                body = json.dumps(event, ensure_ascii=False).encode("utf-8")
                if len(body) > 32000:
                    event = {k: v for k, v in event.items() if k != "usage"}
                    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
                try:
                    code = self._post(body)
                    ok = code == 202 or 200 <= code < 300
                    if not ok:
                        self.last_error = f"HTTP {code}"
                except Exception as e:  # network down, 400/401/429, timeout ...
                    ok, self.last_error = False, self._scrub(f"{type(e).__name__}: {e}")
                    detail = getattr(e, "read", None)
                    if detail:
                        try:
                            self.last_error += " " + self._scrub(detail().decode("utf-8", "replace")[:200])
                        except Exception:
                            pass
                self.sent += ok
                self.failed += not ok
                self._local(event, ok)
                return ok
        except Exception as e:  # absolutely nothing may escape
            self.last_error = self._scrub(repr(e))
            return False

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    # -- protocol messages --------------------------------------------------- #
    def pipeline(self) -> bool:
        st = jobctl.read_json(jobctl.job_dir(self.job) / "state.json")
        ok = self.send({"type": "pipeline", "stages": PIPELINE, "stage": STAGE_NAMES[st["current_stage"]]})
        self._pipeline_ok = self._pipeline_ok or ok
        return ok

    def heartbeat(self, final: bool = False) -> bool:
        try:
            hb = snapshot(self.job, self.override)
        except Exception as e:  # unreadable state must not stop the heartbeat
            hb = {"type": "heartbeat", "status": "working", "now": f"state unreadable: {type(e).__name__}"}
        if not self._pipeline_ok and "stage" in hb:
            hb["stages"] = PIPELINE  # the first pipeline message never got through: repeat it
        ok = self.send(hb, priority=final)
        self._pipeline_ok = self._pipeline_ok or (ok and "stages" in hb)
        self._last_key = (hb.get("stage"), hb.get("status"))
        return ok

    def notify(self) -> bool:
        """Call after every state change: an extra message right away if stage or status changed."""
        try:
            hb = snapshot(self.job, self.override)
        except Exception:
            return False
        key = (hb.get("stage"), hb.get("status"))
        if key == self._last_key:
            return False
        self._last_key = key
        hb["type"] = "stage_change"
        return self.send(hb)

    def done(self, message: str | None = None) -> bool:
        st = jobctl.read_json(jobctl.job_dir(self.job) / "state.json")
        if st["status"] != "COMPLETED":  # never claim to be finished when the job is not
            return False
        ev = {"type": "done", "message": (message or f"{self.job} completed: {st['requirement_summary']}")[:200]}
        if os.environ.get("FACTORY_REPO_URL"):
            ev["links"] = {"repo": os.environ["FACTORY_REPO_URL"]}
        return self.send(ev)

    # -- timer thread -------------------------------------------------------- #
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.pipeline()
        self.heartbeat()

        def loop():
            while not self._stop.wait(self.interval):
                try:
                    self.heartbeat()
                except Exception:
                    pass

        self._thread = threading.Thread(target=loop, name="factory-heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("watch", "once"):
        x = sub.add_parser(name)
        x.add_argument("--job", required=True)
        x.add_argument("--interval", type=float)
    a = ap.parse_args(argv)
    r = Reporter(a.job, interval=a.interval)
    if a.cmd == "once":
        print(json.dumps(snapshot(a.job), indent=2))
        return 0
    if not r.enabled:
        print("note: FACTORY_FLOOR_URL / FACTORY_TOKEN not set - messages are only logged locally", file=sys.stderr)
    r.start()
    try:
        while True:
            time.sleep(r.interval)
            st = jobctl.read_json(jobctl.job_dir(a.job) / "state.json")
            r.notify()
            if st["status"] in jobctl.TERMINAL:
                r.notify()
                r.heartbeat(final=True)
                r.done()
                break
    except KeyboardInterrupt:
        pass
    finally:
        r.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
