# Ctrl+Alt+Build

An AI software factory. You give it a repository and a requirement; a fixed pipeline of specialised agents plans the work, designs
the tests, builds it in isolated git worktrees, verifies it with real test runs, and ships it to the repository - with no human
step in between. Every agent has its own skill file, and the code (not the agents) decides what may happen next.

```
requirement
   |
   v
PLANNER ------------> requirement.md, plan.md, tasks/*.md, decisions.md
   |
   v
QA ANALYSIS ---------> test scenarios, test cases, traceability   (QA Analyser)
   |                   independent review, rework loop            (QA Reviewer, numbered rounds)
   v  only after QA PASS
BUILDER -------------> assigns tasks; developer agents (frontend, backend, test automation,
   |                   documentation) each work in their OWN git worktree and branch;
   |                   integration into one branch; build + test gate
   v
VERIFICATION --------> QA Execution runs the approved test cases and records evidence;
   |                   Verification judges the results; defects go back to the Builder
   |                   for a fix round, then are retested
   v  only after PASS
SHIP ----------------> re-checks the gate in code, runs the build/test check again on the merged
                       branch, merges to the target branch, commits as the factory, pushes
```

After every run a **self-learning brain** mines the run (refused outputs, review findings, required fixes) and a brain agent proposes
more; the best lessons are added to the right agents' instructions on the next run. Lessons are validated in code and scored by how
the agents that received them fared; anything that tries to weaken a gate is rejected.

## What is in here

| Path | What |
|---|---|
| `.claude/skills/<agent>/SKILL.md` | One operating procedure per agent: inputs, allowed files, steps, output format, PASS / FAILED / BLOCKED rules |
| `.claude/agents/<agent>.md` | Thin agent definitions that only point at their skill |
| `factory/tools/jobctl.py` | The state engine: stage gates, review rounds, worktrees, integration, verification, ship. The single authority for job state |
| `factory/tools/factoryd.py` | The headless driver: runs a whole job (or a GitHub session of jobs) with any OpenAI-compatible model |
| `factory/tools/adapters.py` | Model adapters: an OpenAI-compatible tool-calling loop with automatic failover to a second provider |
| `factory/tools/guard.py` | Write-scope and safety rules enforced for every agent |
| `factory/tools/github.py` | Clone, read the problem statement, poll issues, authenticated push |
| `factory/tools/reporter.py` | Heartbeat and progress reporting to an event server |
| `factory/tools/brain.py` | The self-learning brain |
| `ui/` | A local dashboard (Overview, Workflow, Token Burn) |
| `factory/tests/` | The test suite |

## Quick start

See [INSTRUCTION.md](INSTRUCTION.md) for how to configure a model, start a job and follow each stage.

```sh
cd factory && python -m unittest discover -s tests          # the test suite
python factory/tools/factoryd.py check                      # test your model endpoint
python factory/tools/factoryd.py github --repo <url> --problem-file problem.txt
python ui/server.py                                         # dashboard on http://127.0.0.1:8766
```

Python 3.11 or newer and `git` are the only requirements for the factory itself (standard library only).

## Rules the factory enforces

- Stages never skip, and no agent can change workflow state or approve its own work.
- Builder cannot start before the QA Reviewer's PASS; Ship cannot run before Verification's PASS (re-checked in code).
- Review, execution and verification rounds are numbered and never overwritten.
- Developers write only inside their own worktree; nothing is developed on the main branch.
- A missing artifact, missing report or missing reviewer verdict is never treated as success.
- Test results need real evidence files; a PASS is checked against the recorded results in code.
- Before anything is pushed, the repository's build/test command runs once more on the merged branch; on failure the merge is undone.
- API keys never go into the repository: they come from environment variables or files outside it.

## Honest status

- The pipeline is covered by an automated test suite, including full runs against a scripted model server and real git repositories.
- It has been run end to end with a hosted model on small practice tasks and is being exercised on a larger full-stack task. Weaker
  models can drift on the strict report formats; the engine refuses malformed output and retries with the reason.
- The refusal reasons the engine gives are part of how the agents recover, so they are written to be actionable.
- `factory/*.md` and `factory/dashboard/` describe and serve the retired first workflow (v3) and are kept for archived runs only.

## Licence

MIT - see [LICENSE](LICENSE).
