# AGENTS.md

Notes for agents and humans changing this repository.

## What this is

The launch-control plane for an agent fleet. Cron runs it every two minutes; it is the
only path by which an agent session starts. Assume any change here can stop the entire
fleet from launching, and that the failure will be two minutes old before anyone sees it.

## Layout

```
src/task_dispatcher/__init__.py   # version + console entry point (--version lives here)
src/task_dispatcher/run_wrap.py   # the run wrapper every session is launched under
src/task_dispatcher/round_gate.py # a security return's verdict: audit_outcome + round-continuation.py
src/task_dispatcher/cli.py        # everything else
tests/                            # standalone scripts, not pytest
tests/fixtures/agent-launch.yml   # FIXTURE COPY — not the live roster
```

## Two files this package depends on but does not ship

Both live in the operator's `~/scripts` and are versioned in a different repository. They
are runtime dependencies that no packaging metadata expresses, so they are recorded here.

| Path | Relationship |
|---|---|
| `~/scripts/agent-launch.yml` | The live agent roster. Read at import. Also read by the CloudCLI task-queue plugin, which hardcodes this path. |
| `~/scripts/temporal-workflow-start.sh` | Invoked by path, not imported. Survives independently of this package. |
| `/usr/local/sbin/forge/run-steward.sh` | The run-as launcher, named by the roster. Deployed from `host-forge/scripts` by a root script, so it can lag this package. `launcher_accepts()` probes the deployed file for `--run-id` rather than assuming the two are in step. |

**Do not vendor the roster into this repository as the live file.** It has two consumers,
and giving each its own copy is a bug this project has already shipped once: the plugin's
copy drifted, lost its entry for the run-as agent, and its launch button stopped working
for that agent entirely. One file, two readers, one path.

`tests/fixtures/agent-launch.yml` is a copy for tests only. It can drift from the live
roster, and that is a known limit: these tests prove the loader and validator are correct,
not that the live roster is well-formed. Validating the live file belongs to whichever
repository holds it.

## Invariants — do not "simplify" these

**The roster default must stay `$HOME`-relative.** Not `Path(__file__).parent`. This
package installs to a venv; a `__file__`-relative default resolves next to the installed
module, finds nothing, and hard-fails every tick — while the plugin carries on reading the
real roster. `tests/test_agent_launch_policy.py` fails if this regresses.

**A missing or malformed roster raises.** It must never return `{}`. An empty roster drops
`run_as_user` for every agent, so an agent meant to run under its own identity runs as the
caller instead — correct-looking in every log, holding none of the right credentials.

**An agent with `run_as_user` set is launched only through its `launcher`.**
`load_agent_env()` must never be called for such an agent: the launcher runs as that user
and is the only thing that can read its environment file.

**A run never gets an invented exit code.** Every session runs under
`task_dispatcher.run_wrap` (1.8.0), which writes the code it observed, or `signal:<NAME>`
with a null code. The reaper's `_close_record()` leaves `exit_code` null: by the time it
closes a record `pid-gone`, the wrapper is dead and nothing observed the outcome.
Defaulting it to zero would make every crashed session read as a clean one, which is the
failure this run record was added to expose.

**A run is live while its wrapper OR its session is alive** (`run_alive()`). The record's
`pid` is the wrapper's. If only the wrapper is killed, `child_pid` is what keeps the reaper
from closing the record and the sweep from failing a task whose agent is still working.
Don't reduce `run_alive()` to `pid` alone. `tests/test_run_wrap.py` kills a real wrapper to
prove it.

**`run_wrap` must not import `task_dispatcher.cli`.** cli loads the roster at import and
raises without one, and the wrapper has to finish its write after a six-hour session during
which the roster or the venv may have changed. It is run with `-I`, so nothing in the
session's cwd is importable.

**A task denied a launch slot stays `submitted`.** No new status. The gate therefore has
to run *before* the approval is written, which is why `launch_kind()` exists and is called
from both the gate and the dispatch branch — two copies of "will this launch?" drifting
apart is the same class of bug as the vocabulary drift the tests here already guard.

