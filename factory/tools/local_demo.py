#!/usr/bin/env python3
"""
local_demo - a practice run of the whole factory on a tiny sample project, on this machine.

Everything happens under workspace/demo/ (git-ignored): a sample git repository, an isolated copy of the
factory's skills and config (so the real project's jobs stay untouched) and the job state. Factory Floor
reporting is ALWAYS off here: the Floor variables are removed from the child process and --no-report is set.

    python factory/tools/local_demo.py setup            # (re)create the sample repo + scratch factory (asks nothing)
    python factory/tools/local_demo.py run              # run a real job with the configured model
    python factory/tools/local_demo.py resume --job job-001
    python factory/tools/local_demo.py status [--job job-001]
    python factory/tools/local_demo.py run --print-only # show the exact command, run nothing

Model settings come from the environment (FACTORY_LLM_BASE_URL, FACTORY_LLM_MODEL, FACTORY_LLM_API_KEY or
FACTORY_LLM_API_KEY_FILE). If they are unset, the organisers' endpoint and model are used and the key is read
from ~/.factory/llm_key when that file exists. The token is never printed or copied.

--mock uses the built-in fake model server instead (no key, no real model) to try the plumbing.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEMO = Path(os.environ.get("FACTORY_DEMO_DIR") or REPO / "workspace" / "demo").resolve()  # must stay inside workspace/ and start with "demo"
ROOT = DEMO / "root"          # scratch FACTORY_ROOT: skills, config, jobs
APP = DEMO / "app"            # the sample project the factory works on
REQ = DEMO / "requirement.md"
DEFAULT_URL = "https://tokens.therixai.com/v1"
DEFAULT_MODEL = "qwen3-coder-next"
DEFAULT_KEY_FILE = Path.home() / ".factory" / "llm_key"
BUILD_CMD = "python -m unittest discover -s tests"
FLOOR_VARS = ("FACTORY_FLOOR_URL", "FACTORY_TOKEN", "FACTORY_TOKEN_FILE")

REQUIREMENT = """# Add a divide function

The sample project `app` has a small module `calc.py` with `add` and `subtract` and tests in `tests/`.

Add a function `divide(a, b)` to `calc.py`:
- it returns `a / b` as a float;
- when `b` is 0 it raises `ValueError("division by zero")`;
- it must not change the behaviour of `add` and `subtract`.

