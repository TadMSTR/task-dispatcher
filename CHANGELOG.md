# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- **Secret scanning moves to `.github/workflows/secret-scan.yml`** (repo standard B14,
  gh-repo-security-baseline-2026-12 part 5). It pins gitleaks 8.30.1 by version and
  SHA-256, scans every branch, tag and `refs/pull/*/head` with `--log-opts="--all
  --full-history -m --text"` on push to `main`, on PRs and weekly, and runs
  `tests/check_gitleaks_gate.py` first. The probe checks the scan step and `.gitleaks.toml`,
  then requires the scan to go red on planted values: a credential in history only, in a
  merge resolution, under a `-diff`/`binary` attribute, in a NUL-byte file, on a line with
  each credential name this codebase mentions, and on each of the two topology rules. It
  replaces `ci.yml`'s `secret-scan` job (gitleaks 8.28.0 downloaded with no checksum, the
  legacy `detect` walk with no `-m` or `--text`, no PR heads, no schedule) and
  `tests/test_gitleaks_gate.py`. `.gitignore` excepts the workflow from its `*secret*`
  pattern, which would otherwise keep it out of git.
- The gate probe's self-test runs its bad-config rows with no listed fixture, so each row is
  refused by the check it names, and gains bad-workflow rows outside the scan step (`if:`,
  `continue-on-error:`, job-level `env:` and `defaults:`) and one that fetches PR heads
  after the scan, so each workflow-wide check has a row that only it refuses (audit F-02, F-03).
- **CodeQL** (`codeql.yml`, `python` and `actions`, `security-and-quality`) and **OSSF
  Scorecard** (`scorecard.yml`, results published) (F3, F4), and `.github/CODEOWNERS` (F2).
- Dependabot's github-actions entry groups `codeql-action` for version and security updates,
  and its limit is re-counted to 6 (F10).

### Changed
- The coverage floor moved from `ci.yml`'s `coverage report --fail-under=96` to
  `fail_under = 96` in `[tool.coverage.report]`, with the measured total (96.16%,
  2026-12-31) above it (B9, F8). `tests/test_ci_wiring.py` asserts the config holds the
  floor, the coverage job runs `coverage report` without overriding it, and
  `secret-scan.yml` runs the probe.

## [1.15.0] — 2026-12-27

### Added
- **Interactive sessions hold a launch slot.** A managed Claude Code hook (host-forge/scripts `session-run-record-hook.py`) writes a record
  per session nobody launched to `task-launches/interactive/<agent>-<session_id>.json`, and
  `live_runs()` / `slot_denial()` count them toward `DISPATCHER_MAX_RUNS_PER_AGENT` and
  `DISPATCHER_MAX_CONCURRENT_RUNS`. A session Ted opened in CloudCLI used to be invisible, so a
  fixer or return for that agent launched beside it (10 of 132 developer launches since
  2026-11-02). `busy` counts while its pid lives. `idle` counts for the new
  `DISPATCHER_INTERACTIVE_IDLE_GRACE_SECONDS` (600) after the turn, whether or not the pid lives,
  because CloudCLI runs one `claude` process per turn, and for as long as a CloudCLI process is
  held for background work. The denial names the session. These records are never swept, never
  emit `run.ended` and touch no task. The read is bounded (`O_NOFOLLOW`, regular files of at most
  4 KiB, at most 256 files, over which every launch holds). A directory that exists but can't
  be opened or listed holds every launch too, with the reason in the denial: only a missing
  directory reads as no sessions. A `*.json` entry that isn't a valid record (unparseable, a
  schema this reader doesn't know, a `state` that isn't a string, not a regular file) is counted, logged at warning each
  tick and shown by `--slots`, since it holds no slot. The tick prunes up to 32 a tick, each
  renamed aside (to a `.aside` name no reader lists) and checked by inode before the unlink, so a record the hook rewrites
  meanwhile survives. Schema in the README, pinned by `tests/fixtures/interactive-record.json`. NOT A
  BOUNDARY: a planted record can hold launches, never cause one.
- **`task-dispatcher --slots`**: every live run, dispatcher and interactive, and each roster
  agent's `slot_denial()`. Read-only: no write, no launch, no API or Matrix call. Printable ASCII
  only.

### Changed
- **A run past `DISPATCHER_MAX_RUN_SECONDS` keeps its slot.** `reap_runs()` no longer closes it
  `max-runtime`, which freed the slot while the session kept working. It posts once to #alerts
  (agent, task, pid, age). An `overrun_alert_pending` marker goes on under the record lock
  before the send, and `overrun_alerted` only after Matrix confirms it. An unconfirmed send
  takes the pending mark off, so the next tick retries; a pending mark older than 10 minutes (a
  tick that died mid-send) is retried too. Only checked fields reach the message. The
  variable is now an alert threshold. Records already closed `max-runtime` stay readable, and
  run_wrap still adds the session's real exit to them.

## [1.14.0] — 2026-12-24

### Fixed
- **The routing-failed retry runs the approval decision** (code-review `2967eff5d7e04299`). A
  `target_agent: auto` task that `find_agent()` couldn't route at submit was parked before its
  approval decision ran. When the retry routed it, it launched (`auto`) or approved it without
  that decision, so `requires_approval: true` never reached the operator, nor, for a task file
  that leaves `requires_approval` out, a source on the target's `needs_approval` list or a risk
  above the target's `max_auto_risk`. An explicit `requires_approval` decides before the lists
  and the ceiling, and the queue's submit tool always writes it, so those two apply only to
  task files without the field; the precedence is unchanged. The decision is now
  one function, `approval_decision()`, called by `process_submitted` unchanged and by the retry
  right after it resolves the target, ahead of every branch (generic, audit, return,
  crossagent; `pre_audit` and `fixcheck` stay exempt inside it). A task that needs approval goes
  to `pending-approval` and the operator is asked. A task that already passed the decision
  gets the same answer again.
- **The generic headless retry holds for an auth outage or a full slot** (code-review
  `05c5794f5143fc3f`), as `process_submitted` and the return, crossagent and fixcheck retries
  already did. Without it an outage spent one retry per tick until the task dead-lettered, and a
  full global or per-agent cap was ignored. A held task spends no retry and stays
  `routing-failed`; its past `next_retry_at` keeps it eligible, so the next tick tries again.
  Operator pickup launches nothing and is not gated.
