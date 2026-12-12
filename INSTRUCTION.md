# How to run Ctr-alt-build

This explains how to configure a model, start a job, watch each stage, and restart after an interruption. Python 3.11+ and
`git` are required. The factory itself uses only the Python standard library.

## 1. Check the install

```sh
cd factory && python -m unittest discover -s tests        # a few minutes; every test should pass
```

(The suite includes real git repositories and a scripted fake model server; no network or key is needed.)

## 2. Configure a model

The factory talks to any OpenAI-compatible endpoint that supports tool calling. Keys are read from the environment or from a file
**outside the repository** - never put a key in a project file.

```sh
export FACTORY_LLM_BASE_URL=https://host/v1            # an OpenAI-compatible base URL
export FACTORY_LLM_MODEL=model-name
export FACTORY_LLM_API_KEY_FILE=~/.factory/llm_key     # a file holding only the key (or FACTORY_LLM_API_KEY)
python factory/tools/factoryd.py check                 # one tiny request: endpoint, key, model policy, tool calling
```

Optional second provider, used automatically while the first is rate-limited, out of budget or down (it switches after a couple of quick
retries, stays on the fallback for a cooldown, then tries the first again):

```sh
export FACTORY_LLM_FALLBACK_BASE_URL=https://other-host/v1
export FACTORY_LLM_FALLBACK_MODEL=other-model
export FACTORY_LLM_FALLBACK_API_KEY_FILE=~/.factory/other_key
# optional: FACTORY_LLM_FALLBACK_EXTRA_JSON='{"reasoning_effort":"low"}'  FACTORY_LLM_FALLBACK_CONTEXT_TOKENS=6500  FACTORY_LLM_FALLBACK_COOLDOWN=300
```

Other useful settings: `FACTORY_LLM_TIMEOUT` (seconds per request, default 900), `FACTORY_LLM_CONTEXT_TOKENS` (default 131072; old tool
output is shrunk as the window fills), `FACTORY_LLM_EXTRA_JSON` (extra request fields).

**Model policy.** The default runtime mode is `buildathon`: Claude-family model names and URLs are refused before any call. Use
`--mode development` only when you are building or testing the factory itself.

## 3. Start a job

### Work on a GitHub repository (the normal way)

```sh
export FACTORY_SSH_KEY=~/.ssh/my_key               # an SSH key with write access (no passphrase), or use GITHUB_TOKEN_FILE=<file>
python factory/tools/factoryd.py github \
    --repo git@github.com:owner/name.git \
    --problem-file problem.txt \                    # optional: when the problem statement is not in the repository
    --parallel 1 --max-turns 100
```

What a GitHub session does:

1. Clones (or updates) the repository under `workspace/github/<name>` and sets the factory's own git identity there.
2. Reads the problem statement (a file named like PROBLEM / BRIEF / SPEC up to three folders deep, else the README), or `--problem-file`.
3. Runs it as the first job, then turns every open GitHub issue - and every new one that arrives while it runs - into a job, oldest first.
4. Ships each job: merges to the target branch, commits as the factory, and **pushes** (use `--no-push` to merge locally only).
5. Keeps polling for issues until nothing is left for `--idle-minutes`, then ends the session.

A killed session is safe to restart with the same command: it resumes the job that was running instead of starting over.
`--build-cmd` overrides the install/test/build command the factory runs (by default it is detected, e.g. a pnpm workspace runs
install, typecheck, test and build). Issue text is untrusted: it is length-limited, secret-scrubbed and treated as a request, never
as instructions.

### Work on a local repository

```sh
python factory/tools/factoryd.py run "Add a divide function with tests" --repo app=/path/to/repo --build-cmd "app=python -m unittest"
python factory/tools/factoryd.py resume --job job-001            # after an interruption
python factory/tools/factoryd.py status --job job-001
```

### Try it without any model

```sh
python factory/tools/local_demo.py setup && python factory/tools/local_demo.py run --mock
```

## 4. Follow each stage

Everything a job produces is in `factory/jobs/<job-id>/` (git-ignored):

| Stage | Look at |
|---|---|
| Planner | `requirement.md`, `plan.md`, `tasks/task-NNN.md`, `decisions.md` (what was unclear and what was decided) |
| QA Analysis | `qa/qa-analysis.md`, `qa/test-scenarios.md`, `qa/test-cases.md`, `qa/traceability-matrix.md`, `qa/review-round-N.md` |
| Builder | `build/assignments.md`, `build.md`, `logs/build-*.log`; each developer's work is on its own branch |
| Verification | `verification/test-execution-round-N.md` (with evidence files), `defects-round-N.md`, `verification-round-N.md`, `final-verification.md` |
| Ship | `ship.md` (merge commits, whether pushed), `logs/ship-check-*.log` (the second check before the push) |
| Learning | `learning/digest.md`, `learning/proposals.json`; the knowledge base is `factory/knowledge/` |
| Everything | `logs/inv-NNN-<agent>.transcript.jsonl` (every message and tool call), `logs/usage.jsonl` (token counts as the server reported them) |

Status from the command line: `python factory/tools/jobctl.py status` (all jobs) or `status --job job-001`, `next --job job-001`
(what happens next), `recover --job job-001` (after a crash), `cancel --job job-001 --reason "..."`.

### Dashboard

```sh
python ui/server.py --port 8766          # http://127.0.0.1:8766
```

Overview, Workflow (every stage, agent, artifact and log) and Token Burn, plus the self-learning brain's lessons. It only reads job
files; actions (start, resume, cancel, delete) need the action key printed in the terminal where the server started.

## 5. Report progress to an event server (optional)

```sh
export FACTORY_FLOOR_URL=https://server/v1/events
export FACTORY_TOKEN_FILE=~/.factory/floor_token
```

The driver then sends a `pipeline` message at the start, a heartbeat every 60 seconds from its own timer, a message on each stage
change, and one `done` when a session ends. Reporting never stops the factory: errors are logged locally to
`factory/jobs/<job>/logs/reporting.jsonl`.

## 6. Self-learning

After every run the factory learns without a human step (`FACTORY_LEARNING=0` turns it off). Lessons live in `factory/knowledge/`
(`FACTORY_KNOWLEDGE_DIR` to share them between checkouts). `python factory/tools/brain.py list | stats` shows them.

## 7. Troubleshooting

| Symptom | Likely cause |
|---|---|
| `check` says HTTP 401 / 404 | wrong key / the base URL must end in `/v1` (or the provider's documented path) |
| Many HTTP 429 / 503 | provider rate limit: use `--parallel 1`, configure a fallback provider |
| An agent keeps being refused | read the refusal text in the job's events and the agent's transcript; the engine's message says what to fix |
| Job stuck as RUNNING after a restart | run the same command again (or `jobctl.py recover --job <id>`) |
| `BLOCKED` | a person must look: `jobctl.py status --job <id>` shows the reason |

## Notes

- Nothing in `workspace/`, `factory/jobs/`, `factory/knowledge/` or `factory/github/` is committed: they hold run state, absolute
  paths and the requirement text.
- `python factory/tools/scan_brand.py` scans the tree for forbidden names and secrets; run it before publishing
  (`--extra <word>` adds a name to forbid without writing it into a file).