Add unit tests for `divide` (normal division, a negative number, and division by zero) in the existing test file
style, and add one line about `divide` to the README. The existing tests must still pass.
"""


def git(path: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(path), "-c", "user.name=Demo Setup", "-c", "user.email=demo@users.noreply.invalid",
                        *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def setup() -> None:
    if DEMO.exists():
        if (REPO / "workspace") not in DEMO.parents or not DEMO.name.startswith("demo"):
            raise SystemExit("refusing to delete an unexpected folder")
        def force(fn, path, exc):  # read-only files inside .git on Windows
            os.chmod(path, 0o700)
            fn(path)
        shutil.rmtree(DEMO, onerror=force)
    (APP / "tests").mkdir(parents=True)
    (APP / "calc.py").write_text('"""Tiny calculator used to practise the factory."""\n\n\n'
                                 "def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return a - b\n",
                                 encoding="utf-8")
    (APP / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (APP / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (APP / "tests" / "test_calc.py").write_text(
        "import unittest\n\nfrom calc import add, subtract\n\n\nclass CalcTests(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
        "    def test_subtract(self):\n        self.assertEqual(subtract(5, 3), 2)\n\n\n"
        'if __name__ == "__main__":\n    unittest.main()\n', encoding="utf-8")
    (APP / "README.md").write_text("# app\n\nA tiny calculator. Run the tests with `python -m unittest discover -s tests`.\n\n"
                                   "- `add(a, b)`, `subtract(a, b)`\n", encoding="utf-8")
    git(APP, "init", "-b", "main")
    git(APP, "add", "-A")
    git(APP, "commit", "-m", "initial sample project")
    # an isolated copy of the factory's agent definitions, skills and config
    shutil.copytree(REPO / ".claude", ROOT / ".claude")
    (ROOT / "factory" / "config").mkdir(parents=True)
    for f in ("job-models.json", "factory.json"):
        shutil.copy(REPO / "factory" / "config" / f, ROOT / "factory" / "config" / f)
    REQ.write_text(REQUIREMENT, encoding="utf-8")
    base = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=APP, capture_output=True, text=True)
    print(f"sample project : {APP}\nrequirement    : {REQ}\nscratch factory: {ROOT}")
    print("baseline tests : " + ("pass" if base.returncode == 0 else "FAIL - " + base.stderr.strip()[-200:]))


def child_env(mock_url: str | None, claude: bool = False) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in FLOOR_VARS}  # Floor reporting is always off
    env["FACTORY_ROOT"] = str(ROOT)
    if claude:  # verification run with headless Claude Code (your own login); development mode, no keys involved
        env.update(FACTORY_ADAPTER="claude-code", FACTORY_RUNTIME_MODE="development")
        env["FACTORY_LLM_MODEL"] = os.environ.get("FACTORY_CLAUDE_MODEL") or "sonnet"
        return env
    if mock_url:
        env.update(FACTORY_LLM_BASE_URL=mock_url, FACTORY_LLM_MODEL="mock-open-model", FACTORY_LLM_API_KEY="local-demo")
        env.pop("FACTORY_LLM_API_KEY_FILE", None)
        return env
    env.setdefault("FACTORY_LLM_BASE_URL", DEFAULT_URL)
    env.setdefault("FACTORY_LLM_MODEL", DEFAULT_MODEL)
    if "groq" in env["FACTORY_LLM_BASE_URL"].lower():
        # fast provider: a call normally takes 1-25 s, so a hung connection should be cut off after 90 s and retried
        # (one stalled request once cost 14 minutes with the generous default). The slow hosted model keeps the long default.
        env.setdefault("FACTORY_LLM_TIMEOUT", "90")
    if not env.get("FACTORY_LLM_API_KEY") and not env.get("FACTORY_LLM_API_KEY_FILE") and DEFAULT_KEY_FILE.exists():
        env["FACTORY_LLM_API_KEY_FILE"] = str(DEFAULT_KEY_FILE)
    return env


def factoryd(args: list[str], env: dict, print_only: bool) -> int:
    cmd = [sys.executable, str(REPO / "factory" / "tools" / "factoryd.py"), *args]
    shown = {k: ("<set>" if ("KEY" in k or "TOKEN" in k) else env[k]) for k in env if k.startswith("FACTORY_")}
    print("environment:", json.dumps(shown))
    print("command    :", " ".join(f'"{c}"' if " " in c else c for c in cmd))
    if print_only:
        return 0
    return subprocess.run(cmd, env=env).returncode


def jobs() -> list[str]:
    d = ROOT / "factory" / "jobs"
    return sorted(p.name for p in d.glob("job-*")) if d.exists() else []


def status(job: str | None) -> None:
    job = job or (jobs() or [None])[-1]
    if not job:
        print("no job yet - run: python factory/tools/local_demo.py run")
        return
    sys.path.insert(0, str(REPO / "factory" / "tools"))
    os.environ["FACTORY_ROOT"] = str(ROOT)
    import jobctl
    st = jobctl.read_json(ROOT / "factory" / "jobs" / job / "state.json")
    print(f"{job}: {st['status']}   next: {jobctl.next_action(st)}")
    for k, v in st["stages"].items():
        print(f"  {k:15} {v['status']}")
    inv = st["invocations"]
    print(f"  agent runs: {len(inv)} ({sum(1 for i in inv if i['status'] == 'failed')} rejected/failed), "
          f"QA review rounds: {st['qa_review']['round']}, execution rounds: {len(st['execution_rounds'])}")
    usage = ROOT / "factory" / "jobs" / job / "logs" / "usage.jsonl"
    if usage.exists():
        rows = [json.loads(l) for l in usage.read_text().splitlines() if l.strip()]
        print(f"  model calls: {len(rows)}  input tokens: {sum(r['input_tokens'] or 0 for r in rows)}  "
              f"output tokens: {sum(r['output_tokens'] or 0 for r in rows)}  (as reported by the model server)")
    print(f"  files: {ROOT / 'factory' / 'jobs' / job}")
    if (ROOT / "factory" / "jobs" / job / "ship.md").exists():
        print("  shipped: ship.md lists the merge commits on the sample repo's main (no human step)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    for name in ("run", "resume"):
        x = sub.add_parser(name)
        x.add_argument("--job")
        x.add_argument("--mock", action="store_true", help="use the fake model server (no key, no real model)")
        x.add_argument("--print-only", action="store_true")
        x.add_argument("--claude", action="store_true",
                       help="verify the pipeline with headless Claude Code (your login, development mode only)")
        x.add_argument("--max-turns", type=int, default=40)
    s = sub.add_parser("status")
    s.add_argument("--job")
    a = ap.parse_args(argv)

    if a.cmd == "setup":
        setup()
        return 0
    if a.cmd == "status":
        status(a.job)
        return 0
    if not APP.exists() or not ROOT.exists():
        raise SystemExit("run setup first: python factory/tools/local_demo.py setup")
    server = None
    mock_url = None
    if a.mock:
        sys.path.insert(0, str(REPO / "factory" / "tools"))
        from mock_llm import MockLLM
        server = MockLLM(0)
        mock_url = server.url
    try:
        common = ["--repo", f"app={APP}", "--build-cmd", f"app={BUILD_CMD}", "--no-report", "--max-turns", str(a.max_turns)]
        if a.cmd == "run":
            args = ["run", "--requirement-file", str(REQ), *common]
        else:
            if not a.job:
                raise SystemExit("--job is required for resume")
            args = ["resume", "--job", a.job, *common]
        if a.claude:
            args += ["--adapter", "claude-code", "--mode", "development"]
        code = factoryd(args, child_env(mock_url, a.claude), a.print_only)
    finally:
        if server:
            server.close()
    meaning = {0: "COMPLETED", 4: "BLOCKED (needs a person)", 5: "configuration error"}
    if not a.print_only:
        print(f"\nfactoryd exit code {code}: {meaning.get(code, 'unexpected')}")
        status(a.job)
    return code


if __name__ == "__main__":
    sys.exit(main())