- **`_queue_task_lock` has a deadline** (code-review `6d9d1a3acba0026b`). It took a blocking
  `flock` on `<queue>/.locks/<id>.lock`, which the task-queue container and every same-uid
  process can open, so one held lock hung every tick. It now polls with `LOCK_NB` against
  `run_wrap.LOCK_TIMEOUT_SECONDS` (5 s, the launch-dir lock's value, read from there) and
  raises `TimeoutError`, which every caller already treats as a failed write for that task:
  the hold is left for the next tick and the rest of the tick runs.
- **The audit retry holds for an auth outage or a full slot** too, the last launching retry
  branch without the gate. A held audit spends no retry and is tried again next tick.
- **An unrecognised `risk_level` or `max_auto_risk` asks the operator.** The risk fallback
  ranked any level outside `low`/`medium`/`high` as `low`, so a `critical` task auto-approved
  under a `low` ceiling. Recognised levels decide as before.

### Security
- The `bus` extra's URL ends in the wheel's `#sha256=`, so a pip install of `.[bus]` (CI's
  bus-emitter job, a dev install) refuses any other bytes. `uv.lock` already recorded the hash;
  `tests/test_ci_wiring.py` checks the two agree.
- The CI `locked` job builds the project's wheel with `uv build --build-constraints
  build-constraints.txt --require-hashes`, as the deploy does, instead of installing `.` with
  whatever setuptools the index served. `build-constraints.txt` pins setuptools 84.2.1 by hash.

### Changed
- Dependabot no longer updates Python dependencies. Its `uv` updater can't fetch the `bus` extra's
  release-wheel URL, so every Python update failed and turned `main` red. Bump them by hand:
  edit `pyproject.toml`, `uv lock`, commit both. github-actions updates are unchanged.

## [1.13.0] — 2026-12-22

### Changed
- **The `bus` extra is agent-bus's v0.9.1 release wheel, locked in a committed `uv.lock`**
  (task-dispatcher-venv-uv-2026-12 p2, vikunja#1786 (id 1869)). It was a git ref to agent-bus
  `41c1ade` (v0.5.0). forge-deploy's venv-uv adapter runs `uv sync --frozen --no-build`, and uv
  refuses a git source under `--no-build`. The URL names the exact asset
  (`agent_bus-0.9.1-py3-none-any.whl`), and `uv.lock` records its sha256 (`00aa4dba…35b1`).
  The client moves from 0.5.0 to 0.9.1, which declares `task.held` (emitted since 1.10.0).
- **forge deploys this repo with forge-deploy's `venv-uv` adapter**, into
  `/opt/venvs/task-dispatcher/releases/<sha>` behind a `current` symlink. Cron runs
  `current/bin/task-dispatcher`. The flat pip venv from before this release stays as the
  rollback path. README "Deploy on forge" describes the layout.
- The `pyproject.toml` comment above `bus` no longer says the venv is root-owned (it is
  `ted:ted`), and says how to bump the wheel.

### Added
- CI `locked` job: `uv lock --check`, then installs from the lock with forge-deploy's argv
  (`--frozen --no-build --extra bus`, then the project with `--no-deps`) and runs
  `tests/test_bus_emitter_live.py` against that install under `AGENT_BUS_STRICT_VOCAB=enforce`.
  `tests/test_ci_wiring.py` pins the job's commands.
- Dependabot's Python ecosystem is `uv`, so its updates refresh `uv.lock` (repo standard F11).
  The `pip` ecosystem edited only `pyproject.toml`, and its PRs would fail `uv lock --check`.

### Security
- `ci.yml` runs every job with a read-only `GITHUB_TOKEN` (top-level `permissions: contents:
  read`), and every checkout sets `persist-credentials: false`. zizmor flagged both
  (`excessive-permissions`, `artipacked`) on each job; the new `locked` job would have added one
  more of each. `release.yml`'s checkout, under its `contents: write` token, sets
  `persist-credentials: false` too: `gh` authenticates with `GH_TOKEN`.

## [1.12.1] — 2026-12-18

### Changed
- **The round gate is its own module** (build-loop-autostart-followups-2026-12, vikunja#1743;
  Ted, 2026-12-18). `return_verdict()`, `round_decision()`, `_run_round_script()`,
  `_round_stderr()`, `_shown()`, the round-continuation constants and the `audit_outcome`
  vocabulary and bounds (`AUDIT_OUTCOME_*`, `OPERATOR_HOLD_MAX`, `FINDING_COUNT_MAX`,
  `FIXER_AUDIT_ROUND_MAX`, `TASK_ID_RE`) moved from `cli.py` to
  `src/task_dispatcher/round_gate.py`, which imports nothing from `cli.py`. host-forge/scripts
  lists that file on the boundary tier of `security-recheck-always.yml`, so a change to the
  round decision gets a security re-check before it merges, while the rest of `cli.py` stays
  untiered. `cli.return_verdict(task)` keeps its signature and passes the queue in.
  Behaviour is unchanged. `tests/test_task_queue_vocabulary.py` reads its literals from both
  files, and fails when a name is defined in both, instead of letting one copy win.
- `AGENTS.md` says what `round_gate.py` decides, and what stays in `cli.py`: the queue lookup
  that hands it the parent task, and the launch/hold branches that act on its verdict.

### Added
- `tests/test_round_gate_boundary.py`: `round_gate.py` is at the path the boundary list names,
  and imports only the standard library.

## [1.12.0] — 2026-12-18

### Changed
- **The round rule for security returns is host-forge/scripts', not a constant here**
  (build-loop-autostart-2026-12 p3, vikunja#1736; Ted, 2026-12-18). A return with an
  `audit_round` is decided by `round-continuation.py --return` (`/usr/bin/python3 -I`, an
  argument list, a 15 s timeout): exit 0 or 10 starts the build agent, exit 20 holds it with
  the script's reason (filtered like `operator_hold` text). Any other exit, a timeout, a missing
  script or output that isn't its JSON holds with `round decision unavailable`, recorded as
  `hold_rule: round_unavailable` (not `round_ceiling`, so an outage reads apart from the rule)
  and logged with the first line of the script's stderr. That hold is final: the script is not
  asked again, and Ted starts the return. A re-posted hold notice names the rule the hold
  recorded, never a fresh answer (audit R2-02), and the notice labels the round `audit_round`
  beside the script's security-round counts (audit R2-01). The script's halt reason goes out as inline code, as
  `operator_hold` text does. The script is
  the same decision `shared-build-finalize` *Loop limits* reads (soft ceiling 3, hard ceiling
  5): a round that found more than the round before it now holds at any round, and a Medium+
  past round 3 still holds. The no-round, `operator_hold` and malformed-record checks are
  unchanged and run first. One answer per return per tick: the backpressure gate, the
  dispatch branch and the notice read a memo `main()` clears.
- **A fixer that halted for Ted keeps its task** (vikunja#1748). The dead-run sweep now reads a
  `dispatcher-fixer` run's log at `~/.pm2/logs/fixer-<agent>-<build>-r<N>-h<k>.log`, rebuilt
  from its `pre_audit` task's checked fields (`fixer_log_path()`, shared with the launcher),
  and only when the run record names that same file. A run of any other kind is still read
  only from the launch directory.

### Removed
- `DISPATCHER_RETURN_ROUND_CEILING` and `RETURN_ROUND_CEILING`. A leftover setting is logged
  once at import as ignored, naming where the rule lives now.

## [1.11.0] — 2026-12-17

### Added
- **Crossagent tasks start the target agent** (build-loop-autostart-2026-12 p4, vikunja#1736).
  A `deploy` or `fix` task that developer or sysadmin queues for the other, with a
  `build_name`, in `semi-auto` or `auto`, now launches the target agent (launch kind
  `crossagent`, `launched_by: dispatcher-crossagent`, `FORGE_LAUNCH_KIND=crossagent`) ahead of
  the `workflow_mode` test. `review` is decided as before: operator pickup in `semi-auto`,
  but `headless` in `auto` (so an observe-later `review` is submitted as `semi-auto`
  explicitly). `manual-then-auto` stays at pickup.
- **A per-build launch cap.** At most `DISPATCHER_CROSSAGENT_BUILD_CAP` (4) crossagent launches
  per `build_name` in `DISPATCHER_CROSSAGENT_WINDOW_HOURS` (24); the next is held
  (`crossagent-hold`): approved, not started, `[INPUT NEEDED]` to the hold room,
  `crossagent_hold: {rule: launch_cap, notified}` on the task and `task.held` on the bus. Only
  `dispatcher-crossagent` launch records count. It is a loop guard, not a security boundary.
  When the count can't be known (the launch directory can't be listed, or a record modified in
  the window can't be parsed), the task is held: `launch cap: the launch records can't be read`.
- **A session that halts for Ted keeps its task.** The dead-run sweep no longer moves a task to
  `failed` when its run's log ends on a decision-matrix §3 halt section
  (`## Halted for Ted — <YYYY-MM-DDTHH:MM:SSZ>` at the start of a line, in the last 64 KB). The
  task stays `in-progress` for Ted's answer. Covers runs whose log is in the launch directory
  (crossagent, return and headless launches). Fixer and audit runs log to `~/.pm2/logs`, so a
  stopped fixer is still swept to `failed`, as before this release.
- **Run records carry `build_name`** (validated, else null).
- **An uncounted hold-notice failure reaches #alerts** (vikunja#1738 R3-02(a)). When the queue
  can't be written, the hold's age from the task history decides: past 10 minutes #alerts is
  told, about once an hour while it lasts. Applies to both hold kinds.

### Changed
- **Every approval note names the launch:** `Auto-approved: <reason>; launch: <kind>`, and
  `Routing retry succeeded; launch: <kind>` on a retry. A hold keeps
  `; held for Ted, not started: <reason>` after it. Before, a launched task and one waiting
  for pickup read the same.
- **One hold path for both hold kinds.** `post_return_hold()`'s body is now `post_hold()` with a
  `HoldKind` (record field, notice, which tasks re-notify reads), and
  `renotify_held_returns()` is renamed `renotify_holds()`. Behaviour for security returns is
  unchanged.

## [1.10.0] — 2026-12-17

### Added
- **`task.held`** (agent-bus-vocab-additive-2026-12, vikunja#1740). A security return
  held for Ted now emits `task.held` right after its `task.approved`, on the first pass and
  on the routing-failed retry. It carries the same return fields (`launch: return-hold`,
  `hold_rule`, `severity_max`, `finding_count`) and the correlation ids, but no
  `from_status`/`to_status`: `task.approved` still records the status change, and the
  coverage check matches one queue write to one event. The hold reason's text is never
  carried. `task.approved` with `launch: return-hold` is unchanged, so its consumers keep
  working. Needs agent-bus 0.8.0, which declares the type; the vocabulary parity test
  tracks agent-bus main.

## [1.9.1] — 2026-12-17

### Changed
- **A held return is marked on the task, and its notice is retried until it goes out.**
  The hold writes `return_hold: {rule, notified}` with the approval (later writes add
  `attempts` and `escalated`) (`rule` is the bus
  `hold_rule`). A notice that fails to post leaves `notified: false`, and each tick's new
  `renotify_held_returns()` posts it again while the task is still `approved`. The marker is
  what lets a later session tell a held return from one it may work.
- **A hold notice that keeps failing is escalated, and a delivered one is never reported as
  failed.** Failed posts since the last delivered one are counted in `return_hold.attempts`
  (a delivered post resets it); after
  `HOLD_NOTIFY_ESCALATE_AFTER` (5) #alerts is told once (`escalated: true` once it is
  delivered). A post that went out but whose flag could not be written logs "delivered; flag
  not recorded" instead of a retry failure.
- **A security return's session gets `FORGE_LAUNCH_KIND=return`.** Only the return launch
  sets `return`: the fixer launch sets `fixer`, and the other `launch_agent_headless` launches
  drop an inherited value. `FORGE_TASK_ID` is also set by
  the CloudCLI plugin's Start, so it alone can't tell shared-build-review Step 0 that the
  dispatcher started the session unattended.
- **Every `return_hold` write after the approval takes task-queue-mcp's per-task lock** (`.locks/<id>.lock`, the
  file `update_task` holds), so a claim can't land between the re-read and the write and be
  put back to `approved`. A task whose id doesn't match `TASK_ID_RE` is posted once and never
  retried, since no lock path can be built from it.
