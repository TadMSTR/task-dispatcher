# task-dispatcher

The launch-control plane for an agent fleet: a cron-driven process that reads a directory
of YAML task files, decides which ones may start a headless agent session, and launches
them.

It is the single path by which any agent starts. That is the whole design premise, and it
is why this repository is shaped the way it is — pinned dependencies, a version string, a
deploy target outside any git working tree, and tests that fail loudly rather than skip.

## What it does

Every two minutes it:

1. Reads task files from `~/.claude/task-queue/`.
2. Validates each against the queue vocabulary — statuses, task types, workflow modes.
   These sets are shared with [task-queue-mcp](https://github.com/TadMSTR/task-queue-mcp),
   which owns the schema, and CI asserts they have not drifted.
3. Applies the approval rules for the task's `workflow_mode` (`auto`, `semi-auto`,
   `manual-then-auto`) and risk level.
4. Reaps the previous tick's launches: a run whose process is gone is stamped ended, and
   if its task is still `in-progress` it is swept to `failed` through the control API's
   operator route.
5. Launches the target agent headlessly — subject to the concurrency caps — or notifies
   and waits for a human. Three task types launch whatever their `workflow_mode`: an
   `audit` for security, a `pre_audit` fixer task (see [The fixer launcher](#the-fixer-launcher)),
   and a `fixcheck` task once its own verdict line and its result file read READY (see [Fixcheck tasks](#fixcheck-tasks)).
   A security return carrying `audit_outcome` launches too, unless it is held for Ted (see
   [Security returns](#security-returns)), and so does a `deploy` or `fix` task that
   developer or sysadmin queues for the other during a build, up to a per-build cap (see
   [Crossagent tasks](#crossagent-tasks)).
6. Archives expired tasks and retries ones whose routing failed.

## Run records

Every launch writes `~/.claude/comms/artifacts/task-launches/<agent>-<task8>.json` beside
the log it already wrote. It is a sibling, never a replacement: the `<agent>-<task8>.log`
name is parsed by the CloudCLI task-queue plugin and matched by the launch-log retention
job, and both would silently stop matching if it moved.

```json
{
  "run_id": "…", "task_id": "…", "agent": "developer",
  "launched_by": "dispatcher", "run_as_user": null, "launcher": null,
  "workflow_mode": "auto", "started": "…", "pid": 12345,
  "pid_start_ticks": 990312, "ended": "…", "exit_code": 0,
  "log_path": "…/developer-8fb669e5.log",
  "child_pid": 12350, "child_pid_start_ticks": 990313,
  "reaped": "exited", "run_ended_emitted": true
}
```

`run_id` and `task_id` also reach the session as `FORGE_RUN_ID` and `FORGE_TASK_ID`,
which is what lets a Langfuse trace be joined back to the task that paid for it. For the
one run-as agent, `sudo` scrubs the environment, so they travel as `--run-id`/`--task-id`
flags instead — and only if the *deployed* launcher is found to accept them, because it
refuses unknown options outright and the two artefacts deploy separately.

### Real exit codes: the run wrapper (1.8.0)

A cron tick spawns a session and exits, so nothing is left to `waitpid()` on it. Until
1.8.0 every dispatcher-launched record therefore ended `exit_code: null`, `reaped:
"pid-gone"`. Since 1.8.0 every launcher (headless, fixcheck, audit, fixer) starts the
session under `task_dispatcher.run_wrap`:

```
python -I -m task_dispatcher.run_wrap --record <record> --run-id <uuid> -- <session argv>
```

The wrapper is the record's `pid`. It starts the session as its child, passing the argv
through unchanged (no shell), adds `child_pid` and `child_pid_start_ticks` to the record,
waits, and writes the outcome:

| `reaped` | `exit_code` | Meaning |
|---|---|---|
| `exited` | the code | the session exited; the wrapper saw it |
| `signal:<NAME>` | null | a signal killed the session (`signal:SIGKILL`) |
| `pid-gone` | null | the wrapper itself was killed, or the record predates 1.8.0 |
| `max-runtime` | null, then the code | before 1.15.0 only: the slot was released at `ended`; when the session does end, the wrapper fills `exit_code` and adds `exited` (when) and `outcome` (`exited` or `signal:<NAME>`). Since 1.15.0 an overrun keeps its slot (see [Backpressure](#backpressure)) and no new record gets this value |

**A null code is never filled with an invented zero.** `pid-gone` with a null code now
means "the wrapper was killed", not "the dispatcher can't know".

**A run is live while either pid is.** If only the wrapper is killed (SIGKILL, OOM), the
session keeps working, still counts against the concurrency caps, and its task is not
swept. Once the session also dies, the reaper closes the record `pid-gone`.

The wrapper exits with the session's code (128+N for a signal) and forwards SIGTERM,
SIGINT and SIGHUP to it. If the record never appears (the dispatcher's write failed), it
writes one line to the launch log and never creates a record.

Writing a record emits `run.started` to agent-bus. `run.ended` is emitted once per run by
the tick: when the reaper closes a record (`pid-gone`; `max-runtime` before 1.15.0), or, for a record the
wrapper closed, on the next tick. `run_ended_emitted` marks it. `run.ended` carries
`exit_code` when the wrapper observed one. Readers of "live runs" should use the two
events rather than these files.

A run that ends with its task still `in-progress` is swept to `failed`, and the note says
what is known: `exit N`, `exited 0 without closing its task`, `killed by SIGx`, or `exit
code unknown (its wrapper was killed, or the run predates task-dispatcher 1.8.0)`.

`pid_start_ticks` is field 22 of `/proc/<pid>/stat`, recorded so a recycled pid cannot
keep a finished run counted as live — a concurrency cap that has silently stopped issuing
launches looks exactly like a quiet queue.

`launched_by` is `dispatcher` for a generic headless launch, `dispatcher-audit` for a
security audit, `dispatcher-fixer` for a fixer session, `dispatcher-fixcheck` for a
fixcheck, `dispatcher-return` for a security return and `dispatcher-crossagent` for a
crossagent task. A security return's session also gets `FORGE_LAUNCH_KIND=return`, and a
crossagent task's gets `FORGE_LAUNCH_KIND=crossagent` (only those two launches set them; the
fixer launch sets `fixer`, and the other `launch_agent_headless` launches drop an inherited
value). `FORGE_TASK_ID` alone is set by the CloudCLI plugin's Start too, so the launch kind
is what tells a session the dispatcher started it unattended: shared-build-review Step 0
reads `return`, and the developer and sysadmin Session Start reads `crossagent`.

Since 1.11.0 a record also has `build_name`: the task's, when it matches
`[A-Za-z0-9_-]{1,128}`, and null otherwise. The crossagent launch cap counts records by it.

A run alive past `DISPATCHER_MAX_RUN_SECONDS` gets `overrun_alert_pending` while the #alerts
message is being sent, and `overrun_alerted` once Matrix confirms it. The record stays open.

### Interactive run records (1.15.0)

A session nobody launched holds a slot too. Before 1.15.0 the caps counted only this
dispatcher's launches and the CloudCLI plugin's Starts, so a session Ted opened in CloudCLI
and named a task in was invisible, and the next tick launched that agent's fixer beside it.

A managed Claude Code hook, host-forge/scripts `session-run-record-hook.py`, writes one
record per session to `task-launches/interactive/<agent>-<session_id>.json`. It skips any
session with `FORGE_RUN_ID` set (this dispatcher's and the plugin's launches already have a
record), any session whose cwd isn't `~/.claude/projects/<agent>`, and any uid but ted's. The
directory is separate so `iter_run_records()`, the sweep, `run.ended` and the plugin's
reader never see these records. **They hold a slot and do nothing else:** no task is read,
swept or closed from them. The schema, pinned by `tests/fixtures/interactive-record.json`
(the hook's tests load a vendored copy):

```json
{
  "schema": 1, "agent": "developer",
  "session_id": "66b90f4d-fcb3-417c-96f8-599987b28c28",
  "launched_by": "interactive", "entrypoint": "claudecodeui",
  "pid": 1625385, "pid_start_ticks": 915498746,
  "state": "busy", "state_since": "…", "started": "…"
}
```

| Hook event | `state` |
|---|---|
| `SessionStart`, `Stop`, `StopFailure` | `idle` |
| `UserPromptSubmit` | `busy` |
| `SessionEnd` | `ended`; `idle` under CloudCLI (`entrypoint: claudecodeui`) |

`pid` is the session's `claude` process (the hook's grandparent: hooks run under `sh -c`).
**CloudCLI runs one `claude` process per turn**, not per session. When a turn ends with
nothing outstanding it closes the CLI's stdin and the process exits. Background work holds
it for up to 30 minutes of silence. Every turn starts a new `claude --resume`, whose hooks
write the new pid. So a record counts:

- `busy`: while its pid is alive with matching start ticks;
- `idle`: for `DISPATCHER_INTERACTIVE_IDLE_GRACE_SECONDS` after `state_since`, pid alive or
  not, and, for a CloudCLI record, for as long as its pid is alive (a held process);
- `ended`: never.

`slot_denial()` names the session (`held by interactive developer 66b90f4d`). The read is
bounded: the directory is opened `O_NOFOLLOW` and listed only to one past the cap, each name is
lstat'd before it is opened (so only a regular file of at most 4 KiB is ever opened, and then
matched to that inode), and a directory with more than 256 `.json` files is not read at all: every
launch holds and the tick logs it. A directory that exists but can't be opened or listed also
holds every launch, with the reason in the denial; only a missing one means no sessions. A
`.json` file that is not a valid record (unparseable, a schema this reader doesn't know, not a
regular file) holds no slot, so the tick logs the count at warning and `--slots` shows it.
Each tick deletes up to 32 records that no longer count and whose pid is dead, or that `ended`
more than 24 hours ago. Each is renamed aside and checked by inode first, so a record the hook
rewrote since the read is put back.

**NOT A BOUNDARY.** Any same-uid process can write a record here and hold an agent's launches,
the same exposure as the launch records. A planted record can only hold
launches, never cause one, and without a live pid it holds for at most the idle grace.

## The fixer launcher

Since v1.6.0 (audit-fixer-2026-11 p2). When a build finishes, the build agent writes a
handoff file and queues a `pre_audit` task to itself. On the next tick `launch_fixer()`
starts a fresh session of that agent to run the pre-audit loop (`shared-build-fixer`),
with no operator Start. It runs before the `workflow_mode` test, as the audit launcher
does, and takes a concurrency slot. With `DISPATCHER_MAX_RUNS_PER_AGENT=1`, a relay
(`h1`, `h2`) waits until the session that queued it has exited.

The handoff path is **built**, never read from the task:
`~/.claude/comms/artifacts/fixer-handoffs/<build_name>/r<audit_round>-h<handoff_seq>.md`.
Before anything is approved or launched, every one of these must hold. Otherwise the task
goes to `routing-failed` with the reason:

| Check | Why |
|---|---|
| `task_type: pre_audit`, `source_agent == target_agent`, the agent is in `FIXER_AGENTS` (developer, sysadmin, fleet) and in the roster without `run_as_user` | an agent queues only its own fixer, and only a build agent has one |
| `build_name` matches `[A-Za-z0-9_-]{1,128}`, `audit_round` is an int 1–20, `handoff_seq` is an int 0–2, no `originating_task_id`, `requires_approval` is not true, task id is a UUID | the path and the prompt are built from these; an operator approval would skip every check here |
| Every directory from `/` down to the root is opened `O_DIRECTORY\|O_NOFOLLOW` relative to its parent and is a real directory owned by this user or root that no other user can write (not world-writable, sticky or not; group write only by a group this user is alone in); everything under the root is opened relative to that fd, with no symlink at any component; a regular file of at most 512 KiB; the inode opened (`O_NOFOLLOW`, `O_NONBLOCK`) is the one checked | `~/.claude/comms` is writable by every agent |
| Front matter (closed within 16 KiB, no YAML merge keys): `build_name`, `round`, `handoff_seq` and `agent` equal the task's | a file at the right path proves nothing about who wrote it |
| Front matter `build_task` is a live `build` task of the same `build_name` for the same agent | binds the handoff to a real build of that agent |
| Every repo in the plan's `**Repos:**` header is in the handoff's `repos:` (by `name`: `repo` or `owner-repo`, case-insensitive). The plan is found by `build_name` under `build-plans/` (top-level children, at most 2048 entries, never `archive`, `.*`, `_*` or links), never by a path the handoff names. Two plans, two `**Repos:**` lines, a plan only under a directory that is not searched, or an unreadable `build-plans/` is a refusal | a repo the build session left out would be invisible to the gate (audit R2-04) |
| `/usr/local/sbin/forge/fixer-precompact-guard.py` and every directory from `/` down to it are root-owned and not group- or world-writable | a fixer session must not compact, and without the guard it compacts silently |
| The agent's `.env` gives `SCOPED_MCP_BEARER_TOKEN`, and Anthropic credentials are usable (checked after `SCOPED_MCP_ALERT_*` is dropped; see [What a launched session's environment holds](#what-a-launched-sessions-environment-holds)) | as for every launch |

No `build-plans/` at all, no plan at `build-plans/<build>/plan.md` or `build-plans/<programme>/<build>/plan.md` (a plan nested deeper is not searched), or a plan with no `**Repos:**` line (every plan before this one), does not block. Those are the only three. The prompt
says `Repos: unverified`, and the fixer carries that into the audit request's Known Risks.

The prompt is fixed text plus validated values. It contains no `summary` and no
description:

```
Run shared-build-fixer. Task ID: <id>. Build: <build_name>. Round: <N>. Handoff: r<N>-h<k>.md. Repos: <verified|unverified>.
```

The environment gets `FORGE_LAUNCH_KIND=fixer` as well as the usual `FORGE_WORKFLOW_MODE`,
`FORGE_RUN_ID` and `FORGE_TASK_ID`. The log is
`~/.pm2/logs/fixer-<agent>-<build_name>-r<N>-h<k>.log`, mode `0600`, opened before the task is approved: a
log path that is a link, a FIFO, or under a directory other users can write is a refusal.

**What this does not stop.** Every agent except steward runs as one uid. A process with
that uid can read another agent's token, or write a queue file and a handoff directly, and
so launch a fixer of another agent on a file it wrote. It cannot point the session outside
`fixer-handoffs/`, at another build's live task, or put free text in the prompt. Agent
isolation is the fix for the rest.

## Security returns

Since v1.9.0 (build-loop-autostart-2026-12 p1). When security files an audit report it
submits a return task (`task_type: build`, `source_agent: security`) to the build agent. From
task-queue-mcp v0.19.0 that return carries `audit_outcome`: `finding_count`, `severity_max`
and `operator_hold`. `return_verdict()` (`round_gate.py` since 1.12.1) reads it, ahead of the `workflow_mode` test:

| The return | Kind | What happens |
|---|---|---|
| no `audit_outcome` (the old template) | decided as before | `operator-pickup` in `semi-auto`, `headless` in `auto` |
| `operator_hold` set | `return-hold` | approved, not started; `[INPUT NEEDED]` to the hold room |
| an `audit_round`, and host-forge/scripts `round-continuation.py --return` says halt (exit 20) | `return-hold` | as above, with the script's reason as inline code |
| an `audit_round`, and the script can't answer (any other exit, a timeout, output that isn't its JSON) | `return-hold` | `round decision unavailable` |
| no `audit_round`, and the audit it answers has none either and came from a scheduled scan (`ONE_SHOT_AUDIT_SOURCES`: obs-secret-scan, posture-snapshot) | `return` | started |
| no `audit_round`, but the audit had one, came from anyone else, or can't be found | `return-hold` | malformed |
| any field of the wrong type or out of range | `return-hold` | malformed |
| anything else | `return` | started like any headless launch: a slot, the fixed prompt, a run record |

Ted, 2026-12-17: every return starts unless security holds it or it is at the loop limit.
Since 1.12.0 (build-loop-autostart-2026-12 p3, Ted 2026-12-18) the loop limit is not a
constant here. It is one decision in host-forge/scripts (`lib/round_continuation.py`), which
`shared-build-finalize` *Loop limits* reads too: soft ceiling round 3, hard ceiling round 5.
For a return, the script holds it when the round found more than the round before it, or
when it has a Medium+ finding and the next security round would be past the soft ceiling.
The dispatcher runs it as `/usr/bin/python3 -I ~/scripts/round-continuation.py --return <id>
--queue <queue>` (an argument list, a 15 s timeout), once per return per tick: the
backpressure gate, the dispatch branch and the hold notice all read one memoised answer.
Anything it can't answer holds; a launch never comes from a failed read. That hold is
final: nothing asks the script again on a later tick, so a return held as `round decision
unavailable` waits for Ted to start it even after the script is fixed. A notice re-posted on a
later tick (the first one failed) names the rule the hold recorded (`return_hold.rule`), not a
fresh answer; for a round-continuation halt it points at the task's history note, which holds
the script's reason. The notice labels the round `audit_round`, and the script's reason counts
security rounds (a fix-verify re-baseline takes an `audit_round` number but is not one). The warning logged with
it carries the first line of the script's stderr, which names the cause. A hold is announced in `DISPATCHER_HOLD_NOTIFY_ROOM` (default `approvals`, a quiet room) with the
build, agent, task id, round, severity and reason, and Ted starts it in CloudCLI by naming the
task. A held return takes no concurrency slot. The bus records both as `task.approved` with
`launch: return` or `launch: return-hold`, and for a hold `hold_rule`
(`operator_hold`, `round_ceiling` for a round-continuation halt, `round_unavailable` when
the script couldn't answer, or `malformed`). Since 1.10.0 a hold is followed by a
`task.held` event (agent-bus 0.8.0) carrying the same return fields and no
`from_status`/`to_status`: `task.approved` records the status change, `task.held` the
decision. security's reason text is quoted in the
Matrix notice as inline code, cut to 200 characters, and kept off the bus and out of the
prompt.

The same decision runs on the routing-failed retry, so a held return in `auto` is never
launched by the generic branch.

A hold is also written to the task as `return_hold: {rule, notified, attempts?, escalated?}`.
If the notice fails to post, `notified` stays false and every tick posts it again while the
task is `approved`: nothing else announces a held return. Failures since the last delivered
post are counted in `attempts` (a delivered post resets it), and after five #alerts is told
once (`escalated`). A task whose id doesn't match `TASK_ID_RE` is posted once and never
retried. Every `return_hold` write after the approval takes task-queue-mcp's per-task lock
(`<queue>/.locks/<id>.lock`), so it can't undo a claim; the approval write itself doesn't
need it, since a claim can only follow it.

If the queue itself can't be written, `attempts` can't move either. Since 1.11.0 the hold's
age decides instead, read from the task history's dispatcher approval (vikunja#1738 R3-02(a)).
Once a notice has been failing for `HOLD_NOTIFY_ESCALATE_AFTER` ticks' worth of time (10 min),
#alerts is told. Nothing can be recorded, so it repeats about once an hour (one or two posts
an hour) until the notice goes out, the queue recovers or the task is claimed. The same path
serves crossagent holds.

## Crossagent tasks

Since v1.11.0 (build-loop-autostart-2026-12 p4). During finalize a build agent hands each
Deploy row it doesn't own to the owning agent as a task. `crossagent_verdict()` starts the
target agent on that task, ahead of the `workflow_mode` test, when **all** of these hold:

| Rule | Why |
|---|---|
| `task_type` is `deploy` or `fix` (`CROSSAGENT_TYPES`) | Ted, 2026-12-17: a `review` usually waits for a time or an event (a nightly run), so it isn't started here. It is decided as any other task: operator pickup in `semi-auto`, `headless` in `auto`, so an observe-later `review` is submitted as `semi-auto` explicitly |
| `source_agent` and the target are both in `CROSSAGENT_AGENTS` (developer, sysadmin) and differ | writer runs a nightly batch, security has its own launch kind, and fleet has had no such traffic. `source_agent` is bound to the submitter's token by task-queue-mcp |
| `build_name` matches `[A-Za-z0-9_-]{1,128}` | it is what the cap counts by |
| `workflow_mode` is `semi-auto` or `auto` | `manual-then-auto` gates its own leg, so it stays at pickup |

Anything else is decided as before: `operator-pickup` in `semi-auto`, `headless` in `auto`.

| The task | Kind | What happens |
|---|---|---|
| eligible, fewer than `DISPATCHER_CROSSAGENT_BUILD_CAP` (4) `dispatcher-crossagent` launches for its `build_name` in the last `DISPATCHER_CROSSAGENT_WINDOW_HOURS` (24) | `crossagent` | started like any headless launch: a slot, the fixed prompt, a run record with `launched_by: dispatcher-crossagent` and `build_name`, and `FORGE_LAUNCH_KIND=crossagent` |
| eligible, at or past the cap | `crossagent-hold` | approved, not started; `[INPUT NEEDED]` to the hold room; `crossagent_hold: {rule: launch_cap, notified}` on the task; `task.held` with `launch: crossagent-hold`, `hold_rule: launch_cap` |

**Only `dispatcher-crossagent` records count.** Security audits, returns, fixers, fixchecks and
sessions Ted starts are never counted (Ted, 2026-12-17): the security loop has its own limit,
by round. A `fix` task handed to the other agent during a security round does count. A
record with no `build_name` (from before 1.11.0) doesn't count; one whose start time can't be
read does. A cap of 0 or less holds every crossagent task, which is the off switch. When the
count can't be known (the launch directory can't be listed, or a record modified inside the
window can't be parsed) the task is held, with `launch cap: the launch records can't be read`.

**The cap is a loop guard, not a security boundary.** It stops two agents from starting each
other without end. A build agent writes its own `build_name`, so it could spread tasks over
several names.

A crossagent hold uses the security return's notice, re-notify and escalation path
(`HoldKind`, `post_hold()`, `renotify_holds()`); only the record field, the notice text and
which tasks are re-read differ. The same decision runs on the routing-failed retry.

## Approval notes

Since 1.11.0 every approval the dispatcher writes says what it did: `Auto-approved: <reason>;
launch: <kind>`, where kind is `headless`, `operator-pickup`, `audit`, `fixer`, `fixcheck`,
`temporal`, `return`, `return-hold`, `crossagent` or `crossagent-hold`. A routing-failed retry
writes `Routing retry succeeded; launch: <kind>`. A hold keeps `; held for Ted, not started:
<reason>` after its kind, which shared-build-review Step 0 matches. Before 1.11.0 a launched
return and one waiting for pickup both read only `Auto-approved: …`.

## Fixcheck tasks

Since v1.7.0 (fixcheck-lane-2026-12 p2). The nightly code-review sweep keeps one `fixcheck`
task per repo for developer, submitted as `code-review-sweep` with `dedupe_key`
`fixcheck:<repo>` ([task-queue-mcp](https://github.com/TadMSTR/task-queue-mcp) refuses any
other shape). Each morning the sweep writes the repo's verdict to
`~/.claude/comms/artifacts/code-review/fixcheck/results/<repo>@<ref8>.json`. The dispatcher
holds the task in `submitted` until the task's own record and that file both read READY, then approves it and launches
developer headlessly with the usual fixed prompt, whatever the task's `workflow_mode`.
Ted's decision (2026-12-15): this is a named exception to manual start, like security audits.

The task is checked again first. A task that fails goes to `routing-failed` with the reason,
never to a launch:

| Check | Why |
|---|---|
| `source_agent` is `code-review-sweep`, `target_agent` is `developer` (in the roster), task id is a UUID | only the sweep writes the verdict the launch depends on |
| top-level `dedupe_key` is `fixcheck:<repo>` or `fixcheck:<repo>:<n>` (`n` 2-99), `<repo>` matching `[a-z0-9][a-z0-9-]{0,99}`; `build_name` is `fixcheck-<repo>` | the file paths are built from `<repo>` |
| `requires_approval` is not true, `risk_level` is `low`, no `originating_task_id` | an operator approval would skip the verdict check |
| `workflow_mode` is `semi-auto` (or absent) | the session passes its task's mode to every task it submits (`FORGE_WORKFLOW_MODE`); `auto` would make those headless |

Then the wait file `fixcheck/waits/<repo>.json` and the result file are read the way the
fixer launcher reads a handoff (fd chain from `/`, no links, a regular file, capped at 256 KiB
and 1 MiB) and parsed as JSON. The task launches only when every one of these holds:

| READY condition | Why |
|---|---|
| the task's newest record from `code-review-sweep` (its last amendment by that actor, else its description) has a line `FIXCHECK-VERDICT 1 ready <ref> <digest>`, the ref is the wait's, and the digest is the sha256 of the result's fingerprints (sorted, newline-joined) | task-queue-mcp binds an amendment's actor to the caller's token, and the queue directory is `write: none` in the workspace policy, so this is the one statement of READY an agent writing `~/.claude/comms` can't forge (audit F-01). That policy is hook-enforced for file-writing tools only: an agent's shell write to the queue file is the same-uid residual below (vikunja#1193, audit R2-04) |
| the wait's `task_id` is this task | a stale task never launches on a newer wait |
| the result is `version: 1`, and its `repo`, `ref` and `task_id` are the wait's | the result is this wait's |
| `verdict` is `ready`; `gaps`, `pending_units` and `shrunk` are empty | READY closes tickets |
| every entry in `fingerprints` reads `absent` | |
| every fingerprint the **wait** registered is in the result | a registration merged after the verdict, or one a re-register dropped (vikunja#1718, R2-01), holds the task |
| `evaluated_at` is later than the wait's newest `builds[].at` (both timezone-aware) | the verdict saw every registration |
| the result and each entry hold only the fields `code-review-ledger.py` writes | no other field reaches the session through a file the dispatcher passed |

Anything else (no result yet, PENDING, PRESENT, GAP, a missing or unreadable file) leaves the
task `submitted` and launches nothing. It is never dead-lettered for a verdict-file problem:
the morning ingest reports those. The hold is logged at info level when its reason changes,
and at debug level otherwise, as are the tick's other lines about a fixcheck; the last reason per task is kept in
`~/.claude/comms/artifacts/task-launches/fixcheck-holds/<task id>.txt`. A READY fixcheck
still waits for a slot and an auth outage like any launch. Its run record says
`launched_by: dispatcher-fixcheck`, and the approval note names the ref and the result file.

**Starting one by hand.** Ted can still start a held fixcheck: an operator
`set_task_status` to `approved` leaves it in operator pickup, as for any task.

**What this does not stop.** Every agent can write the wait and result files: the workspace
policy opens `~/.claude/comms` to all of them. That alone no longer starts anything, because
the launch also needs the verdict line on the task, and the launched session is told to take
its evidence from the task's text and treat the files as data. A process that bypasses
task-queue-mcp (one with the dispatcher's uid writing the queue directory, or holding the
sweep's token) can still start a developer session that reads them (vikunja#1193). It
cannot choose the prompt, the agent or the paths. If the ledger's line format and this copy
ever drift, every fixcheck holds, and the ledger posts a READY still held the next morning to
#security.

## Events

The dispatcher reports the statuses it writes to the queue YAML itself, through
`agent_bus_client`, each with `from_status` / `to_status`:

| Event | When |
|---|---|
| `task.approved` | `approve_and_write`, the one place it writes `approved` |
| `task.pending-approval` | `request_approval` (was mislabelled `task.dispatched` before v1.5.0) |
| `task.routing-failed` | a routing attempt failed and will be retried |
| `task.failed`, then `task.dead-lettered` | retries exhausted, or the task raised while being routed (not retried); the task moves to `dead-letters/`, never over an earlier dead letter of the same name (`<stem>.<n>.yml` instead) |
| `task.completed` | a `notify` task found in `submitted` or `routing-failed` is closed |
| `task.workflow-started` | a Temporal workflow was started (was `task.workflow_started`, vikunja#553) |
| `run.started` / `run.ended` | a run record was written / closed |

Transitions that go through task-queue-mcp's HTTP API (the stuck-run sweep) are reported
by task-queue-mcp, not here; reporting them twice would double-count.

## Backpressure

| Variable | Default | Purpose |
|---|---|---|
| `DISPATCHER_MAX_CONCURRENT_RUNS` | `4` | Live sessions across all agents |
| `DISPATCHER_MAX_RUNS_PER_AGENT` | `1` | Live sessions for one agent |
| `DISPATCHER_MAX_RUN_SECONDS` | `21600` | After this a live run is reported once to #alerts; it keeps its slot |
| `DISPATCHER_INTERACTIVE_IDLE_GRACE_SECONDS` | `600` | How long an idle [interactive session](#interactive-run-records-1150) keeps its slot; non-positive: idle never counts, busy still does |

Non-positive means unlimited for the two caps, and no alert for `DISPATCHER_MAX_RUN_SECONDS`.

| Variable | Default | Purpose |
|---|---|---|
| `DISPATCHER_HOLD_NOTIFY_ROOM` | `approvals` | Where a held return or crossagent task is announced; a room name, or the default |
| `DISPATCHER_CROSSAGENT_BUILD_CAP` | `4` | Crossagent launches per `build_name` in the window before the next is held; 0 or less holds every one |
| `DISPATCHER_CROSSAGENT_WINDOW_HOURS` | `24` | The cap's window; less than 1 is read as 1 |

A task that cannot get a slot **stays `submitted`** and is re-read from scratch next tick.
There is deliberately no "queued" or "throttled" status: a status is a vocabulary shared
with task-queue-mcp and the CloudCLI plugin's parity gate, and adding one on a single side
is the drift class this dispatcher's vocabulary tests exist to catch.

`DISPATCHER_MAX_RUN_SECONDS` is an alert threshold (1.15.0). A run still alive past it keeps
its slot, and #alerts is told once (agent, task, pid, age; `overrun_alerted` in the record).
A send Matrix doesn't confirm takes the mark off, so the next tick tries again.
Before 1.15.0 it released the slot, and that let a second session of the same agent launch
beside one still working. It never ends the session or touches the task: sweeping the task of
an agent that is demonstrably still working would fabricate a failure, and would strand the
work as well, because `completed` is only reachable from `in-progress`.

## Install

```bash
pip install -e .          # runtime
pip install -e ".[dev]"   # plus ruff and coverage
pip install -e ".[bus]"   # plus the agent-bus event-log client (optional)
```

### Deploy on forge

forge deploys it with `forge-deploy task-dispatcher` (the `venv-uv` adapter, since v1.13.0). Each
deploy builds `/opt/venvs/task-dispatcher/releases/<sha>` from `uv.lock` (`uv sync --frozen
--no-build --extra bus`, then this project's wheel) and moves the `current` symlink to it. Cron
runs `/opt/venvs/task-dispatcher/current/bin/task-dispatcher` every two minutes, so there is no
process to restart: the next tick runs the new release.

The console script's shebang names `releases/<sha>/bin/python`, not `current/`, so a launch and
every agent session it wraps keep running from the release they started on, across a later
deploy. The flat pip venv at `/opt/venvs/task-dispatcher/{bin,lib}`, from before v1.13.0, stays
in place as the rollback path: pointing the crontab line back at `bin/task-dispatcher` undoes
the cutover.

The `bus` extra is agent-bus's release wheel. Its URL carries the wheel's sha256 (`#sha256=`),
so `pip install -e ".[bus]"` refuses any other bytes, and `uv.lock` records the same hash. To
move it to a newer agent-bus, see the comment above `bus` in `pyproject.toml`.

## Run

```bash
task-dispatcher              # one pass over the queue
task-dispatcher --version    # what is installed
task-dispatcher --slots      # every live run, and each roster agent's slot answer
```

`--slots` is read-only: it writes, closes and prunes nothing, launches nothing, and makes no
API or Matrix call, so it is safe beside a running tick. Record fields are same-uid-written, so
its output is printable ASCII only (anything else prints as `?`).

`--version` answers without reading the agent roster, so it stays usable as a deploy
drift-check on a host that is not yet fully configured. Everything else requires a valid
roster and fails loudly without one — see below.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `AGENT_LAUNCH_POLICY` | `~/scripts/agent-launch.yml` | The agent roster |
| `SCOPED_MCP_BEARER_TOKEN` | — | Resolved per-agent at launch; never stored here |
| `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` | — | Checked for usability before launching |
| `TASK_QUEUE_MCP_REF` | `main` | Test-only: the ref the queue-vocabulary check compares against |
| `AGENT_BUS_REF` | `main` | Test-only: the ref the bus-vocabulary check compares against |
| `TASK_QUEUE_API` | `http://127.0.0.1:8485` | task-queue-mcp's control API, used for the sweep |
| `TASK_QUEUE_API_SECRET` | — | Read from `~/.secrets/task-queue-mcp.env` or `forge.env` if unset |

See [Backpressure](#backpressure) for the three concurrency variables.

### What a launched session's environment holds

A direct (non-run-as) launch — headless, security-audit or fixer — gets the dispatcher's
own `os.environ` with the agent's whole `.env` layered over it. Since 1.6.2,
`scrub_child_env()` (`cli.py`) then drops every key starting with an entry of
`CHILD_ENV_DROP_PREFIXES`, currently just `SCOPED_MCP_ALERT_`, from both sources, after
the merge and **before** the bearer-token check, so the environment that is checked is the
environment that is spawned.

Why: every agent `.env` holds scoped-mcp's ops-alert sink config, and a session never
needs it — it reaches the scoped-mcp servers over HTTP, and those servers source the
`.env` themselves. Passed through, any test suite a session ran that reads those variables
posted real ntfy/Matrix alerts. The entries are prefixes, not exact names, so a new alert
sink variable is dropped without a change here. The CloudCLI task-queue plugin's Start
applies the same list (its `launch-guards.ts`); the two must match, and no test compares
them.

The run-as path is **not** covered. `sudo` resets the dispatcher's own environment, but
the run-as launcher may source the agent's `.env` itself, so a scrub for that path belongs
in the launcher.

## The agent roster

`agent-launch.yml` maps each agent to a project directory and, optionally, to a user and
launcher it must be started through. It is **not** shipped by this package. It lives at
`~/scripts/agent-launch.yml` because a second consumer — the CloudCLI task-queue plugin —
hardcodes that path, and two copies of one roster is a bug this project has already had.

`tests/fixtures/agent-launch.yml` is a fixture. It is not the live roster and editing it
changes nothing about how any agent launches.

## Three invariants worth knowing before changing anything

**A missing or malformed roster is a hard error.** It must never degrade to an empty
mapping. An empty roster silently drops `run_as_user` for every agent, which means an
agent that is supposed to run under its own identity instead runs as the calling user —
a session that looks correct in every log while holding none of the right credentials.
Failing the tick loudly is strictly better.

**An agent with `run_as_user` set is launched only through its `launcher`.** The
dispatcher must never read that agent's environment file itself; the launcher runs as
that user and is the only thing that can. `sudo` independently pins both the user and the
launcher path, so the roster selects from what is already permitted and cannot widen it.

**A stuck task is only ever closed through the operator route.** The sweep posts to
`/tasks/{id}/update` with `on_behalf_of`, which records `actor: operator` alongside the
agent's name. This dispatcher holds `atomic_write()` and could set `status: failed`
itself in one line — and that is exactly the dishonest close the route was built to
replace, because in history it is indistinguishable from the agent having quietly closed
its own work. Without the shared secret the sweep does nothing at all.

**A session that halted for Ted is not swept** (since 1.11.0). An unattended session that needs
Ted ends its turn on a `## Halted for Ted — <YYYY-MM-DDTHH:MM:SSZ>` section (an em dash, and
an ISO timestamp with the `T`) and leaves its task `in-progress` for his answer. `claude -p`
writes only that final message to the run's log, so when the last 64 KB of the log (a regular
file in the launch directory) has that heading at the start of a line, the sweep leaves the
task alone. The log is a same-uid file: a forged heading can only keep a task `in-progress`,
never close one. Crossagent, return and headless launches log to the launch directory.
Since 1.12.0 a fixer run counts too (vikunja#1748): it logs to
`~/.pm2/logs/fixer-<agent>-<build>-r<N>-h<k>.log`, and the sweep rebuilds that path from the
fixer's `pre_audit` task (the launcher's own checks), never from the run record, and reads it
only when the record names that same file. Audit runs are not covered: security never halts
for Ted.

## Tests

Two harnesses, deliberately. Most tests are pytest; six predate it or need their own
process, and remain standalone scripts with their own `check()` harness, each exiting
non-zero on failure.

```bash
pytest                                          # the unit suite — 293 tests

python tests/test_agent_launch_policy.py        # loader + validator + shared corpus
python tests/test_dispatcher_headless_chain.py  # launch decisions, nothing spawned
python tests/test_version_no_roster.py          # --version without a roster
python tests/test_task_queue_vocabulary.py      # parity with task-queue-mcp (needs network)
python tests/test_bus_vocabulary.py             # parity with agent-bus (needs network)
python tests/test_bus_emitter_live.py           # the bus emitter is real (needs [bus])
```

The six are not pytest tests and are excluded from collection (`conftest.py`'s
`collect_ignore`). Each redirects `$HOME` and imports the dispatcher at module scope with a
setup specific to what it pins, so importing them under pytest would run their checks at
collection time against a `$HOME` they did not set up. They keep one CI step each, which is
also what keeps a failure attributable to a single file.

`tests/test_ci_wiring.py` is what holds that split together: it asserts every
`tests/test_*.py` is either collected by pytest or named in `collect_ignore` **and** run by
its own named CI job. Without it, moving a file into `collect_ignore` is a one-line way to
stop running it while every check stays green.

### The three parity gates

| Gate | Upstream | What drifts without it |
|---|---|---|
| `test_task_queue_vocabulary.py` | task-queue-mcp `main` | Statuses, task types, workflow modes, the fixer and fixcheck bounds (`FIXCHECK_SOURCE`, `FIXCHECK_TARGET`, `FIXCHECK_REPO_PATTERN`, `FIXCHECK_KEY_SEQ_MAX`, `FIXCHECK_WORKFLOW_MODE`), the `audit_outcome` vocabulary (`AUDIT_OUTCOME_SOURCE`, `AUDIT_OUTCOME_SEVERITIES`, `OPERATOR_HOLD_MAX`, `FINDING_COUNT_MAX`) — and the `dead-letters`/`archive` directory names, where this dispatcher is the writer and the MCP is the reader |
| `test_bus_vocabulary.py` | agent-bus `main` | Event types. `task.workflow_started` was emitted here for months while undeclared upstream; under `AGENT_BUS_STRICT_VOCAB=enforce` that is now a rejection, not a warning |
| `tests/fixtures/launch-policy-corpus.json` | consumed by the CloudCLI plugin from **this** repo's `main` | The two independent launch-policy validators. They have already disagreed once — Python called `.resolve()` on the project root while the TypeScript side did a plain join, and on forge that made the dispatcher module fail to import on every tick |

None of them has a "no network, skip" path, on purpose. A check that quietly passes when
it could not read the upstream is indistinguishable from one that verified something. The
same applies to the secret-scan probe (`tests/check_gitleaks_gate.py`) and the bus-emitter
gate.

Each of the first two lives in its own CI job. They read different upstreams, and sharing
a job would mean an agent-bus change and a task-queue-mcp change produce the same red —
with the first failure preventing the second from running at all.

The corpus compares **resolved values**, not just accept/reject verdicts. The `.resolve()`
divergence changed what a spawn's `cwd` would be long before it changed any verdict, so a
verdict-only comparison would have reported the two implementations in agreement
throughout.

### Coverage

CI enforces a floor of 96%, set as `fail_under` in `pyproject.toml` (with the measurement
and its date above it), which `coverage report` reads. CI's coverage job (the pytest suite
plus the three standalone scripts, combined) measured 96.16% on 2026-12-31. A local run can
differ by a few tenths; the CI number is the one the floor is set from. The floor is a ratchet, not a target: raise it when the measured value rises,
never lower it to make a commit go green.

```bash
coverage run -p -m pytest -q
for t in tests/test_agent_launch_policy.py \
         tests/test_dispatcher_headless_chain.py \
         tests/test_version_no_roster.py; do
  coverage run -p --source=task_dispatcher "$t" > /dev/null
done
coverage combine && coverage report
```

**Both passes are required.** `pytest` alone measures 93.28%; the standalone scripts carry
the remaining ~3 points. Collapsing this to a single `pytest --cov` invocation drops the number
below the floor and fails for a reason that looks like a regression but is not one.

The three test files not listed above are excluded from measurement because this job does
not provide what they need (the network, the `bus` extra), and none of
them contributes coverage anyway — each runs the dispatcher in a subprocess or not at all.

## License

MIT — see [LICENSE](LICENSE).