**A security return launches only from a parsed `audit_outcome`.** `return_verdict()`
(`round_gate.py`) is the one reader; anything it can't parse is `return-hold`, never `return`, and a return without
the field falls through to the mode test unchanged. security's `operator_hold` text goes, cut,
filtered and inline-code quoted, into the hold notice, the task's history note and the
dispatcher log (the task file already holds it verbatim); never the bus or a prompt. A hold
is also written to the task as `return_hold: {rule, notified, attempts?, escalated?}`, fixed
vocabulary only; every write after the approval is under task-queue-mcp's per-task lock
(`_queue_task_lock`).

**`round_gate.py` is on the boundary tier** of host-forge/scripts
`config/security-recheck-always.yml` (Ted, 2026-12-18, vikunja#1743): a change to it gets a
security re-check before it merges, after any audit round. It decides a return's verdict
(launch, hold, or no round) from the parent audit task it is handed and the round script's
answer. Two things stay in `cli.py`, which is on no tier (Ted's choice, 2026-12-18): the queue
lookup that hands it the parent task (`_find_task_fast`, `TASK_QUEUE_DIR`), and the launch/hold
branches that act on the verdict. A `cli.py` change to either can change which returns start
without Ted, and after a Low round it merges without a security re-check, so review those
branches as if they were on the list (security audit F-03, build-loop-autostart-followups-2026-12).
`round_gate.py` imports only the standard library, and nothing from `cli.py`:
`tests/test_round_gate_boundary.py` enforces that, and that the file is still at the path the
list names.

**The sweep goes through the control API, never through `atomic_write()`.** See the third
invariant in README.md. `control_api_update()` returning False must leave the task
untouched; there is no fallback and adding one would undo the point.

**A fixer is checked before it is approved, and its handoff path is built, never read.**
`launch_fixer()` writes `approved` only after every check passes, so a refused fixer goes
straight to `routing-failed` and never sits approved in its agent's work list. Both call
paths, the submitted tick and the routing-failed retry, go through that one function; the
retry path must never fall through to operator pickup for a `pre_audit` task, and the submitted tick never sends one to the operator-approval branch either (an approval there would leave it `approved` unchecked). Its prompt
carries validated values only. `FIXER_AGENTS` is a second copy of task-queue-mcp's, and
`tests/test_task_queue_vocabulary.py` asserts they are equal.

**`--version` is answered in `_console()`, before `cli` is imported.** Because importing
`cli` loads the roster and raises when it cannot, and `--version` is the deploy
drift-check — it has to answer on exactly the misconfigured hosts where importing would
fail. `tests/test_version_no_roster.py` pins both halves.

## Tests

Two harnesses. Most tests are pytest (`pytest`); seven are standalone scripts with a
`check()` harness, run directly and exiting non-zero on failure. CI gives each script
**its own step** so an early failure cannot mask a later one, and
`tests/test_ci_wiring.py` asserts every `tests/test_*.py` is either collected by pytest
or named in `conftest.collect_ignore` **and** run by its own named CI job — so a new file
cannot end up in neither.

**Two parity checks run as separate CI jobs**, one per upstream:

- `test_task_queue_vocabulary.py` — this package's queue vocabulary, and the
  `dead-letters`/`archive` directory names, against `task-queue-mcp`'s `main`.
- `test_bus_vocabulary.py` — the event types this dispatcher emits, against `agent-bus`'s
  `main`.

Both read over HTTPS, so either goes red when its upstream changes — an alarm about the
world, not about your commit. They are separate jobs, not one, because sharing a job
would make the two upstreams produce the same red and let the first failure stop the
second from running.

Neither has a skip path: a check that passes when it could not reach the upstream reports
the same thing whether or not the two sides agree.

`tests/fixtures/launch-policy-corpus.json` is the third of these, inverted — this repo
OWNS it and the CloudCLI plugin fetches it from `main`. Adding a case pins a behaviour in
both languages at once. Do not delete a case to make a side pass; make the sides agree.

## Releasing

1. Bump `__version__` in `src/task_dispatcher/__init__.py` and update `CHANGELOG.md`.
2. Merge to `main` with CI green.
3. Tag `vX.Y.Z` and push the tag — `release.yml` cuts the GitHub Release.
4. Deploy is a separate, operator-side step: install the tag into the venv and confirm
   `task-dispatcher --version` matches before trusting anything else.

Do not treat a green test run as evidence of a deploy. Check the deploy timestamp against
the test timestamp; confusing the two has produced a false pass here before.