- **A return with no `audit_round` launches only when its audit came from a scheduled scan**
  (`ONE_SHOT_AUDIT_SOURCES`: obs-secret-scan, posture-snapshot), whose `source_agent` is bound
  to its token. The build agent writes its own audit request's round, so "the audit has no
  round" alone could let a re-check skip the ceiling. Any other no-round return holds as
  malformed.
- `DISPATCHER_HOLD_NOTIFY_ROOM` is validated by `_hold_notify_room()`, now tested. The
  vocabulary parity test also compares the `audit_outcome` key set.

## [1.9.0] — 2026-12-17

### Added
- **Security returns start the build agent** (build-loop-autostart-2026-12 p1,
  vikunja#1736). A return carrying task-queue-mcp 0.19.0's `audit_outcome` gets one of two new
  launch kinds from `launch_kind()`, ahead of the `workflow_mode` test: `return` (in
  `LAUNCHING_KINDS`; slot gate, auth-outage hold, fixed prompt, run record with
  `launched_by: dispatcher-return`) or `return-hold` (approved, not started, `[INPUT NEEDED]`
  posted to `DISPATCHER_HOLD_NOTIFY_ROOM`, default `approvals`). It holds when security set
  `operator_hold`, when `audit_round` ≥ `DISPATCHER_RETURN_ROUND_CEILING` (default 3) with a
  medium, high or critical `severity_max`, and on anything malformed. A return with no round
  launches only when the audit it answers has none either (a one-shot audit such as
  obs-secret-scan; Ted, 2026-12-17). A return without the field is decided exactly as before,
  so nothing changes until security sends it. The routing-failed retry takes the same
  decision.
- `task.approved` for a return carries `launch`, `severity_max`, `finding_count` and, for a
  hold, `hold_rule`. A hold is not an event type of its own: agent-bus doesn't declare one,
  and strict vocabulary would reject it (Ted, 2026-12-17). `bus_metadata()` takes `extra`
  fields, which never replace a correlation field.
- The vocabulary parity test compares `AUDIT_OUTCOME_SOURCE`, `AUDIT_OUTCOME_SEVERITIES`,
  `OPERATOR_HOLD_MAX` and `FINDING_COUNT_MAX` with task-queue-mcp's main.

## [1.8.0] — 2026-12-16

### Changed
- **Every dispatcher-launched run records a real outcome** (fixcheck-lane-2026-12 p3,
  vikunja#559, vikunja#1716). Until now a tick Popened the session and exited, so every
  run record ended `exit_code: null`, `reaped: pid-gone` (634 of 639 on forge, 2026-12-16).
  All three Popen sites, which cover the four launchers (headless, fixcheck, audit, fixer),
  now start the session under the new `task_dispatcher.run_wrap`, built by one
  `wrap_argv()`. The wrapper is the record's `pid`; it adds `child_pid` and
  `child_pid_start_ticks`, waits, and writes `exit_code` and `reaped` (`exited` or
  `signal:<NAME>`). It passes the session argv through unchanged, forwards SIGTERM, SIGINT
  and SIGHUP, exits with the session's code (128+N for a signal), and never creates a
  record. The "exit code unknown is the design" stance is gone from the code and README.
- **A run is live while its wrapper or its session is** (`run_alive()`), for backpressure
  and the reaper. A killed wrapper no longer gets its working agent's task swept.
- **`max-runtime` then a real exit:** `ended` and `reaped: max-runtime` stay (the slot
  release), and the wrapper adds `exit_code`, `exited` and `outcome`.
- **`run.ended` carries `exit_code`** when the wrapper observed one. For a record the wrapper
  closed, the next tick emits it once and sets `run_ended_emitted`. Records the reaper
  closes set the marker too. Every record read-modify-write holds a `flock` on the launch
  directory, so the wrapper and a `max-runtime` close can't overwrite each other.
- **The sweep note says what is known:** `exit N`, `exited 0 without closing its task`,
  `killed by SIGx`, or `exit code unknown (its wrapper was killed, or the run predates
  task-dispatcher 1.8.0)`.
- `pid_start_ticks()` moved to `run_wrap` (cli imports it), since the wrapper must not
  import cli.

### Fixed
- **A stale record no longer ends the wrapper's record wait.** A relaunch of the same task
  found the previous run's record at `<agent>-<task8>.json` and stopped waiting, so the
  run never got `child_pid`, and a killed wrapper could get a working session's task swept.
  The wait now keeps polling until its own run's record appears (audit F-01).
- Two test guards made strict: the "wrapper does not import cli" check runs in a fresh
  interpreter, and the sweep-note table rejects a signal outcome with a trailing suffix
  (audit F-07).

## [1.7.0] — 2026-12-15

### Added
- **`fixcheck` tasks launch on a READY verdict** (fixcheck-lane-2026-12 p2, vikunja#1716).
  `launch_kind()` returns `fixcheck` ahead of the `workflow_mode` test. `fixcheck_decision()`
  checks the task again (`code-review-sweep` to developer, `dedupe_key` `fixcheck:<repo>[:<n>]`,
  `build_name` `fixcheck-<repo>`, low risk, no approval, no parent, `workflow_mode`
  `semi-auto`: else `routing-failed`),
  then reads the repo's wait and result files under `code-review/fixcheck/` through the fixer
  launcher's `read_contained`. READY needs the result to be version 1 and the wait's, verdict
  `ready` with no gaps, pending units or shrunk fingerprints, every entry `absent`, every
  fingerprint the wait registered present, and `evaluated_at` after the newest registration.
  Anything else holds the task in `submitted`, logged at info only when the reason changes
  (`task-launches/fixcheck-holds/`); the tick's other per-task lines go to debug for a fixcheck. READY approves with a note naming the ref and result
  file, then launches through `launch_agent_headless` (`launched_by: dispatcher-fixcheck`).
  The routing-failed retry runs the same checks. `fixcheck` joins `VALID_TASK_TYPES`, and the
  five `FIXCHECK_*` bounds join the task-queue-mcp vocabulary gate.

### Security
- **The launch needs the verdict on the task, not only in the files** (audit round 1, F-01).
  The wait and result files sit under `~/.claude/comms`, which every agent may write.
  `fixcheck_ready()` now also requires the task's newest `code-review-sweep` record (its last
  amendment by that actor, else its description) to carry `FIXCHECK-VERDICT 1 ready <ref>
  <digest>` for the wait's ref and the result's fingerprint set. task-queue-mcp binds the
  actor to the token, so an agent can't write that line through it; a shell write to the queue
  file is the same-uid residual of vikunja#1193 (R2-04). A result file or entry with a field
  the ledger doesn't write is a hold. The hold line names `routing-failed` on the retry path
  (F-11), and the refusal table covers an over-long repo and a trailing newline (F-09).

### Fixed
- **A refused headless launch is recorded on the task's own queue file.**
  `launch_agent_headless` wrote its routing failure to `<task id>.yml`, a second file beside
  the real `<date>-<time>-<id8>.yml`, which stayed `approved` with no session. Both callers now
  pass the real path, and the function returns whether it launched. The routing-failed retry
  approved an `auto` task after the launch call whatever it returned; it now approves only a
  launched one, so a refusal is not overwritten with `approved`.

## [1.6.2] — 2026-12-11

### Fixed
- **Direct (non-run-as) launches no longer carry `SCOPED_MCP_ALERT_*`.** The headless, security-audit
  and fixer launchers copy the agent's whole `.env` into the session, and every agent `.env`
  holds scoped-mcp's ops-alert sink config. Any test suite a session ran that reads it posted
  real ntfy/Matrix alerts; scoped-mcp's own suite sent 11 per run (vikunja#1685).
  `scrub_child_env()` now drops every key starting with a `CHILD_ENV_DROP_PREFIXES` entry,
  from `os.environ` and the `.env` alike, after the merge and before the bearer-token check.
  A prefix, not names, so a new sink doesn't leak by default. The scoped-mcp PM2 servers
  source the `.env` themselves and are unaffected; sessions reach them over HTTP. The run-as
  launcher is unchanged and not covered: sudo resets the dispatcher's own env, but the
  run-as wrapper may source the agent's `.env` itself, so a scrub for that path belongs in
  the wrapper. The CloudCLI task-queue
  plugin's Start applies the same list (`launch-guards.ts`).

## [1.6.1] — 2026-11-03

### Fixed (audit-fixer-2026-11 p2 pre-audit, round 1)
- **The fixer launcher refuses what it used to read as "no plan".** An unreadable
  `build-plans/` or plan entry, a plan found only under an `archive`, `.*`, `_*` or linked
  directory, more than 2048 entries, two plans, or two `**Repos:**` lines in the header now
  go to `routing-failed`. Before, the first four launched `Repos: unverified` with the
  repo check skipped. Three cases still launch unverified, and only these: no
  `build-plans/` at all, no plan at `build-plans/<build>/plan.md` or
  `build-plans/<programme>/<build>/plan.md` (deeper is not searched), or a plan with no
  `**Repos:**` line. A linked directory on the way to either is a refusal, not followed. `build-plans/` that exists but can't be `lstat`ed is a refusal, not
  the first case.
- **The roots are pinned.** Every directory from `/` down to `fixer-handoffs/` and
  `build-plans/` is opened `O_DIRECTORY|O_NOFOLLOW` relative to the one above it and must be
  a real directory owned by this user or root that no other user can write: not
  world-writable (sticky or not), and not group-writable unless this user is the group's
  only member (forge's `~/.claude` is 0775 group `ted`). The handoff and plan are opened relative to
  that fd, and `build-plans/` is listed through it, so a link swapped in for a root or any
  directory above it after the check is never followed: there is no second path lookup. The PreCompact guard check walks every directory from
  `/` down to the guard, not only its own directory.
- **A `pre_audit` task never goes to operator approval.** One with `requires_approval:
  true`, a `needs_approval` source or a high risk used to take the approval branch ahead of
  `launch_kind`, and an operator approval left it `approved` with none of the checks run.
  It now reaches `launch_fixer`, which refuses `requires_approval: true` itself.
- **Malformed input routes to failure instead of aborting the tick.** A non-mapping
  `payload`, an unhashable build-task `status`, an impossible timestamp in the front matter
  (`2026-02-30`), or any other exception from a check now ends in `routing-failed` with the
  exception's type name.
- **Refusal reasons name the field, not the value,** for `task_type`, `target_agent`, a
  malformed `**Repos:**` entry (its position) and duplicate plans (a count). A refused
  handoff or plan read names the file and the component's position, never the path: a
  `build-plans/` programme directory is agent-named. These reasons reach Matrix on
  dead-letter.
- **The session log is checked before the task is approved.** Every directory from `$HOME`
  down to `~/.pm2/logs` must be a real directory owned by this user, and not group- or
  world-writable unless an ancestor already shuts out every other user (forge's `~/.pm2` is
  `0700`). A directory the launcher creates is `chmod 0700` after `mkdir`, whatever the
  umask; an existing one is never changed. The log is opened `O_NOFOLLOW|O_NONBLOCK`, so a
  planted link or FIFO is refused instead of followed or waited on, and it is created and
  `fchmod`ed `0600`. A log that can't be opened is a refusal like any other check.
- **A session that fails to start after approval goes to `routing-failed`,** not left
  `approved` with nothing running.
- **A non-mapping `payload` no longer raises on the submitted tick** before the fixer's
  own check sees it.
- **Inherited per-agent credentials are dropped** (`SCOPED_MCP_BEARER_TOKEN`,
  `TASK_QUEUE_TOKEN`, `GITHOST_MCP_AUTH_TOKEN`) before the agent's `.env` is applied, so a
  fixer gets the agent's own or none, and the bearer presence check sees the agent's own.
- **One poison queue file no longer aborts the tick.** `process_submitted`,
  `process_routing_failed` and `archive_expired` each catch any exception per task (an
  unhashable `risk_level`, `task_type` or `status`, say), and a file that does not parse or
  is not a mapping is caught too.
  Each such file is quarantined in `dead-letters/` with the type name only, and the tick
  goes on. It is not parked for a retry: it may have raised before its approval decision
  ran, and the retry pass approves without one. At most 20 move per tick, with one
  `#alerts` summary per tick (counts only), not one per file; a file that cannot be moved
  stays and alerts at most every 15 minutes. `archive_expired` skips a non-mapping, and
  archives a task whose `ttl_days` is not an integer on the 30-day default rather than
  dead-lettering it. The summary is sent from a `finally`, so a pass that raises still
  reports what it moved; a failed send carries its moved count into the next tick's
  summary and does not start the debounce, and a debounce stamp dated in the future is
  ignored. `matrix_notify` now returns whether the send was confirmed.
- **A dead letter never overwrites an earlier one** of the same name: it is linked in as
  `<stem>.<n>.yml` instead. A failed fd close in cleanup no longer replaces the
  result or the refusal it follows.
- **YAML aliases are refused** in the handoff front matter, as merge keys already were.

## [1.6.0] - 2026-11-02

Build plan `audit-fixer-2026-11-p2-fixer-autolaunch`, Phase 2. vikunja#1365.

### Added

- **The fixer launcher, `launch_fixer()`.** A `pre_audit` task (task-queue-mcp v0.16.0)
  launches a fresh headless session of its own agent to run `shared-build-fixer`, with no
  operator Start. `launch_kind()` returns `fixer` for it ahead of the `workflow_mode` test,
  and `fixer` is in `LAUNCHING_KINDS`, so it takes a concurrency slot and a relay waits for
  the session that queued it. The handoff path is built from the task's `build_name`,
  `audit_round` and `handoff_seq`. Before it approves anything, the launcher refuses the
  task unless the handoff is a regular file with no link under the root, its front matter
  names this task's build, round, seq and agent and a live `build` task of that build for
  that agent, every repo on the plan's `**Repos:**` line is in the handoff's `repos:`, and
  the PreCompact guard is installed root-owned. The prompt carries validated values only,
  the environment gets `FORGE_LAUNCH_KIND=fixer`, and the run record says
  `launched_by: dispatcher-fixer`. The routing-failed retry path calls the same function,
  with the same per-agent cap.
- `pre_audit` in `VALID_TASK_TYPES`, and `FIXER_AGENTS`, both asserted equal to
  task-queue-mcp's by `tests/test_task_queue_vocabulary.py`, which now also reads
  `frozenset({...})` literals.
- `handoff_seq` in bus event metadata.

## [1.5.0] - 2026-10-16

Build plan `operator-panel-2026-09-p3-lifecycle-events`, Phase 3. vikunja#553.

### Changed

- **`task.dispatched` → `task.pending-approval`** in `request_approval`. The task had not
  been dispatched anywhere; it was waiting for the operator.
- **`task.workflow_started` → `task.workflow-started`** (vikunja#553). agent-bus v0.5.0
  declares both for one release.
- **`task.approved` is emitted in `approve_and_write`**, the one place it is written, so
  the Temporal and refused-audit branches and the routing-failed retry path no longer
  write `approved` silently.
- Every status-writing event carries `from_status` / `to_status`; `bus_metadata` also
  carries `build_name` / `audit_round` when the task has them.
- The `bus` extra pins agent-bus v0.5.0.

### Added

- `task.dead-lettered` in `move_to_dead_letter` (vikunja#557's silent drops).
- `run.started` when a run record is written, `run.ended` (with `reaped`, never an exit
  code) when one is closed.
- `task.completed` and `task.workflow-started` on the routing-failed retry path, which
  wrote those statuses with no event.
- `.coderabbit.yaml` with `inheritance: true`.

### Security

- **`bus_log` never raises** (security audit F-05; CodeRabbit CR-01 on #7). Several emits
  now sit between a state write and the work that follows it. Before this fix a raising
  client could leave an approved task unlaunched, a dead run unswept, or a dead letter
  without its Matrix alert. The failure is logged at error. The real client is
  `cli._bus_client`, and `test_bus_emitter_live.py` now identifies it there.

### Removed

- The stuck-run sweep's own `task.failed`. The close goes through task-queue-mcp's API,
  and task-queue-mcp v0.14.0 emits it, with `actor` and `on_behalf_of`.

## [1.4.0] - 2026-08-29

Build plan `agent-workflow-interop-2026-08`, Phase 5.2–5.5. Tickets vikunja#560, #561.

### Removed

- **`publish_nats()` and its four call sites, outright — no deprecation window.** The
  dispatcher published `tasks.submitted` / `tasks.approved` / `tasks.failed` /
  `tasks.approval-requested` by shelling out to the `nats` CLI, alongside agent-bus
  publishing the same logical events on its own subject: two subjects, two payload
  shapes, one set of events, and only one of them with a consumer.

  Verified before deleting rather than assumed — the preflight measurement was
  re-checked against the live host at build time: **zero** JetStream streams captured
  `tasks.*`, `tasks.{submitted,approved,failed,approval-requested}` appears nowhere in
  `~/repos/personal` or `~/scripts` outside this repo and its own tests, and
  `nats.conf`'s per-agent grants are scoped to `tasks.<agent>.>` subtrees that none of
  those subjects match. Every one of those publishes was being discarded on arrival.

  This also removes the dispatcher's only reason to shell out to a `nats` binary, which
  was a PATH dependency in a cron context — a class of failure this repo has hit before.

### Added

- **Correlation ids on every bus event.** All seven `bus_log()` sites now pass
  `metadata={"task_id", "run_id", "workflow_mode", "risk_level"}` via a new
  `bus_metadata()` helper. Joining a bus event to its task previously meant
  string-parsing a filename out of `artifact_path`, while the `publish_nats()` call on
  the adjacent line was already sending a structured `{"task_id": ...}` — the emitter
  with no consumer was the only one carrying the id.

  Fields with no value are omitted rather than emitted as null, so a consumer can tell
  "this event has no run" from "this event's run id failed to resolve". Only the
  stuck-run sweep holds a run record when it logs, so `run_id` is an argument rather
  than a task field.

  The build plan said six sites. There are seven — `task.dispatched` in
  `request_approval()` was missed when the plan was written, which is why
  `tests/test_bus_correlation.py` asserts the COUNT as well as the property.

- **`tests/test_bus_vocabulary.py`** — a new gate, in its own CI job. Parses the event
  types out of `cli.py` with `ast` and asserts each is declared in agent-bus's
  `event_vocab.py`, read from that repo's `main`. This is the check that would have
  caught `task.workflow_started`, emitted here for months while undeclared upstream; it
  reached the cross-agent log only because every caller happened to leave `scope` at its
  default. agent-bus v0.4.0 turned that accident into a rejection under
  `AGENT_BUS_STRICT_VOCAB=enforce`.

  It refuses a computed event type rather than skipping it, and it has no
  skip-on-no-network path — a check that passes when it could not read the upstream
  reports the same result whether or not the two sides agree.

- **`tests/fixtures/launch-policy-corpus.json`** — 27 accept/reject cases for the launch
  policy validator, loaded by this suite AND by the CloudCLI plugin's, which fetches it
  from this repo's `main`. The plugin's `launch-policy.ts` carried a comment saying the
  Python side "must keep computing this the same way"; this is that comment as a test.
  Resolved values are compared, not just verdicts — the `.resolve()` divergence that
  motivated this changed what a spawn's cwd would be long before it changed any
  accept/reject answer.

- **The agent-bus dependency pin moves to `945ea2d` = `v0.4.0`**, which is where
  `AGENT_BUS_STRICT_VOCAB` and the JetStream publish live. Required rather than
  cosmetic: the new bus-vocabulary gate checks this dispatcher's emitted types against
  that release's vocabulary, and under `enforce` an undeclared type is rejected outright
  instead of warned about. Still pinned by SHA — tags are mutable on GitHub and this
  installs into a root-owned venv — with the tag named in a `pyproject.toml` comment,
  because nobody can read a version out of a bare SHA.

- **The dead-letter and archive directory names are now gated** in
  `test_task_queue_vocabulary.py`. `task-dispatcher` writes
  `~/.claude/task-queue/dead-letters/` and task-queue-mcp reads it, through two
  independent literals nothing pinned together; if the writer's name drifted,
  `get_task` and `list_tasks` would silently stop finding new dead letters — vikunja#557
  recurring inside the fix for vikunja#557. Carried in from the Phase 1 audit, which
  deferred it here by name.


## [1.3.0] - 2026-08-29

Gives every launch a run record, then uses it for the two things that were impossible
without one: a concurrency cap and a stuck-run sweep.

Tracker: vikunja#559. Build plan: agent-workflow-interop-2026-08, Phases 3 and 4.

### Added

- **A run record beside every launch log.**
  `~/.claude/comms/artifacts/task-launches/<agent>-<task8>.json`, carrying `run_id`,
  `task_id`, `agent`, `launched_by`, `run_as_user`, `launcher`, `workflow_mode`,
  `started`, `pid`, `pid_start_ticks`, `ended`, `exit_code` and `log_path`.

  A launch was previously a side effect — `Popen(...)` and return, no pid, no exit code,
  no wait. Nothing recorded that a session had started, so nothing could observe that one
  had stopped, which is why 13 tasks sat at `in-progress` from as far back as 2026-05-28
  with no mechanism in the system able to notice them.

  The record is a **sibling** of the log, not a replacement. `<agent>-<task8>.log` is
  parsed by the CloudCLI task-queue plugin and matched by the launch-log retention job
  (vikunja#545); renaming it to make room would have silently stopped both.

- **`FORGE_RUN_ID` and `FORGE_TASK_ID` in the launched session's environment**, next to
  `FORGE_WORKFLOW_MODE`. This is what makes a Langfuse trace joinable back to the task
  that paid for it — "what did this build cost" was previously unanswerable.

  For the one run-as agent `sudo` scrubs the environment, so they travel as
  `--run-id`/`--task-id` flags to `run-steward.sh` instead. Those flags are passed **only
  if the deployed launcher is found to accept them**: it refuses unknown options outright,
  and the launcher deploys from a different repository by a root script, so the two are
  routinely out of step. Until `host-forge/scripts` is redeployed the flags are withheld
  and a warning is logged; the record itself is unaffected.

- **The security-audit launch is recorded too.** It is a third launcher, and it launches
  headlessly even in `semi-auto`, which makes it the commonest kind of concurrent session
  on this host. A cap that counted the other two and not this one would be a cap in name
  only. Its log stays at `~/.pm2/logs/security-audit-<build>.log`, keyed by build name;
  the record points at it from the launch directory.

- **Concurrency caps.** `DISPATCHER_MAX_CONCURRENT_RUNS` (default 4) and
  `DISPATCHER_MAX_RUNS_PER_AGENT` (default 1), counted from live run records. There was no
  cap at all: ten `auto` tasks landing in one tick spawned ten concurrent Claude sessions
  against one API key. Non-positive is unlimited.

  A task that cannot get a slot **stays `submitted`** and is re-read next tick. No new
  status was invented — a status is a vocabulary shared with task-queue-mcp and the
  plugin's parity gate, and adding one on a single side is the drift class this
  dispatcher's own vocabulary tests exist to catch.

- **A stuck-run sweep.** When a run record is reaped dead and its task is still
  `in-progress`, the task is moved to `failed` through task-queue-mcp's control API at
  `POST /tasks/{id}/update` with `on_behalf_of`, so the history records `actor: operator`
  alongside the agent's name and reads as a sweep years later rather than as the agent
  having quietly closed its own work. There is **no fallback to writing the queue file**:
  without the shared secret the sweep logs and does nothing.

  It is evidence-gated and cannot reach the pre-existing backlog. It enumerates dead runs
  and looks their task up, so a task with no run record is structurally out of reach.

- **`DISPATCHER_MAX_RUN_SECONDS`** (default 6h). A run still alive past it has its
  concurrency slot released and is marked `reaped: "max-runtime"`. It does **not** end the
  session and does **not** touch the task: sweeping the task of an agent that is
  demonstrably still working would fabricate a failure, and would strand the work as well,
  since `completed` is only reachable from `in-progress`.

### Fixed

- **A dead OAuth burned a launch attempt per queued task per tick.**
  `alert_auth_blocked()` debounced the *alert* at 900s but not the *attempt*, so a
  credential outage sent every queued task to `routing-failed` with a retry backoff —
  turning a 15-minute outage into a queue that needed chasing by hand. Launches are now
  held at `submitted` while the same stamp is fresh.

### Changed

- **`launch_kind()` is the single decision about what a tick will do with an approved
  task**, called by both the backpressure gate and the dispatch branch. The gate has to
  run before the approval is written (a held task cannot stay `submitted` once `approved`
  is on disk), which made it a second reader of a decision the dispatch branch already
  made. One function, two callers.
- **`launch_log_name()` is the one producer of the `<agent>-<task8>.log` convention.** It
  was previously an inline f-string with no name, so the reader in the plugin had nothing
  to be pinned to.
- **`read_env_file()` extracted from `load_agent_env()`** — the sweep needs the same parse
  against `~/.secrets/*.env`.
- **`_auth_stamp_age()` extracted from `alert_auth_blocked()`**, now read by the alert and
  the launch gate.
- CI coverage floor raised 94 → 96 (measured 96.64%, up from 95.19%).

### Known gaps

- **`exit_code` is null for every dispatcher-launched run**, with `reaped: "pid-gone"`.
  This is deliberate and not a stub. A cron tick spawns a detached child and exits, so the
  child is reparented and its status is reaped by init — there is no `waitpid()` to call
  and no surviving `/proc` entry to read one from. A zero would be a counter reporting
  success for something nobody observed succeed, which is the failure this record exists
  to expose. The CloudCLI plugin is a long-lived process and records a real exit code for
  the runs it starts.
- **`run-steward.sh` exports `FORGE_WORKFLOW_MODE` before sourcing the agent env file**,
  so a key of that name in the env file would silently replace it. The new
  `FORGE_RUN_ID`/`FORGE_TASK_ID` exports are placed after the source for that reason;
  moving the mode export was left out of scope as it cannot be exercised without `sudo`.

## [1.2.0] - 2026-08-28

Deduplicates the audit-launch block that had drifted between the two dispatch functions,
and takes test coverage from 46.47% to 94.86% with the CI floor ratcheted to match.

Tracker: vikunja#551.

### Fixed

- **An audit relaunched by the routing-failed retry path had no task id in its prompt.**
  `process_submitted` and `process_routing_failed` carried the same 19-statement
  audit-launch block, and it had drifted: only the `process_submitted` copy validated the
  task id against `TASK_ID_RE` and passed `Task ID:` in the prompt. Headlessly there is no
  session-start sweep to fall back on and `build_name` does not identify a queue entry, so
  a security agent launched by the retry path had no route to claiming or closing its own
  work. The two copies are now one function and both call sites pass the id.

  The build plan recorded the copies as differing by one comment and one line wrap. They
  differed by that and by this.

### Changed

- **Three blocks extracted from the two dispatch functions**, with no other behaviour
  change. `launch_security_audit()` (two call sites), `approve_and_write()` (two),
  `request_approval()` (one — extracted for testability, not for duplication). The
  `relative_to(audit_root)` traversal-containment check now exists once instead of twice.
  All six pre-existing test files pass unmodified, which is the check that an extraction
  did not quietly change something.

- **CI coverage floor raised from 46 to 94.** The measured value of what this release
  ships is 94.86%. The build plan asked for 80; 80 would pass today while permitting
  fifteen points of silent regression, so the floor follows this repo's existing rule that
  it is the measured value and a ratchet.

- **New tests are pytest; the six standalone scripts stay standalone.** Each of those
  redirects `$HOME` and imports the dispatcher at module scope with a setup specific to
  what it pins, and rewriting 1,182 lines of working tests buys no coverage. They keep
  their own CI steps so a failure stays attributable to one file.

### Added

- **Test coverage 46.47% -> 94.86%** (`cli.py` 46.90% -> 94.75%; `__init__.py` and
  `__main__.py` both 0-or-partial -> 100%). 207 tests across ten new pytest files, covering
  the surface that only runs when something goes wrong: the whole retry and re-dispatch
  path, TTL archival, dead-lettering, Matrix notification, the Temporal launch, the auth
  guard, both launchers' refusal branches, and a full `main()` tick.

  `tests/test_security_audit.py` is the suite the traversal-containment check never had —
  it was uncovered in both copies, so "the existing tests still pass" was never evidence
  the extraction preserved it. Mutation-verified: 12/12 injected defects caught, including
  `resolve()` -> `os.path.normpath`, which reads as a simplification and is caught only by
  the symlink case.

- **`tests/test_ci_wiring.py`** — asserts every test file is either collected by pytest or
  named in `conftest.collect_ignore`, and that each ignored script is run by its specific
  CI job. Adding a test file was a two-step operation here and the second step is easy to
  forget; a pytest file listed in `collect_ignore` is run by nothing while CI stays green.

## [1.1.0] - 2026-08-28

Repairs the agent-bus emitter that v1.0.0 silently killed, stops the dispatcher writing
41 MB of duplicated unrotated log text, and puts a floor under coverage in CI.

Tracker: vikunja#550; also the code half of vikunja#552.

### Fixed

- **The agent-bus event stream was dead for the entire life of v1.0.0.** The extraction
  correctly removed a hardcoded `sys.path.insert(0, ~/repos/personal/agent-bus)`, and the
  `bus` extra meant to replace it asked for `agent-bus-client` — a distribution that does
  not exist anywhere. The real name is `agent-bus`. Because `cli.py` catches `ImportError`
  and degrades to a no-op logger, nothing failed, nothing warned, and every event type the
  dispatcher emits stopped reaching the signed audit trail at 18:32 EDT on 2026-08-27.
  The dispatcher ran clean and logged clean the whole time.

  The extra now points at `agent-bus @ git+https://github.com/TadMSTR/agent-bus`, pinned by
  commit SHA rather than by the `v0.3.1` tag it points at: tags are mutable on GitHub and
  this installs into a root-owned venv.

  Requires agent-bus ≥ v0.3.1, which is what made the client installable without the
  server's `fastmcp` / `cryptography` / `nats-py` dependencies.

- **Two log sinks, both unrotated, with byte-identical tails.** `logging.basicConfig`
  installed a `FileHandler` on `~/.claude/task-queue/dispatcher.log` *and* a
  `StreamHandler`, while cron already redirects stdout to
  `~/.pm2/logs/task-dispatcher-out.log`. Both files had reached 20.6 MB. The `FileHandler`
  is gone, making cron's redirect the single sink — chosen over the reverse because that
  path is the one logrotate bounds under vikunja#552.

  **This moves the dispatcher log.** `~/.claude/task-queue/dispatcher.log` stops being
  written; the live log is `~/.pm2/logs/task-dispatcher-out.log`. Nothing reads the old
  path at runtime — verified across `~/repos`, `~/scripts`, `~/.claude/skills` and
  `~/.claude/manifests` — but documentation referring to it is now stale.

- Roughly 63% of log lines were a 2-minute heartbeat. `=== task-dispatcher run start ===`
  and `Loaded N agent manifests: [...]` are now DEBUG. The manifest list is also sorted;
  it was emitted in dict order, which defeats `uniq` and would defeat log-based dedup.

  `=== task-dispatcher run complete ===` **stays at INFO, with its exact wording**, and
  carries a comment saying so. vikunja#479 may key a Loki `absent_over_time` cron-liveness
  alert on that string, and demoting it would silence the alert rather than fire it.

### Added

- **`tests/test_bus_emitter_live.py`** — the point of this release. It asserts the emitter
  is *wired*, not merely that the code imports: that `cli.bus_log.__module__` is
  `agent_bus_client` rather than the `except ImportError` stub, that calling it writes
  hash-chained records to the cross-agent log, and that nothing lands in the session log.

  The `try/except ImportError` fallback is deliberately **kept**. A cron job should not die
  because an optional logging client is missing. What was missing is any assertion that the
  non-degraded path is the one in production — this is the third configured-but-dead
  emitter on forge (vikunja#444, #436, #550), and the failure mode is always that success
  is reported by the absence of an error.

  No skip path: if the extra is not installed the test fails, as `test_gitleaks_gate.py`
  and `test_task_queue_vocabulary.py` do. A skip would restore the original defect one
  level up — the suite would go green on exactly the configuration the test exists to
  reject.

  It also re-derives the emitted event types from `cli.py`'s AST and fails if they disagree
  with its own list, in either direction. That check found on its first run that the
  dispatcher emits **six** event types, not the five that vikunja#550, the build plan and
  the v1.0.0 notes all counted — `task.workflow_started`, from the Temporal branch of
  `process_submitted()`, had been missed by every previous enumeration and was absent from
  agent-bus's `CROSS_AGENT_EVENTS` (fixed in agent-bus v0.3.1; the spelling inconsistency
  is tracked as vikunja#553).

- CI `bus-emitter` job — installs `.[dev,bus]` and runs the above. Separate from `test`
  because it is the only job installing from a `git+https` ref, so it is the only one that
  can go red for a network reason rather than a defect in the commit.

- CI `coverage` job — `coverage run -p` per test, `combine`, then
  `coverage report --fail-under=46`. Coverage was configured in `pyproject.toml` and
  measured by nobody, so it drifted unobserved. The floor is the measured value of what
  this release ships, not an aspirational one; raising it is vikunja#551's job.

  46 rather than the 47 the build plan specified — the same measurement. The plan read
  `coverage report` at precision 0, where 46.56% displays as `47`; deleting the now-unused
  `LOG_FILE` constant removed a *covered* statement and took it to 46.47%. Nothing
  regressed, a rounding boundary was crossed. `precision = 2` is now set so the next
  ratchet cannot hide half a point inside rounding.

### Changed

- Module docstring no longer claims transitions are logged to `dispatcher.log`.
- `LOG_FILE` removed — nothing wrote to it after the handler change, and a constant naming
  a file that is never written is worse than no constant.

## [1.0.0] - 2026-08-27

First release as a standalone package. Previously a single file in a heterogeneous
scripts repository, run by cron directly out of a git working tree.

The commit history from that repository is preserved — this is a `git filter-repo`
extraction, not a fresh copy.

### Added

- Packaging: `pyproject.toml`, pinned `httpx` and `pyyaml`, console entry point.
- `--version`, answered before the agent roster is read so it remains usable as a deploy
  drift-check on a host where the roster is missing or malformed.
- `tests/test_version_no_roster.py`, pinning both halves of that behaviour: `--version`
  works without a roster, and a real run without one still fails loudly.
- GitHub Actions CI on push and pull request, across Python 3.11/3.12/3.13, with ruff
  blocking. The previous home ran these tests only on a manual trigger.
- `.gitleaks.toml`, `.gitignore` with secrets patterns, `SECURITY.md`, `AGENTS.md`.
- A `secret-scan` CI job that installs a pinned gitleaks, asserts the gate still fires on a
  planted secret, then scans full history. The config previously shipped without anything in
  CI running it.
- `tests/test_gitleaks_gate.py` — proves the leak gate fires, including on a secret sharing
  a line with each credential variable name this codebase mentions. Carries an explicit
  control assertion, because a probe that cannot fire reports "clean" and a broken probe
  reports the same thing.
- `tests/test_task_id_validation` — pins the exact 8-4-4-4-12 task id form.

### Changed

- **The agent roster now resolves from `$HOME`, not from the module's own directory.**
  This package deploys to a venv, so a `__file__`-relative default would look beside the
  installed module, find nothing, and hard-fail every tick — while the CloudCLI plugin,
  which hardcodes `~/scripts/agent-launch.yml`, carried on reading the real file. The two
  consumers now agree by construction.
- `--version` moved out of `main()` into the console entry point. Handling it in `main()`
  meant importing the module first, and importing the module loads the roster and raises
  when it cannot — so the drift check failed precisely on the hosts where it was needed.
- The `agent-bus` client is a real optional dependency (`[bus]` extra) instead of an
  absolute path inserted into `sys.path`, which worked on exactly one machine.
- Comments describing the run-as design now state the invariant rather than the
  exploitation path.
- Lint debt cleared: dead imports removed, `contextlib.suppress` for two
  `try`/`except`/`pass` blocks, modernised `datetime` usage, consistent formatting. Ruff
  was non-blocking in the previous repository. No behaviour change — the long-line rewrap
  was verified AST-identical.

### Security

- Task ids are validated against the exact 8-4-4-4-12 UUID form. The previous
  `[0-9a-f\-]{36}` spelling accepted 36 dashes, 36 undelimited hex characters, and any
  regrouping of the right charset. Not a traversal or shell sink — `Popen` takes a list and
  the charset excludes `/` and `.` — so this tightens a validator rather than closing a
  hole. Checked against 200 live queue ids first; all are canonical, so nothing in flight is
  rejected. The pattern was spelled three times and is now one constant.
- `.gitignore` covers core dumps. A core file from this process holds resolved bearer tokens
  in memory, and this repository is public.
- The `.gitleaks.toml` allowlist was removed rather than re-scoped. Testing showed a global
  allowlist suppresses nothing on the pinned gitleaks version — not the default ruleset, not
  even this file's own custom rules — across twelve config combinations. It failed safe, but
  a block documenting a protection it does not provide will be trusted by the next reader.
  The behaviour is now asserted by a test instead of implied by config.

### Notes

- `tests/fixtures/agent-launch.yml` is a fixture copy. The live roster stays at
  `~/scripts/agent-launch.yml`, shared with the CloudCLI task-queue plugin.
- This package invokes `~/scripts/temporal-workflow-start.sh` by path. That script is not
  vendored here. See `AGENTS.md`.
