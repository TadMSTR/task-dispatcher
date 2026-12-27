#!/usr/bin/env python3
"""
task-dispatcher.py — Agent orchestration task queue dispatcher
Runs every 2 minutes via PM2 cron.

Logic:
  1. Process submitted tasks: route to agent, auto-approve or set pending-approval
     - Exponential backoff retry on routing failures (default 3 retries: 5m, 10m, 20m)
  2. Archive terminal tasks past ttl_days
  3. Log all transitions to stdout, which cron redirects to
     ~/.pm2/logs/task-dispatcher-out.log
"""

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import httpx
import yaml

from task_dispatcher import round_gate, run_wrap
from task_dispatcher.round_gate import (
    _MALFORMED,
    _ROUND_UNAVAILABLE,
    AUDIT_OUTCOME_SEVERITIES,
    AUDIT_OUTCOME_SOURCE,
    FINDING_COUNT_MAX,
    FIXER_AUDIT_ROUND_MAX,
    TASK_ID_RE,
    _shown,
)
from task_dispatcher.run_wrap import pid_start_ticks

# agent-bus client — write path for code that cannot call MCP directly. Optional:
# installed via the `bus` extra (pip install task-dispatcher[bus]). When it is not
# installed, event logging degrades to a no-op rather than failing the tick.
try:
    from agent_bus_client import log_event as _bus_client
except ImportError:
    _bus_client = None  # no-op if client missing (safe degradation)


def bus_log(event_type: str, **kw):
    """Emit one bus event. Never raises: an event is a report, not part of the decision.

    WHY A GUARD (security audit 2026-10-16 F-05; CodeRabbit CR-01 on #7). Since v1.5.0
    several emits sit between a state write and the work that follows it:
    - `task.approved` is right after the `approved` write and before the launch;
    - `run.ended` is inside reap_runs, before sweep_dead_runs;
    - `task.dead-lettered` comes before the Matrix alert.
    agent_bus_client.log_event raises on a full disk, a permissions slip, or under
    AGENT_BUS_STRICT_VOCAB=enforce. Unguarded, a raise would leave an approved task that
    never launches, a dead run that is never swept, or a dead letter nobody is told about.
    Every other producer in this build swallows its own emit failures; this one now does
    too. The failure is logged at error, so it is not silent.

    Identification of the real client (tests/test_bus_emitter_live.py) reads
    `_bus_client`, the function this wraps, not this wrapper's `__module__`.
    """
    if _bus_client is None:
        return None
    try:
        return _bus_client(event_type, **kw)
    except Exception as exc:
        log.error("bus event %s not written: %s: %s", event_type, type(exc).__name__, exc)
        return None


def bus_metadata(
    task: dict,
    run_id: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    extra: dict | None = None,
) -> dict:
    """Correlation fields for a bus event, derived from the task it is about.

    WHY THIS EXISTS (plan Phase 5.2). Every bus_log() call passed `artifact_path` and
    no `metadata`, so joining a bus event back to its task meant string-parsing a
    filename — while the `publish_nats()` call on the adjacent line was already sending
    a structured `{"task_id": ...}`. Two emitters, one event, and only the one nobody
    consumed carried the id.

    One function rather than seven inline dicts: seven copies of a field list is seven
    places for one of them to quietly stop including `run_id`, which is the shape of
    drift this whole build plan is about.

    `run_id` is an argument rather than a task field because a task does not have one —
    a RUN does. Only the sweep path holds a run record at the point it logs; everywhere
    else it is legitimately absent, and absent is honest.

    Keys with no value are omitted rather than emitted as null, so a consumer can tell
    "this event has no run" from "this event's run id failed to resolve".

    `from_status` / `to_status` are passed at every site that writes a status (operator-
    panel part 3). task-queue-mcp's events carry the same two keys, and the coverage check
    matches every queue history entry to an event by `(task_id, to_status)`, whichever
    component wrote it. `build_name` / `audit_round` are task fields since task-queue-mcp
    v0.14.0, carried so a build's timeline can join dispatcher events too.

    `extra` adds fields for one site, after these and never replacing one of them
    (return_metadata(), build-loop-autostart-2026-12 p1).
    """
    fields = {
        "task_id": task.get("id"),
        "run_id": run_id,
        "from_status": from_status,
        "to_status": to_status,
        "workflow_mode": task.get("workflow_mode"),
        "risk_level": task.get("risk_level"),
        "build_name": task.get("build_name"),
        "audit_round": task.get("audit_round"),
        "handoff_seq": task.get("handoff_seq"),
    }
    out = {k: v for k, v in fields.items() if v is not None}
    for k, v in (extra or {}).items():
        out.setdefault(k, v)
    return out


# --- Config ---
TASK_QUEUE_DIR = Path.home() / ".claude" / "task-queue"
ARCHIVE_DIR = TASK_QUEUE_DIR / "archive"
DEAD_LETTER_DIR = TASK_QUEUE_DIR / "dead-letters"
MANIFEST_DIR = Path.home() / ".claude" / "manifests"
MATRIX_MCP_URL = "http://127.0.0.1:8487/mcp"

# TASK_ID_RE lives in round_gate.py (it reaches round-continuation.py's argv); imported above.

RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
RETRY_BASE_SECONDS = 300  # 5 min base; backoff: 5m, 10m, 20m

# --- Task queue vocabulary (vikunja#324) -----------------------------------
# These four sets MUST stay identical to task-queue-mcp's src/tools/queue.py.
#
# This dispatcher is a fourth writer to the same queue and shares no validation code
# with the MCP that owns it, so the two spellings can drift apart silently — and have.
# task-queue-headless-chain-2026-08 added two more values that both sides must agree on
# (`notify` being self-terminal, `manual-then-auto`), which is what finally justified
# pinning them down here instead of scattering the literals through the branches below.
#
# scripts/tests/test_task_queue_vocabulary.py asserts these are equal to the MCP's, read
# from the source of truth rather than from a second copy. It fails on a mismatch AND on
# being unable to read the upstream — a vocabulary check that quietly skips is
# indistinguishable from one that passes, which is the failure mode that produced #324.
VALID_STATUSES = {
    "submitted",
    "approved",
    "pending-approval",
    "in-progress",
    "parked",
    "routing-failed",
    "completed",
    "failed",
    "cancelled",
}
VALID_TASK_TYPES = {
    "build",
    "deploy",
    "fix",
    "research",
    "review",
    "audit",
    "notify",
    "docs",
    "ticket_audit",
    "ticket_audit_complete",
    "pre_audit",
    "fixcheck",
}
VALID_WORKFLOW_MODES = {"semi-auto", "auto", "manual-then-auto"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}

# Types this dispatcher must never launch a session for. `notify` carries a result, not
# work: task-queue-mcp writes it straight to `completed`, so it should never reach here
# as `submitted` at all. The branch below is defence in depth for a queue file written by
# something other than the MCP — see #324 for why that is not hypothetical.
SELF_TERMINAL_TASK_TYPES = {"notify"}

# `workflow` is NOT in VALID_TASK_TYPES and never has been: Temporal workflow tasks are
# written to the queue directly by temporal-workflow-start.sh, bypassing submit_task. The
# branch that handles them predates the MCP's validation. Recorded here so the unknown-type
# guard below does not dead-letter every workflow task the first time it runs.
DISPATCHER_ONLY_TASK_TYPES = {"workflow"}

# Backwards-compatible alias. The dispatcher spelled this TERMINAL_STATES for its whole
# life; the MCP spells it TERMINAL_STATUSES. Same set, and now provably so.
TERMINAL_STATES = TERMINAL_STATUSES

TEMPORAL_START_SCRIPT = Path.home() / "scripts" / "temporal-workflow-start.sh"

# --- Agent launch policy (build task-queue-plugin-repair-2026-08, vikunja#523) ---
#
# AGENT_PROJECT_DIRS and AGENT_RUN_AS used to be two literal dicts here. The CloudCLI
# task-queue plugin carried a THIRD literal — its own `AGENT_PROJECTS`, which never
# gained a steward entry, so its Start button could not launch steward at all. Three
# rosters of one fact, and the drift between them is #523.
#
# They are now one file, scripts/agent-launch.yml, read by this dispatcher and by the
# plugin. Editing the roster means editing that file; do not reintroduce a literal here.
#
# WHAT THE OLD COMMENT GOT RIGHT AND THIS MUST KEEP. The literals existed so that no
# user-supplied value could reach subprocess.Popen. Loading from a file does not by
# itself preserve that, so validate_launch_policy() below re-establishes it: every field
# is checked against a closed set (name shape, project_dir under ~/.claude/projects,
# run_as_user shape, launcher under /usr/local/sbin/forge) and the WHOLE file is
# rejected on any violation. Nothing derived from task content ever enters this table.
#
# A missing or malformed file raises. It must NOT degrade to {} — an empty roster makes
# run_as_user absent for every agent, which is exactly how steward gets launched as ted:
# a session that looks like steward in every log and holds none of its credentials
# (vikunja#404). Failing the tick loudly is strictly better than that.
#
# THE INVARIANT. An agent with run_as_user set must be launched only via its launcher.
# load_agent_env() must never be called for such an agent: the launcher runs as that user
# and is the only thing that can read its environment file. Reading it from this process
# would raise PermissionError and take down the whole dispatcher tick, not merely return
# an empty dict. (vikunja#404.)
#
# Resolved from $HOME, NOT from this file's own directory. The roster is shared with the
# CloudCLI task-queue plugin, which hardcodes ~/scripts/agent-launch.yml (launch-policy.ts).
# This package deploys to a venv outside ~/scripts, so resolving from __file__ would look
# beside cli.py, find nothing, and hard-fail every tick — while the plugin kept reading the
# real roster. Two consumers, one path, agreeing by construction. Do not reintroduce a
# __file__-relative default. AGENT_LAUNCH_POLICY overrides it (tests set it, and the
# crontab sets it explicitly so the resolution is visible at the call site rather than
# implied). tests/fixtures/agent-launch.yml is a FIXTURE COPY, never the live roster.
LAUNCH_POLICY_PATH = Path(
    os.environ.get("AGENT_LAUNCH_POLICY") or (Path.home() / "scripts" / "agent-launch.yml")
)

# Closed sets. These are the constants that used to be the dict literals: a policy file
# cannot introduce a user, a launcher directory, or a project root outside them.
_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# task-queue-mcp's build_name pattern. Used with fullmatch everywhere.
_BUILD_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_RUN_AS_USER_RE = re.compile(r"^agent-[a-z0-9-]{1,30}$")
_LAUNCHER_DIR = "/usr/local/sbin/forge/"
_PROJECT_ROOT = Path.home() / ".claude" / "projects"


class LaunchPolicyError(Exception):
    """Raised when agent-launch.yml is missing, unparseable, or fails validation."""


def validate_launch_policy(raw: object, project_root: Path | None = None) -> dict:
    """Validate a parsed agent-launch.yml and return {agent: {...}}.

    Rejects the whole document on any violation. A partially-honoured roster would
    silently launch some agent the wrong way, which is the failure this guards.

    project_root is injectable so tests need not own ~/.claude/projects.
    """
    # NO .resolve() here, deliberately — see the matching comment in the plugin's
    # validateLaunchPolicy(). This used to be `.resolve()`, which follows symlinks, while
    # the TypeScript side computes its root with a plain path join. Neither side resolves
    # the CANDIDATE project_dir (it may legitimately not exist yet), so resolving only the
    # root makes the two halves of the comparison incommensurable the moment anything in
    # the path becomes a symlink — and `~/.claude/manifests` on this host already is one,
    # so that is not hypothetical.
    #
    # The effect was not a rejected entry. LAUNCH_POLICY = load_launch_policy() runs at
    # import, so a symlinked ~/.claude/projects made THIS MODULE fail to import — every
    # tick, for every agent. Fail-closed, but a total dispatcher outage.
    #
    # Found by the security audit of task-queue-plugin-repair-2026-08 (Low, dormant:
    # nothing on that path is a symlink today). Both sides now compute the root the same
    # way, and test_agent_launch_policy.py pins it with a symlinked-root fixture.
    root = Path(os.path.normpath(str(project_root or _PROJECT_ROOT)))
    if not isinstance(raw, dict) or not raw:
        raise LaunchPolicyError(f"{LAUNCH_POLICY_PATH}: expected a non-empty mapping of agents")

    policy: dict[str, dict] = {}
    for agent, entry in raw.items():
        if not isinstance(agent, str) or not _AGENT_NAME_RE.match(agent):
            raise LaunchPolicyError(f"{LAUNCH_POLICY_PATH}: invalid agent name {agent!r}")
        if not isinstance(entry, dict):
            raise LaunchPolicyError(f"{LAUNCH_POLICY_PATH}: {agent}: expected a mapping")

        unknown = set(entry) - {"project_dir", "run_as_user", "launcher"}
        if unknown:
            raise LaunchPolicyError(
                f"{LAUNCH_POLICY_PATH}: {agent}: unknown key(s) {sorted(unknown)}"
            )

        project_dir = entry.get("project_dir")
        if not isinstance(project_dir, str) or not project_dir:
            raise LaunchPolicyError(f"{LAUNCH_POLICY_PATH}: {agent}: project_dir is required")
        resolved = Path(project_dir).expanduser()
        if not resolved.is_absolute():
            raise LaunchPolicyError(
                f"{LAUNCH_POLICY_PATH}: {agent}: project_dir must be absolute: {project_dir}"
            )
        # Normalise `..` before the containment check; do not resolve symlinks, which
        # would depend on the dir existing (it may legitimately not, and the caller
        # reports that as a routing failure with a better message than this would).
        normalised = Path(os.path.normpath(str(resolved)))
        if root != normalised and root not in normalised.parents:
            raise LaunchPolicyError(
                f"{LAUNCH_POLICY_PATH}: {agent}: project_dir must be under {root}: {project_dir}"
            )

        run_as_user = entry.get("run_as_user")
        launcher = entry.get("launcher")
        if (run_as_user is None) != (launcher is None):
            raise LaunchPolicyError(
                f"{LAUNCH_POLICY_PATH}: {agent}: run_as_user and launcher must be given together"
            )
        if run_as_user is not None:
            if not isinstance(run_as_user, str) or not _RUN_AS_USER_RE.match(run_as_user):
                raise LaunchPolicyError(
                    f"{LAUNCH_POLICY_PATH}: {agent}: invalid run_as_user {run_as_user!r}"
                )
            if not isinstance(launcher, str) or not launcher.startswith(_LAUNCHER_DIR):
                raise LaunchPolicyError(
                    f"{LAUNCH_POLICY_PATH}: {agent}: launcher must be under "
                    f"{_LAUNCHER_DIR}: {launcher!r}"
                )
            # No `..` escape out of the launcher dir.
            if os.path.normpath(launcher) != launcher:
                raise LaunchPolicyError(
                    f"{LAUNCH_POLICY_PATH}: {agent}: launcher must be a normalised "
                    f"path: {launcher!r}"
                )

        policy[agent] = {
            "project_dir": normalised,
            "run_as_user": run_as_user,
            "launcher": launcher,
        }
    return policy


def load_launch_policy(path: Path | None = None) -> dict:
    """Read and validate agent-launch.yml. Raises LaunchPolicyError; never returns {}."""
    p = path or LAUNCH_POLICY_PATH
    try:
        text = p.read_text()
    except OSError as e:
        raise LaunchPolicyError(f"cannot read launch policy {p}: {e}") from e
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise LaunchPolicyError(f"cannot parse launch policy {p}: {e}") from e
    return validate_launch_policy(raw)


LAUNCH_POLICY = load_launch_policy()

# Kept as names so the rest of the file — and anything importing this module — reads the
# same as it did before the extraction. Both are now views of one source.
AGENT_PROJECT_DIRS = {a: e["project_dir"] for a, e in LAUNCH_POLICY.items()}
AGENT_RUN_AS = {
    a: (e["run_as_user"], e["launcher"])
    for a, e in LAUNCH_POLICY.items()
    if e["run_as_user"] is not None
}

# --- Logging ---
# ONE handler. There were two — a FileHandler on ~/.claude/task-queue/dispatcher.log and
# this StreamHandler — and cron already redirects stdout to
# ~/.pm2/logs/task-dispatcher-out.log. That produced two 20.6 MB files with byte-identical
# tails, neither rotating, both still growing.
#
# The StreamHandler is the one kept, so cron's redirect is the single sink. That puts the
# file under ~/.pm2/logs/ where the logrotate config from vikunja#552 bounds it; a file at
# the old path would be outside anything that rotates. Checked before removing: nothing
# outside this module reads dispatcher.log at runtime — a grep across ~/repos, ~/scripts,
# ~/.claude/skills and ~/.claude/manifests returns only documentation references.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(
    logging.WARNING
)  # keep matrix_notify()'s own per-request lines out of the dispatcher log


# --- Atomic YAML write ---
def atomic_write(path: Path, data: dict) -> None:
    """Write YAML to a tmp file then mv into place to prevent race conditions."""
    tmp = path.with_suffix(".tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        tmp.rename(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def load_yaml(path: Path) -> dict:
    with open(path) as f:
        return yaml.safe_load(f) or {}


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


# --- History append ---
def append_history(task: dict, status: str, actor: str, note: str = "") -> None:
    entry = {"timestamp": now_iso(), "status": status, "actor": actor}
    if note:
        entry["note"] = note
    task.setdefault("history", []).append(entry)


# --- Retry eligibility check ---
def is_eligible(task: dict) -> bool:
    """Return True if the task is eligible for routing (retry window has passed)."""
    next_retry = task.get("retry_policy", {}).get("next_retry_at")
    if next_retry is None:
        return True
    return datetime.now(UTC) >= datetime.fromisoformat(next_retry)


# --- Routing failure handler with exponential backoff ---
def handle_routing_failure(path: Path, task: dict, reason: str) -> None:
    """Handle a task routing failure with exponential backoff retry.

    Between retries the task sits in "routing-failed" status so it does NOT
    re-enter the submitted → approval pipeline on each attempt.  A separate
    process_routing_failed() pass picks up eligible tasks and retries routing
    directly, running approval_decision() again first. Not every task parked here was
    approved: a refused `pre_audit` never is (its retry goes back through launch_fixer), and
    a submitted task find_agent could not route was parked before the approval decision ran.
    A task that raised while being routed is not parked here at all: quarantine_queue_file
    takes it.

    On exhaustion the task is dead-lettered and moved out of the active queue.
    Failure behavior is documented explicitly so operators understand the outcome:
      - retry 1-3: status=routing-failed, next_retry_at set (exponential backoff)
      - after 3 retries: status=failed → dead-lettered to dead-letters/
      - Matrix #alerts notification on dead-letter
    """
    policy = task.setdefault("retry_policy", {})
    retry_count = policy.get("retry_count", 0)
    max_retries = policy.get("max_retries", 3)
    from_status = task.get("status")

    policy["last_failure_reason"] = reason
    append_history(task, "routing-failed", "dispatcher", reason)

    if retry_count < max_retries:
        backoff_seconds = RETRY_BASE_SECONDS * (2**retry_count)
        policy["retry_count"] = retry_count + 1
        policy["next_retry_at"] = (
            datetime.now(UTC) + timedelta(seconds=backoff_seconds)
        ).isoformat()
        # FIX(TQMCP-1/MDISP-1): park in "routing-failed" not "submitted".
        # Previously reset to "submitted" caused the task to re-run the full
        # approval pipeline (submitted→approved→routing-failed) on every retry,
        # firing spurious NATS tasks.approved events.  process_routing_failed()
        # now handles retry routing directly: it skips the `submitted` pipeline and
        # its events, but runs approval_decision() again.
        task["status"] = "routing-failed"
        atomic_write(path, task)
        bus_log(
            "task.routing-failed",
            source="dispatcher",
            summary=f"Routing failed (retry {retry_count + 1}/{max_retries}): {reason}",
            target=task.get("target_agent"),
            artifact_path=str(path),
            metadata=bus_metadata(task, from_status=from_status, to_status="routing-failed"),
        )
        log.info(
            f"{path.name}: routing failed ({reason}); "
            f"retry {retry_count + 1}/{max_retries} in {backoff_seconds // 60}m"
        )
    else:
        task["status"] = "failed"
        bus_log(
            "task.failed",
            source="dispatcher",
            summary=f"Task failed (exhausted {max_retries} retries): {reason}",
            target=task.get("target_agent"),
            artifact_path=str(path),
            metadata=bus_metadata(task, from_status=from_status, to_status="failed"),
        )
        log.warning(f"{path.name}: exhausted {max_retries} retries: {reason}")
        move_to_dead_letter(path, task, reason)


# --- Matrix notification (via matrix-mcp HTTP endpoint) ---
# MDISP-2: matrix-mcp's streamable-HTTP endpoint requires a completed MCP
# handshake (initialize -> capture the Mcp-Session-Id response header -> pass
# it on the follow-up tools/call) and rejects requests without it (406 with no
# Accept header, 400 "Missing session ID" without the session header). The
# dispatcher runs as a PM2 cron job, not a launched agent session, so it has no
# scoped-mcp bearer identity to route through scoped-mcp's gateway with — this
# talks to matrix-mcp's own unauthenticated localhost endpoint directly instead,
# same as the original code did (just completing the handshake this time).
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _parse_mcp_response(resp: httpx.Response, expected_id: int) -> dict:
    """Extract the JSON-RPC payload matching expected_id from an SSE- or JSON-formatted body.

    Scans every `data:` line rather than just the first (SECURITY[fixed]: F-2 from
    dispatcher-auth-and-notify-2026-07 audit) — if matrix-mcp's streamable-HTTP
    transport ever emits an intermediate event (e.g. notifications/progress) ahead
    of the terminal JSON-RPC response, taking the first line would treat that
    intermediate event as the answer instead of the actual result.
    """
    candidates = []
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            candidate = json.loads(line[len("data:") :].strip())
            if candidate.get("id") == expected_id:
                return candidate
            candidates.append(candidate)
    if candidates:
        return candidates[-1]
    return resp.json()


def matrix_notify(room: str, title: str, body: str) -> bool:
    """Post a notification to a named Matrix room via matrix-mcp, verifying delivery.

    True only when the send was confirmed. Never raises; most callers ignore the result."""
    try:
        with httpx.Client(timeout=10) as client:
            init_resp = client.post(
                MATRIX_MCP_URL,
                headers=_MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "task-dispatcher", "version": "1.0"},
                    },
                    "id": 1,
                },
            )
            session_id = init_resp.headers.get("mcp-session-id")
            init_body = _parse_mcp_response(init_resp, expected_id=1)
            if init_resp.status_code // 100 != 2 or init_body.get("error") or not session_id:
                log.warning(
                    f"matrix_notify: init handshake failed for #{room} "
                    f"(status={init_resp.status_code}, body={init_body})"
                )
                return False

            call_headers = {**_MCP_HEADERS, "mcp-session-id": session_id}
            call_resp = client.post(
                MATRIX_MCP_URL,
                headers=call_headers,
                json={
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {
                        "name": "send_matrix_message",
                        "arguments": {
                            "room_name": room,
                            "message": f"**{title}**\n{body}",
                        },
                    },
                    "id": 2,
                },
            )
            call_body = _parse_mcp_response(call_resp, expected_id=2)
            tool_result = call_body.get("result", {})
            if (
                call_resp.status_code // 100 != 2
                or call_body.get("error")
                or tool_result.get("isError")
            ):
                log.warning(
                    f"matrix_notify failed for #{room}: {title!r} "
                    f"(status={call_resp.status_code}, body={call_body})"
                )
                return False
        log.info(f"matrix_notify sent to #{room}: {title}")
        return True
    except Exception as e:
        log.warning(f"matrix_notify failed for #{room}: {title!r}: {e}")
        return False


# --- .env file reader (SMCP-28) ---
def read_env_file(path: Path) -> dict:
    """Parse a KEY=VALUE file into a dict. Missing or unreadable file is an empty dict.

    Extracted from load_agent_env() when the run sweep needed the same parse against
    ~/.secrets/*.env. Two callers, one parser: a second copy would be a second set of
    quoting rules, and this one already has a documented deviation from `source`
    semantics (it does not expand $VAR, deliberately — see below).
    """
    env: dict[str, str] = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return env
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        # Strips one layer of matching-ish quoting and nothing else. No $VAR expansion,
        # no `export ` prefix handling, no line continuations: this reads files this
        # fleet writes, and every one of those is a flat KEY=VALUE. A value that needs
        # more than that would be silently mangled, so do not feed one in.
        value = value.strip().strip('"').strip("'")
        if key:
            env[key] = value
    return env


def load_agent_env(agent_type: str) -> dict:
    """Read /opt/appdata/agents/<agent_type>/.env (KEY=VALUE lines).

    Mirrors the sourcing run-scoped-mcp-http.sh does server-side, so headlessly
    launched claude -p sessions get SCOPED_MCP_BEARER_TOKEN (and other agent
    secrets) in their environment instead of relying on the dispatcher's own env.
    """
    return read_env_file(Path(f"/opt/appdata/agents/{agent_type}/.env"))


# --- Anthropic credential preflight (SMCP-29) ---
# A headless `claude -p` needs valid Anthropic credentials at startup or it
# short-circuits to "Not logged in - Please run /login" and never reads the
# task prompt.  It gets them from ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or
# CLAUDE_CODE_OAUTH_TOKEN in its env (SMCP-32 — any of the three is sufficient,
# same short-circuit pattern), or a valid OAuth token in
# ~/.claude/.credentials.json as a last resort.  Crucially, headless mode does
# NOT interactively refresh an expired OAuth token (it prints the login prompt
# instead), so an expired/zeroed expiry is genuinely unusable here — making
# `expiresAt > now` a correct usability test with no false positives on
# refreshable-but-valid tokens.
OAUTH_CRED_PATH = Path.home() / ".claude" / ".credentials.json"
AUTH_ALERT_STAMP = TASK_QUEUE_DIR / ".auth-alert-stamp"
AUTH_ALERT_DEBOUNCE_SEC = 900  # 15 min — a dead OAuth hits every queued task at once
# Queue files the dispatcher cannot route (unparseable, not a mapping, or raising while
# routed) are moved to dead-letters/, at most this many per tick, with ONE summary alert
# per tick rather than one per file: the queue is agent-writable, and a per-file alert is
# an alert flood any agent can cause (FW-26). Failures to move, which repeat every tick
# until fixed, alert at most once per QUARANTINE_ALERT_DEBOUNCE_SEC (OV-01).
QUARANTINE_PER_TICK_MAX = 20
QUARANTINE_ALERT_STAMP = TASK_QUEUE_DIR / ".quarantine-alert-stamp"
QUARANTINE_ALERT_DEBOUNCE_SEC = 900
_quarantine_tick = {"moved": 0, "held": 0, "failed": 0}
_quarantine_seen: set[str] = set()  # names tried this tick: both drain passes see a file
# Moved files whose summary send failed, reported with the next tick's. Kept out of
# _quarantine_tick, whose moved count is the per-tick cap (F-03).
_quarantine_unsent = {"moved": 0}


def anthropic_creds_usable(child_env: dict) -> bool:
    """True if a headless claude -p launched with child_env can authenticate."""
    if (
        child_env.get("ANTHROPIC_API_KEY")
        or child_env.get("ANTHROPIC_AUTH_TOKEN")
        or child_env.get("CLAUDE_CODE_OAUTH_TOKEN")
    ):
        return True
    try:
        oauth = json.loads(OAUTH_CRED_PATH.read_text()).get("claudeAiOauth", {})
    except Exception:
        return False
    if not oauth.get("accessToken"):
        return False
    now_ms = datetime.now(UTC).timestamp() * 1000
    return oauth.get("expiresAt", 0) > now_ms


def _auth_stamp_age() -> float | None:
    """Seconds since the auth-outage alert last fired, or None if outside the window.

    None covers "never alerted", "stamp unreadable" and "alerted longer ago than the
    debounce" identically, because all three mean the same thing to both callers: this
    is not a known-live outage. Two readers now — the alert below, and the launch gate
    in auth_outage_active(), which is what makes the debounce cover the ATTEMPT and not
    just the notification.
    """
    try:
        last = datetime.fromisoformat(AUTH_ALERT_STAMP.read_text().strip())
    except (OSError, ValueError):
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - last).total_seconds()
    return age if age < AUTH_ALERT_DEBOUNCE_SEC else None


def alert_auth_blocked(agent: str, task_id: str) -> None:
    """Debounced Matrix alert to #sysadmin when the auth guard blocks a launch."""
    if _auth_stamp_age() is not None:
        return
    matrix_notify(
        "sysadmin",
        "[auth] Headless launch blocked — no usable Anthropic credential",
        f"claude -p cannot start (OAuth expired / no ANTHROPIC_API_KEY). "
        f"Run `claude /login` to restore headless agents. "
        f"Latest blocked task: {task_id} (agent: {agent}).",
    )
    with contextlib.suppress(Exception):
        AUTH_ALERT_STAMP.write_text(now_iso())


# --- Workflow mode propagation ---
def child_workflow_mode(parent_mode: str) -> str:
    """The mode a task spawned by this task should inherit.

    `manual-then-auto` gates only its own leg. By the time anything downstream exists,
    the operator has already pressed Start — the gate has been satisfied, and repeating
    it on every handoff is the behaviour that left four security→steward return tasks
    unactioned from 2026-08-18 (vikunja#533). Everything else propagates verbatim.

    THIS MUST BE THE ONLY PLACE THAT DECIDES THIS. There are three propagation sites —
    the env var a launched agent reads, the --workflow-mode flag handed to a run-as
    launcher, and the originating_task_id inheritance for a task submitted by an agent
    that never read either. Implementing the downgrade at some of them and not others
    gives a mode that leaks correctly in one direction only, which is close to invisible
    in testing: the failure looks like an occasional handoff that did not auto-run.
    """
    return "auto" if parent_mode == "manual-then-auto" else parent_mode


# --- Run records (Phase 3, agent-workflow-interop-2026-08 / vikunja#559) ---
#
# A launch used to be a side effect: Popen(...) and return. Nothing recorded that a
# session had started, so nothing could observe that one had stopped — which is why 13
# tasks sat at `in-progress` from as far back as 2026-05-28 with nothing in the system
# able to notice, and why "what did this build cost" was unanswerable. A run record is
# the missing entity.
#
# IT IS A SIBLING OF THE LAUNCH LOG, NEVER A REPLACEMENT FOR IT. The
# `<agent>-<task8>.log` filename is load-bearing in two other places — the CloudCLI
# plugin's Headless-runs reader parses it back into (agent, task8), and the
# task-launches retention job (vikunja#545) matches on it — so the record takes the same
# stem with a `.json` suffix and changes neither the name nor the contents of the log.
#
# Since 1.8.0 every session is launched under task_dispatcher.run_wrap, which waits on it
# and writes its real exit code or signal into the record. The record's `pid` is the
# wrapper's; `child_pid` is the session's. See run_wrap's docstring for who writes what.

LAUNCH_DIR = Path.home() / ".claude" / "comms" / "artifacts" / "task-launches"


def _int_env(name: str, default: int) -> int:
    """An int from the environment, or the default. Never raises.

    This runs at import. A typo in a crontab line must not take down every tick with a
    ValueError before a single task is read — it degrades to the default and says so.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning(f"{name}={raw!r} is not an integer; using {default}")
        return default


# 6 hours. An alert threshold, not a runtime policy: a run still alive this long is
# reported once to #alerts, keeps its slot, and is neither ended nor swept. Before 1.15.0
# it released the slot. See reap_runs().
MAX_RUN_SECONDS = _int_env("DISPATCHER_MAX_RUN_SECONDS", 6 * 3600)
# An overrun alert marked pending this long ago was never confirmed: the tick that sent it
# died, or its clear failed. The next tick sends it again (five ticks at 2 min).
OVERRUN_PENDING_STALE_SECONDS = 600

# The control API this dispatcher sweeps through. Not the MCP transport: these are
# task-queue-mcp's shared-secret custom routes, which are the only place OPERATOR_ACTOR
# is assertable. See sweep_dead_runs().
TASK_QUEUE_API = os.environ.get("TASK_QUEUE_API", "http://127.0.0.1:8485").rstrip("/")
SECRET_FILES = (
    Path.home() / ".secrets" / "task-queue-mcp.env",
    Path.home() / ".secrets" / "forge.env",
)


def launch_log_name(agent: str, task_id: str) -> str:
    """`<agent>-<task8>.log` — THE launch-log filename convention.

    One producer, deliberately: this used to be spelled inline in launch_agent_headless
    and nowhere else, so the reader in another repo had nothing to be pinned to. It is
    mirrored by launchLogName() in cloudcli-plugin-task-queue/src/launch-policy.ts and
    parsed back by parseLaunchLogName() there. Three sites, no gate between them yet —
    Phase 5 of this plan is where that gate lands. Do not inline a fourth copy.
    """
    return f"{agent}-{task_id[:8]}.log"


def run_record_name(agent: str, task_id: str) -> str:
    """The run record for a launch — the log's stem with a `.json` suffix."""
    return f"{agent}-{task_id[:8]}.json"


def atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON to a tmp file then rename into place.

    Separate from atomic_write() rather than a `format=` parameter on it: that one
    serialises queue tasks as YAML and is called from eleven places that must never
    accidentally emit JSON into the queue. Same durability pattern, different payload.

    The tmp name carries the pid so two writers cannot collide on it. Queue files get
    away with a bare `.tmp` because one process owns the queue; the launch directory has
    two producers (this dispatcher and the CloudCLI plugin) writing concurrently.
    """
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        # O_NOFOLLOW: the launch directory is shared with the run wrapper and the plugin, and a
        # link planted at the tmp name would otherwise be written through (FW-25).
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=False)
            f.write("\n")
        tmp.rename(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def pid_alive(pid: object, start_ticks: object = None) -> bool:
    """True if `pid` names a live process that is still the one we launched."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    current = pid_start_ticks(pid)
    if current is None:
        return False
    if isinstance(start_ticks, int) and not isinstance(start_ticks, bool):
        return current == start_ticks
    # No recorded start time — a record written before this field existed. Fall back to
    # bare presence rather than refusing to judge; the alternative is a record that can
    # never be reaped.
    return True


def run_alive(record: dict) -> bool:
    """True while the run's wrapper OR its session is alive.

    The record's `pid` is the wrapper's, and the wrapper lives exactly as long as the
    session, so normally the two agree. They part when only the wrapper is killed (SIGKILL,
    OOM): the session keeps working, and a reaper reading `pid` alone would close the record
    and the sweep would fail a task whose agent is still running. `child_pid` is what keeps
    that run counted, for backpressure and the reaper alike. Records from before 1.8.0 have
    no `child_pid`, so they are judged on `pid` as they always were.
    """
    return pid_alive(record.get("pid"), record.get("pid_start_ticks")) or pid_alive(
        record.get("child_pid"), record.get("child_pid_start_ticks")
    )


def wrap_argv(record_path: Path, run_id: str, argv: list[str]) -> list[str]:
    """The argv every launcher Popens: the session's argv, under task_dispatcher.run_wrap.

    One builder for all three Popen sites (four launchers: launch_fixcheck goes through
    launch_agent_headless). `argv` follows `--` unchanged, so the prompt is still the last
    element. -I keeps the wrapper from importing anything out of the session's cwd.
    sys.executable is this venv's interpreter, so the wrapper is this release's.
    """
    return [
        sys.executable,
        "-I",
        "-m",
        "task_dispatcher.run_wrap",
        "--record",
        str(record_path),
        "--run-id",
        run_id,
        "--",
        *argv,
    ]


def write_run_record(
    *,
    run_id: str,
    task_id: str,
    agent: str,
    launched_by: str,
    pid: int,
    log_path: Path,
    workflow_mode: str,
    run_as_user: str | None = None,
    launcher: str | None = None,
    build_name: object = None,
) -> dict | None:
    """Record a launch. Returns the record, or None if it could not be written.

    WRITTEN AFTER Popen, NOT BEFORE, and the ordering is not incidental. The record's
    whole purpose is to carry a pid, and a record written first would have to carry a
    null one — which every reader here treats as a dead run, so the reaper would sweep
    the task to `failed` moments after the session it describes started successfully.
    A launch with no record undercounts a concurrency slot; a record with no pid
    fabricates a failure. The first is the cheaper way to be wrong.

    `run_id` is minted by the caller, not here, for the same ordering reason: the child
    carries it in FORGE_RUN_ID, so it has to exist before the process it identifies.

    `build_name` is the task's, kept only when it matches the queue's pattern (null
    otherwise). The crossagent launch cap counts records by it (crossagent_launches()).
    """
    record = {
        "run_id": run_id,
        "task_id": task_id,
        "agent": agent,
        "launched_by": launched_by,
        "run_as_user": run_as_user,
        "launcher": launcher,
        "workflow_mode": workflow_mode,
        "build_name": (
            build_name
            if isinstance(build_name, str) and _BUILD_NAME_RE.fullmatch(build_name)
            else None
        ),
        "started": now_iso(),
        "pid": pid,
        "pid_start_ticks": pid_start_ticks(pid),
        "ended": None,
        "exit_code": None,
        "log_path": str(log_path),
    }
    path = LAUNCH_DIR / run_record_name(agent, task_id)
    try:
        LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, record)
    except Exception as e:
        log.warning(f"Could not write run record {path.name}: {e}")
        return None
    # Emitted only once the record is on disk, so a `run.started` always has a record
    # behind it. A reader of "live runs" needs these two events, not the record files.
    bus_log(
        "run.started",
        source="dispatcher",
        summary=f"Run started: {agent} for task {task_id[:8]}",
        target=agent,
        artifact_path=str(path),
        metadata=run_metadata(record),
    )
    return record


def run_metadata(record: dict) -> dict:
    """The run.* event fields, from a run record. None values omitted.

    `exit_code` is included only when it is an int, i.e. when run_wrap observed it. A null
    code is left out rather than sent as null or zero: an event must not invent one.
    """
    fields = {
        "run_id": record.get("run_id"),
        "task_id": record.get("task_id"),
        "agent": record.get("agent"),
        "launcher": record.get("launcher"),
        "launched_by": record.get("launched_by"),
        "run_as_user": record.get("run_as_user"),
        "workflow_mode": record.get("workflow_mode"),
        "reaped": record.get("reaped"),
    }
    out = {k: v for k, v in fields.items() if v is not None}
    code = record.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        out["exit_code"] = code
    return out


def read_run_record(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text())
    except Exception:
        return None
    return record if isinstance(record, dict) else None


def iter_run_records() -> list[tuple[Path, dict]]:
    """Every readable run record in the launch directory."""
    try:
        names = sorted(p for p in LAUNCH_DIR.glob("*.json"))
    except OSError:
        return []
    out = []
    for path in names:
        # Regular files only, and is_symlink() rather than is_file(), which follows the
        # link. A record's contents reach a task's history note through the sweep, so a
        # symlink planted here would put an arbitrary file's first fields in front of an
        # operator. The plugin's reader had exactly this hole and a real ~/.secrets
        # symlink was planted in this directory to prove it.
        if path.is_symlink() or not path.is_file():
            continue
        record = read_run_record(path)
        if record is not None:
            out.append((path, record))
    return out


def _record_age_seconds(record: dict) -> float | None:
    try:
        started = datetime.fromisoformat(str(record.get("started", "")))
    except (ValueError, TypeError):
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (datetime.now(UTC) - started).total_seconds()


# The `launched_by` values this dispatcher writes. A record the wrapper closed is announced
# (run.ended) only when it is one of these: the CloudCLI plugin's Starts write `plugin` and
# use the same `exited`/`signal:*` vocabulary, but this dispatcher did not launch them.
DISPATCHER_LAUNCHED_BY = frozenset(
    {
        "dispatcher",
        "dispatcher-audit",
        "dispatcher-fixer",
        "dispatcher-fixcheck",
        "dispatcher-return",
        "dispatcher-crossagent",
    }
)
# The launches that tell the session who started it, as FORGE_LAUNCH_KIND. Every other
# launch has the variable removed, so a value is never inherited from the dispatcher's env.
_LAUNCH_KIND_ENV = {
    "dispatcher-return": "return",
    "dispatcher-crossagent": "crossagent",
}


def _emit_run_ended(path: Path, record: dict) -> None:
    bus_log(
        "run.ended",
        source="dispatcher",
        summary=f"Run ended ({record.get('reaped')}): {record.get('agent')} for task "
        f"{str(record.get('task_id'))[:8]}",
        target=record.get("agent"),
        artifact_path=str(path),
        metadata=run_metadata(record),
    )


def _close_record(path: Path, record: dict, reason: str) -> dict | None:
    """Stamp a run as ended by the reaper, WITHOUT inventing an exit code.

    Two reasons reach here. `max-runtime` releases a live run's slot; run_wrap fills in the
    exit code when the session does end. `pid-gone` means the wrapper AND the session are
    both gone with no outcome written: the wrapper itself was killed (SIGKILL, OOM, a
    reboot), or the record predates 1.8.0 and its wrapper. `exit_code` stays null for both.
    A zero here would be a counter reporting success for something nobody observed
    succeed, which is the failure class this record exists to make visible.

    The write is a read-modify-write under run_wrap.record_lock, re-reading the record
    first: a wrapper may have written the real outcome since iter_run_records read it.
    Returns None, and writes and emits nothing, when the record on disk is already ended
    or is no longer this run's. The next tick announces a wrapper-closed record.
    `run_ended_emitted` is set here because run.ended is emitted here, so the wrapper's
    later exit code on a `max-runtime` record doesn't emit a second one.
    """
    try:
        with run_wrap.record_lock(path.parent):
            current = run_wrap.read_record(path)
            if (
                current is None
                or current.get("run_id") != record.get("run_id")
                or current.get("ended")
            ):
                return None
            current["ended"] = now_iso()
            current["reaped"] = reason
            current.setdefault("exit_code", None)
            current["run_ended_emitted"] = True
            atomic_write_json(path, current)
    except OSError as e:
        log.warning(f"Could not close run record {path.name}: {e}")
        return None
    _emit_run_ended(path, current)
    return current


def _announce_wrapper_close(path: Path, record: dict) -> dict | None:
    """Emit run.ended once for a record run_wrap closed, and mark it. Returns the record.

    The wrapper can't emit bus events (the emitter is optional and lives in the tick), so
    the tick does it for the wrapper, once: the marker is written before the event, under
    the lock, and a record whose marker can't be written is not announced, rather than
    announced again every tick.
    """
    try:
        with run_wrap.record_lock(path.parent):
            current = run_wrap.read_record(path)
            if (
                current is None
                or current.get("run_id") != record.get("run_id")
                or current.get("run_ended_emitted")
            ):
                return None
            current["run_ended_emitted"] = True
            atomic_write_json(path, current)
    except OSError as e:
        log.warning(f"Could not mark run record {path.name} as announced: {e}")
        return None
    _emit_run_ended(path, current)
    return current


def _alert_overrun(path: Path, record: dict, age: float | None) -> bool:
    """Tell #alerts once that a live run is past MAX_RUN_SECONDS. True if it was sent.

    Two markers, both written under the lock. `overrun_alert_pending` goes on before the
    message, so a second tick reading the same record doesn't send it again while this one
    is still sending. `overrun_alerted` goes on only after a confirmed send. A send that
    isn't confirmed takes the pending marker off, so the next tick retries: nothing was
    delivered, so a retry can't repeat an alert. A pending marker older than
    OVERRUN_PENDING_STALE_SECONDS is a tick that died mid-send (or a clear that failed),
    and is retried too: a duplicate alert is better than none, since the run keeps its slot
    until it exits and this alert is the only notice.

    The record is a same-uid file, so only checked fields reach Matrix: the agent by the
    roster's name rule, the task id's first 8 hex digits, an int pid.
    """
    now = datetime.now(UTC)
    try:
        with run_wrap.record_lock(path.parent):
            current = run_wrap.read_record(path)
            if (
                current is None
                or current.get("run_id") != record.get("run_id")
                or current.get("ended")
                or current.get("overrun_alerted")
            ):
                return False
            pending_age = _iso_age_seconds(current.get("overrun_alert_pending"), now)
            if pending_age is not None and 0 <= pending_age < OVERRUN_PENDING_STALE_SECONDS:
                return False
            marker = now.isoformat()
            current["overrun_alert_pending"] = marker
            atomic_write_json(path, current)
    except OSError as e:
        log.warning(f"Could not mark run record {path.name} as overrun: {e}")
        return False
    agent = record.get("agent")
    agent = agent if isinstance(agent, str) and _AGENT_NAME_RE.fullmatch(agent) else "?"
    task8 = str(record.get("task_id"))[:8]
    task8 = task8 if re.fullmatch(r"[0-9a-f]{8}", task8) else "?"
    pid = record.get("pid")
    pid = pid if isinstance(pid, int) and not isinstance(pid, bool) else "?"
    hours = f"{age / 3600:.1f} h" if age is not None else "unknown"
    log.warning(f"Run {path.name} is past {MAX_RUN_SECONDS}s and still running; it keeps its slot")
    sent = matrix_notify(
        "alerts",
        f"[dispatcher] Run past {MAX_RUN_SECONDS // 3600} h: {agent}",
        f"Agent {agent}, task {task8}, pid {pid}, running {hours}. It keeps its launch slot "
        "until it exits; nothing was ended or swept.",
    )
    if not sent:
        log.warning(f"Overrun alert for {path.name} was not confirmed; the next tick retries")
    try:
        with run_wrap.record_lock(path.parent):
            current = run_wrap.read_record(path)
            if current is not None and current.get("overrun_alert_pending") == marker:
                del current["overrun_alert_pending"]
                if sent:
                    current["overrun_alerted"] = now_iso()
                atomic_write_json(path, current)
    except OSError as e:
        # The pending marker goes stale and the alert is retried (a duplicate if it was sent).
        log.warning(f"Could not update the overrun mark on {path.name}: {e}")
    return bool(sent)


def _wrapper_closed_unannounced(record: dict) -> bool:
    reaped = record.get("reaped")
    return (
        bool(record.get("ended"))
        and not record.get("run_ended_emitted")
        and record.get("launched_by") in DISPATCHER_LAUNCHED_BY
        and isinstance(reaped, str)
        and run_wrap.WRAPPER_OUTCOME_RE.fullmatch(reaped) is not None
    )


def reap_runs() -> list[dict]:
    """Close out run records whose session is gone. Returns those newly found ended.

    Three outcomes, and two of them license touching a task:

      exited,       run_wrap saw the session end and wrote its code or signal. The tick
      signal:<SIG>  emits run.ended for it once and returns it, so the caller may sweep
                    a task the session left `in-progress` (see sweep_dead_runs).
      pid-gone      neither the wrapper nor the session is there, and no outcome was
                    written. Evidence of death with an unknown code; the caller may sweep.
    A run still alive past MAX_RUN_SECONDS is NOT closed (1.15.0). Until then `max-runtime`
    closed its record, which freed its slot while the session kept working, so a second
    session of the same agent could launch beside it. It now keeps its slot and #alerts is
    told once (_alert_overrun). Old records closed `max-runtime` stay readable. Sweeping a
    task whose agent is demonstrably still working would be a fabricated failure either way:
    `completed` is only reachable from `in-progress`.
    """
    dead: list[dict] = []
    for path, record in iter_run_records():
        if record.get("ended"):
            if _wrapper_closed_unannounced(record):
                announced = _announce_wrapper_close(path, record)
                if announced is not None:
                    dead.append(announced)
                    log.info(
                        f"Run {announced.get('run_id', path.stem)} ended "
                        f"(agent={announced.get('agent')} "
                        f"task={str(announced.get('task_id'))[:8]} "
                        f"{run_outcome_text(announced)})"
                    )
            continue
        if run_alive(record):
            age = _record_age_seconds(record)
            over = MAX_RUN_SECONDS > 0 and age is not None and age > MAX_RUN_SECONDS
            if over and not record.get("overrun_alerted"):
                _alert_overrun(path, record, age)
            continue
        closed = _close_record(path, record, "pid-gone")
        if closed is None:
            continue
        dead.append(closed)
        log.info(
            f"Reaped run {record.get('run_id', path.stem)} "
            f"(agent={record.get('agent')} task={str(record.get('task_id'))[:8]} "
            f"pid={record.get('pid')} child_pid={record.get('child_pid')} "
            f"exit_code=unknown, wrapper gone)"
        )
    return dead


def live_runs() -> list[dict]:
    """Open run records whose process is still alive — the concurrency accounting.

    Read from disk on every call rather than cached for the tick. Records are written
    the moment a launch succeeds, so re-reading is what makes a cap hold WITHIN a tick;
    a snapshot taken once would let a single tick launch the whole queue against a cap
    of four.

    Interactive sessions count too (1.15.0): see interactive_runs(). A directory over its
    file cap, or one that can't be read, holds every launch, so it is reported by
    slot_denial(), not here.
    """
    return launched_runs() + (interactive_runs() or [])


def launched_runs() -> list[dict]:
    """The live runs something launched: this dispatcher, or the CloudCLI plugin's Start."""
    return [
        record for _, record in iter_run_records() if not record.get("ended") and run_alive(record)
    ]


# --- Interactive run records ---
#
# The caps above used to count only sessions something launched: this dispatcher and the
# CloudCLI plugin's Start. A session Ted opens in CloudCLI and names a task in wrote no
# record, so the next tick saw that agent as idle and launched its fixer over a build
# session that was still committing (10 of 132 developer launches, Nov-Dec 2026).
#
# A managed Claude Code hook (host-forge/scripts session-run-record-hook.py) now writes one
# record per session it was not launched for, in a SUBDIRECTORY, so iter_run_records(),
# the sweep, run.ended and the plugin's reader never see one. They hold a slot and do
# nothing else: no task is read, swept or closed from them.
#
# CloudCLI runs one `claude` process per TURN, not per session: when a turn ends with
# nothing outstanding it closes the CLI's stdin and the process exits; background work
# holds it for up to 30 min of silence (claudecodeui claude-runtime.provider.ts
# BG_WAIT_CEILING_MS). So an idle record is counted on time, not on its pid (Ted,
# 2026-12-27, option A):
#
#   busy   counts while its pid is alive (start ticks matching).
#   idle   counts for INTERACTIVE_IDLE_GRACE_SECONDS after state_since, pid alive or not,
#          and, for a CloudCLI record, for as long as its pid is alive (a held process
#          has background work outstanding).
#   ended  never counts.
#
# NOT A BOUNDARY. Any same-uid process can write a record here and hold an agent's
# launches: the same exposure as the launch records. A planted record can
# only HOLD launches, never cause one, and without a live pid it holds for at most the
# idle grace.

INTERACTIVE_SCHEMA = 1
INTERACTIVE_LAUNCHED_BY = "interactive"
INTERACTIVE_STATES = frozenset({"busy", "idle", "ended"})
# CLAUDE_CODE_ENTRYPOINT in a CloudCLI session's environment.
INTERACTIVE_CLOUDCLI_ENTRYPOINT = "claudecodeui"
# 600 s. Phase 0 found no idle lifetime to measure: CloudCLI's process is gone when the
# turn ends. The grace is how long Ted may take to answer before the agent's headless work
# may start. Non-positive: an idle record never counts (busy still does).
INTERACTIVE_IDLE_GRACE_SECONDS = _int_env("DISPATCHER_INTERACTIVE_IDLE_GRACE_SECONDS", 600)
# A record is a dozen short fields. Anything bigger is not one.
INTERACTIVE_RECORD_MAX_BYTES = 4096
# Files read per call. Over it the directory is not read at all and every launch holds
# (fails closed): skipping files would let a flood hide a real session.
INTERACTIVE_MAX_FILES = 256
# Records deleted per tick.
INTERACTIVE_PRUNE_PER_TICK = 32
INTERACTIVE_ENDED_RETENTION_SECONDS = 24 * 3600
# `<agent>-<session uuid>.json`. The agent part may itself contain `-`; the uuid's fixed
# shape is what makes the split unambiguous.
_INTERACTIVE_NAME_RE = re.compile(
    r"([a-z][a-z0-9_-]{0,31})-"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json"
)


def interactive_dir() -> Path:
    # A function, not a constant: tests repoint LAUNCH_DIR.
    return LAUNCH_DIR / INTERACTIVE_LAUNCHED_BY


class _InteractiveUnreadable(Exception):
    """The interactive directory exists but can't be read in full. args[0] is the reason.

    Holds every launch, as an overflow does: a reader that can't see the records can't
    tell a working session from none, and guessing "none" launches beside it.
    """


class _InteractiveOverflow(_InteractiveUnreadable):
    """More files in the interactive directory than one tick reads."""


def _iso_age_seconds(value: object, now: datetime) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (now - when).total_seconds()


def _valid_interactive(record: object, name: str) -> bool:
    """The record is schema 1, names the session its filename names, and has a known state."""
    match = _INTERACTIVE_NAME_RE.fullmatch(name)
    if match is None or not isinstance(record, dict):
        return False
    pid = record.get("pid")
    state = record.get("state")
    return (
        record.get("schema") == INTERACTIVE_SCHEMA
        and record.get("launched_by") == INTERACTIVE_LAUNCHED_BY
        and record.get("agent") == match.group(1)
        and record.get("session_id") == match.group(2)
        and isinstance(state, str)  # a list or dict raises TypeError from `in`
        and state in INTERACTIVE_STATES
        and isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
    )


def _read_interactive_dir() -> tuple[list[tuple[str, int, dict]], int]:
    """((name, inode, record) for every valid record, skipped count).

    Raises _InteractiveUnreadable (or its _InteractiveOverflow). Only a missing directory
    is "no sessions": before the hook's first write there is none. Any other error opening
    or listing it raises, so the caller holds launches rather than reading it as empty.

    `skipped` counts the `*.json` entries that are not a valid record: not a regular file,
    oversized, unparseable, or failing _valid_interactive (a schema the dispatcher doesn't
    know, for one). An entry that vanished or was replaced mid-read is a hook rename, not a
    skip.

    Bounded: the directory is opened O_NOFOLLOW and listed only up to one entry past
    INTERACTIVE_MAX_FILES. Each name is lstat'd relative to it first, so nothing but a
    regular file is ever opened (a device node's open handler never runs), then
    opened O_NOFOLLOW | O_NONBLOCK and matched to that inode. A link or a FIFO planted here
    is skipped, never followed or blocked on.
    """
    try:
        dir_fd = os.open(
            interactive_dir(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
    except FileNotFoundError:
        return [], 0
    except OSError as e:
        raise _InteractiveUnreadable(f"can't open {interactive_dir()}: {e.strerror}") from e
    out: list[tuple[str, int, dict]] = []
    skipped = 0
    try:
        names: list[str] = []
        with os.scandir(dir_fd) as it:
            for entry in it:
                if entry.name.endswith(".json"):
                    names.append(entry.name)
                    if len(names) > INTERACTIVE_MAX_FILES:
                        raise _InteractiveOverflow(f"over {INTERACTIVE_MAX_FILES}")
        for name in sorted(names):
            try:
                pre = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(pre.st_mode) or pre.st_size > INTERACTIVE_RECORD_MAX_BYTES:
                skipped += 1
                continue
            try:
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    dir_fd=dir_fd,
                )
            except FileNotFoundError:
                continue
            except OSError:
                skipped += 1
                continue
            try:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != (pre.st_dev, pre.st_ino):
                    continue
                if not stat.S_ISREG(st.st_mode):
                    skipped += 1
                    continue
                raw = os.read(fd, INTERACTIVE_RECORD_MAX_BYTES + 1)
                if len(raw) > INTERACTIVE_RECORD_MAX_BYTES:
                    skipped += 1
                    continue
            except OSError:
                skipped += 1
                continue
            finally:
                os.close(fd)
            try:
                record = json.loads(raw)
            except (ValueError, RecursionError):
                # RecursionError: deep nesting raises it, not a ValueError, on Python 3.11.
                skipped += 1
                continue
            if _valid_interactive(record, name):
                out.append((name, st.st_ino, record))
            else:
                skipped += 1
    except OSError as e:
        raise _InteractiveUnreadable(f"can't list {interactive_dir()}: {e.strerror}") from e
    finally:
        os.close(dir_fd)
    return out, skipped


def interactive_counts(record: dict, now: datetime | None = None) -> bool:
    """Whether this interactive record holds a slot now. See the section comment."""
    state = record.get("state")
    if state == "busy":
        return pid_alive(record.get("pid"), record.get("pid_start_ticks"))
    if state != "idle" or INTERACTIVE_IDLE_GRACE_SECONDS <= 0:
        return False
    age = _iso_age_seconds(record.get("state_since"), now or datetime.now(UTC))
    if age is not None and age < INTERACTIVE_IDLE_GRACE_SECONDS:
        return True
    return record.get("entrypoint") == INTERACTIVE_CLOUDCLI_ENTRYPOINT and pid_alive(
        record.get("pid"), record.get("pid_start_ticks")
    )


# Warnings interactive_state() has logged this tick. slot_denial() runs once per candidate
# task, so without this one junk file would log once per task per tick. main() clears it.
_interactive_warned: set[str] = set()


def _warn_once_per_tick(message: str) -> None:
    if message not in _interactive_warned:
        _interactive_warned.add(message)
        log.warning(message)


def interactive_state() -> tuple[list[dict] | None, str | None, int]:
    """(records that hold a slot now, hold reason, skipped count).

    The records are None, with a reason, when the directory is over its cap or can't be
    read: every launch holds until that is cleared. `skipped` is the number of `*.json`
    entries that are not a valid record, logged at warning when non-zero: a schema the
    hook writes and this reader doesn't know looks like no session at all otherwise.

    One session is one record: the hook skips every session the dispatcher or the plugin
    launched (FORGE_RUN_ID is set in those), and names the record by session id.
    """
    try:
        records, skipped = _read_interactive_dir()
    except _InteractiveOverflow as e:
        _warn_once_per_tick(
            f"{interactive_dir()} holds {e.args[0]} records; not read, and every launch "
            "holds until it is cleared"
        )
        return None, f"interactive run records over {INTERACTIVE_MAX_FILES} files", 0
    except _InteractiveUnreadable as e:
        _warn_once_per_tick(f"{e.args[0]}; every launch holds until it can be read")
        return None, f"interactive run records unreadable ({e.args[0]})", 0
    if skipped:
        _warn_once_per_tick(
            f"{interactive_dir()}: {skipped} file(s) skipped as not a valid interactive record; "
            "a session they describe holds no slot"
        )
    now = datetime.now(UTC)
    return [record for _, _, record in records if interactive_counts(record, now)], None, skipped


def interactive_runs() -> list[dict] | None:
    """The interactive records that hold a slot now, or None when the directory is over
    cap or unreadable. See interactive_state()."""
    return interactive_state()[0]


def interactive_label(record: dict) -> str:
    return f"interactive {record.get('agent')} {str(record.get('session_id'))[:8]}"


def prune_interactive_records() -> int:
    """Delete records that no longer count and whose pid is dead, or ended over 24 h ago.

    A bounded number per tick. Each doomed name is first renamed to a private name, then
    the renamed inode is checked against the one read. Only that inode is unlinked, so a
    record the hook renamed into place at any point (write-then-rename: a new inode) is
    kept: before prune's rename, it is what prune moved, fails the check and is linked back
    unless a newer one already took the name; after it, it sits at the public name, which
    prune no longer touches. Returns the number deleted. Never touches a task.
    """
    try:
        records, _ = _read_interactive_dir()
    except _InteractiveUnreadable:
        return 0
    now = datetime.now(UTC)
    doomed = []
    for name, ino, record in records:
        if interactive_counts(record, now):
            continue
        dead = not pid_alive(record.get("pid"), record.get("pid_start_ticks"))
        ended_age = (
            _iso_age_seconds(record.get("state_since"), now)
            if record.get("state") == "ended"
            else None
        )
        if dead or (ended_age is not None and ended_age > INTERACTIVE_ENDED_RETENTION_SECONDS):
            doomed.append((name, ino))
    deleted = 0
    try:
        dir_fd = os.open(
            interactive_dir(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
    except OSError:
        return 0
    try:
        for name, ino in doomed[:INTERACTIVE_PRUNE_PER_TICK]:
            if _prune_one(dir_fd, name, ino):
                deleted += 1
    finally:
        os.close(dir_fd)
    if deleted:
        log.debug(f"Pruned {deleted} interactive run record(s)")
    return deleted


def _prune_one(dir_fd: int, name: str, ino: int) -> bool:
    """Unlink `name` only if it is still inode `ino`. True if it was deleted.

    Renamed aside first (a dot name ending `.aside`, which no reader lists), so the check
    and the unlink are on a name only prune uses. A stat-then-unlink of the public name
    would delete a record the hook renamed in between.
    """
    aside = f".prune-{os.getpid()}-{name.removesuffix('.json')}.aside"
    try:
        os.rename(name, aside, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        return False
    try:
        moved = os.stat(aside, dir_fd=dir_fd, follow_symlinks=False).st_ino
    except OSError as e:
        log.warning(
            f"Could not check interactive record {name} after moving it aside: {e}; left as {aside}"
        )
        return False
    if moved != ino:
        # The hook replaced it after the read: put it back, unless an even newer record
        # already took the name (link never overwrites).
        try:
            os.link(aside, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        except FileExistsError:
            pass
        except OSError as e:
            # Leave it aside rather than lose it; the session's next hook event rewrites it.
            log.warning(f"Could not restore interactive record {name}: {e}; left as {aside}")
            return False
    try:
        os.unlink(aside, dir_fd=dir_fd)
    except OSError as e:
        log.warning(f"Could not remove {aside}: {e}")
        return False
    return moved == ino


def launcher_accepts(launcher: str, flag: str) -> bool:
    """Whether the DEPLOYED run-as launcher understands `flag`.

    run-steward.sh refuses any unrecognised option outright (`die "unknown option"`), so
    handing it a flag it has not learned yet does not degrade gracefully — it kills every
    launch for that agent until the script is redeployed. And the two artefacts ship
    separately: this repo deploys with forge-deploy (venv-uv), the launcher lives in
    host-forge-scripts and reaches /usr/local/sbin/forge only when a root
    forge-scripts-deploy.sh run puts it there. They WILL be out of step, and today
    already are — the repo copy is two comment-only commits ahead of the deployed one.

    So the flag is offered, not assumed. Probing the deployed file for the literal is the
    only channel available (there is no --help and no --version), and it has the property
    that matters: it reads the artefact that will actually run. A version constant in this
    repo would only ever assert something about this repo.
    """
    try:
        return flag in Path(launcher).read_text()
    except OSError:
        return False


# --- Backpressure and the stuck-run sweep (Phase 4, vikunja#559) ---
#
# There was no cap. Every eligible `submitted` task in a tick got a launch, so ten
# `auto` tasks landing together spawned ten concurrent Claude sessions against one API
# key. The caps below are counted from live run records, which is the only reason they
# can exist at all — before Phase 3 there was nothing to count.


# Non-positive means unlimited, for both caps. That is the documented escape hatch for
# an operator who needs to drain a queue by hand, and it is why every comparison below
# is guarded on `> 0` rather than being written as a bare `>=`.
MAX_CONCURRENT_RUNS = _int_env("DISPATCHER_MAX_CONCURRENT_RUNS", 4)
# One per agent, not two. Two sessions for the same agent share a project directory, a
# scoped-mcp bearer token (identity IS the token) and a task-queue actor name, so the
# second one is not a second worker — it is the same worker racing itself.
MAX_RUNS_PER_AGENT = _int_env("DISPATCHER_MAX_RUNS_PER_AGENT", 1)
# The launch kinds that start a local `claude` session and therefore consume a slot.
# `temporal` does not — it hands work to a Temporal worker and returns — and
# `operator-pickup` launches nothing at all. `fixer` takes a slot like the others, and the
# per-agent cap is what makes a relay wait: the fixer session that queued h<k+1> holds
# the agent's one slot until it exits.
LAUNCHING_KINDS = {"headless", "audit", "fixer", "fixcheck", "return", "crossagent"}

# A security return (build-loop-autostart-2026-12 p1, vikunja#1736) is decided by round_gate.py:
# the audit_outcome checks and round-continuation.py's answer. It moved there in 1.12.1 so the
# boundary tier of security-recheck-always.yml can name it without naming this file (Ted,
# 2026-12-18, vikunja#1743).
if os.environ.get("DISPATCHER_RETURN_ROUND_CEILING") is not None:
    log.warning(
        "DISPATCHER_RETURN_ROUND_CEILING is set but ignored since task-dispatcher 1.12.0: the "
        "round rule is host-forge/scripts round-continuation.py (lib/round_continuation.py)"
    )
# The quiet room, so a hold stands out (Ted, 2026-12-17).
_ROOM_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _hold_notify_room(raw: str | None) -> str:
    """DISPATCHER_HOLD_NOTIFY_ROOM, or `approvals` when it is unset or not a room name."""
    room = (raw or "").strip() or "approvals"
    if not _ROOM_RE.fullmatch(room):
        log.warning(f"DISPATCHER_HOLD_NOTIFY_ROOM={room!r} is not a room name; using approvals")
        return "approvals"
    return room


HOLD_NOTIFY_ROOM = _hold_notify_room(os.environ.get("DISPATCHER_HOLD_NOTIFY_ROOM"))
# Consecutive failed posts of one hold notice before #alerts is told (audit R2-02).
HOLD_NOTIFY_ESCALATE_AFTER = 5


def _find_task_fast(task_id: object) -> dict | None:
    """find_task_by_id, trying the `<stamp>-<id8>.yml` file name first.

    return_verdict() runs on every tick a return waits for a slot, and find_task_by_id
    parses the whole archive. The full id is compared, never the prefix; a miss falls back
    to the full scan, because not every writer of the queue follows the naming.
    """
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        return None
    for search_path in (TASK_QUEUE_DIR, ARCHIVE_DIR):
        for yml in search_path.glob(f"*-{task_id[:8]}.yml"):
            try:
                t = load_yaml(yml)
            except Exception:
                continue
            if isinstance(t, dict) and t.get("id") == task_id:
                return t
    return find_task_by_id(task_id)


def return_verdict(task: dict) -> tuple[str, str | None] | None:
    """round_gate.return_verdict() with this tick's queue: see that module for the rule.

    The round gate reads the queue only through these two arguments, so the suite's
    redirected TASK_QUEUE_DIR reaches it, as it did when the code lived here.
    """
    return round_gate.return_verdict(task, _find_task_fast, TASK_QUEUE_DIR)


# A deploy or fix task one build agent queues for the other during a build
# (build-loop-autostart-2026-12 p4, vikunja#1736). Ted, 2026-12-17: `deploy` and `fix` start
# the target agent; `review` is decided by workflow_mode as before (pickup in semi-auto,
# headless in auto), so a row that waits for a time or an event goes as a `semi-auto` review.
# developer <-> sysadmin only: writer runs a nightly batch, security starts on
# its own launch kind, and fleet has had no such traffic.
CROSSAGENT_TYPES = frozenset({"deploy", "fix"})
CROSSAGENT_AGENTS = frozenset({"developer", "sysadmin"})
# `manual-then-auto` gates its own leg (child_workflow_mode()), so it stays at pickup.
CROSSAGENT_MODES = frozenset({"semi-auto", "auto"})
# At most this many crossagent launches per build_name in the window; the next is held for
# Ted. 0 or less holds every one, which is the off switch.
CROSSAGENT_BUILD_CAP = _int_env("DISPATCHER_CROSSAGENT_BUILD_CAP", 4)
CROSSAGENT_WINDOW_HOURS = max(1, _int_env("DISPATCHER_CROSSAGENT_WINDOW_HOURS", 24))


def crossagent_launches(build_name: str) -> int | None:
    """The dispatcher's crossagent launches for `build_name` inside the window, from disk.

    The dispatcher keeps nothing between ticks, so the launch records are the count. Only
    `dispatcher-crossagent` records count: security audits, returns, fixers, fixchecks and
    the sessions Ted starts are never counted (Ted, 2026-12-17), because the security loop
    has its own limit, by round. A record with no build_name (one written before 1.11.0)
    doesn't count. One whose start time can't be read does, because this is a loop guard and
    the side to err on is a hold.

    None means the count can't be known, and the caller holds (audit F-04): the launch
    directory can't be listed, or a record modified inside the window can't be parsed, so it
    might be one of this build's launches. iter_run_records() reads both as "no record",
    which is right for the concurrency caps' accounting and wrong for a loop guard.
    """
    window = CROSSAGENT_WINDOW_HOURS * 3600
    try:
        with os.scandir(LAUNCH_DIR) as entries:
            paths = sorted(Path(e.path) for e in entries if e.name.endswith(".json"))
    except FileNotFoundError:
        return 0
    except OSError as exc:
        log.warning(f"Crossagent cap: cannot list {LAUNCH_DIR}: {exc}; holding")
        return None
    n = 0
    now = datetime.now(UTC).timestamp()
    for path in paths:
        if path.is_symlink() or not path.is_file():
            continue
        record = read_run_record(path)
        if record is None:
            try:
                fresh = now - path.stat().st_mtime < window
            except OSError:
                fresh = True
            if fresh:
                log.warning(f"Crossagent cap: unreadable launch record {path.name}; holding")
                return None
            continue
        if record.get("launched_by") != "dispatcher-crossagent":
            continue
        if record.get("build_name") != build_name:
            continue
        age = _record_age_seconds(record)
        if age is None or age < window:
            n += 1
    return n


def crossagent_cap_reason(n: int) -> str:
    return f"launch cap: {n} cross-agent starts for this build in {CROSSAGENT_WINDOW_HOURS} h"


def crossagent_eligible(task: dict, target_agent: object) -> bool:
    """True when the task is one build agent's deploy or fix task for the other.

    source_agent is bound to the submitter's token by task-queue-mcp. build_name is written
    by the build agent itself, so it is a correlation key, not a credential.
    """
    source = task.get("source_agent")
    build = task.get("build_name")
    return (
        task.get("task_type") in CROSSAGENT_TYPES
        and source in CROSSAGENT_AGENTS
        and target_agent in CROSSAGENT_AGENTS
        and source != target_agent
        and isinstance(build, str)
        and _BUILD_NAME_RE.fullmatch(build) is not None
        and task.get("workflow_mode", "semi-auto") in CROSSAGENT_MODES
    )


def crossagent_verdict(task: dict, target_agent: object) -> tuple[str, str | None] | None:
    """What a crossagent task decides: ("crossagent", None), ("crossagent-hold", reason), or None.

    None when the task isn't eligible (crossagent_eligible()): launch_kind() then decides it
    as before, which means operator pickup for `semi-auto`. Otherwise the task launches the
    target agent unless the build has had CROSSAGENT_BUILD_CAP crossagent launches in the
    window, which holds it for Ted with an [INPUT NEEDED] notice.

    THE CAP IS A LOOP GUARD, NOT A SECURITY BOUNDARY. It stops two agents from starting each
    other without end. A build agent writes its own build_name, so an agent that wanted to
    could spread tasks over several names; nothing here claims to stop that.
    """
    if not crossagent_eligible(task, target_agent):
        return None
    n = crossagent_launches(task["build_name"])
    if n is None:
        return "crossagent-hold", "launch cap: the launch records can't be read"
    if CROSSAGENT_BUILD_CAP <= 0 or n >= CROSSAGENT_BUILD_CAP:
        return "crossagent-hold", crossagent_cap_reason(n)
    return "crossagent", None


def launch_kind(task: dict, target_agent: str) -> str:
    """What this tick will DO with an approved task: the single decision, two readers.

    The backpressure gate has to know whether a launch is coming BEFORE the approval is
    written, because a task denied a slot must stay `submitted` — and it cannot stay
    `submitted` once the approve branch has put `approved` on disk. That makes the gate
    a second reader of a decision the dispatch branch already makes. Two copies of that
    decision, drifting, is the exact failure class this build exists to close, so there
    is one function and both call it.

    Note the ordering is load-bearing and matches the dispatch branch it was extracted
    from: an audit outranks workflow_mode, which is why an audit launches headlessly
    even in semi-auto. A fixer (`pre_audit`) outranks it for the same reason: the build
    session that queued it has stopped, and the pre-audit loop is the next step whatever
    mode the build ran in. Every other check on a fixer is in launch_fixer(), which
    refuses rather than falling through to operator pickup. A `fixcheck` outranks it too:
    its launch is decided by the repo's verdict file (fixcheck_ready()), never by its mode,
    and a fixcheck that is not READY stays `submitted` rather than going to pickup.

    A security return with an `audit_outcome` outranks workflow_mode too (build-loop-
    autostart-2026-12 p1): Ted's rule is that a return starts unless it is held, whatever
    mode the build ran in, and a hold must win even over `auto`. It sits after the three
    above because none of them is a `build` task. A return without the field falls through
    to the mode test unchanged, so a return from the old template behaves as it always did.

    A crossagent task (build-loop-autostart-2026-12 p4) outranks workflow_mode as well: a
    build agent's deploy or fix task for the other agent starts it in `semi-auto`, which is
    the point, and its cap hold must win even over `auto`, or the loop guard would be off for
    every `auto` build. `manual-then-auto` is the one mode it leaves alone: that mode gates
    its own leg, so crossagent_verdict() returns None and the mode test below sends it to
    pickup. It sits after the security-return branch, which it can't overlap: a crossagent
    task's source is developer or sysadmin, never security.
    """
    task_type = task.get("task_type")
    if task_type == "workflow":
        return "temporal"
    if task_type == "audit" and target_agent == "security":
        return "audit"
    if task_type == "pre_audit":
        return "fixer"
    if task_type == "fixcheck":
        return "fixcheck"
    if task_type == "build" and task.get("source_agent") == AUDIT_OUTCOME_SOURCE:
        verdict = return_verdict(task)
        if verdict is not None:
            return verdict[0]
    crossagent = crossagent_verdict(task, target_agent)
    if crossagent is not None:
        return crossagent[0]
    # DO NOT rewrite this as `!= "semi-auto"` — see the comment at the dispatch branch.
    if task.get("workflow_mode", "semi-auto") == "auto":
        return "headless"
    return "operator-pickup"


def slot_denial(agent: str) -> str | None:
    """The reason `agent` cannot have a launch slot right now, or None if it can."""
    interactive, hold, _ = interactive_state()
    if interactive is None:
        return f"{hold}; holding every launch"
    live = launched_runs() + interactive
    if MAX_CONCURRENT_RUNS > 0 and len(live) >= MAX_CONCURRENT_RUNS:
        return (
            f"global cap reached ({len(live)}/{MAX_CONCURRENT_RUNS} live runs: "
            f"{', '.join(sorted(_slot_name(r) for r in live))})"
        )
    mine = [r for r in live if r.get("agent") == agent]
    if MAX_RUNS_PER_AGENT > 0 and len(mine) >= MAX_RUNS_PER_AGENT:
        sessions = [interactive_label(r) for r in mine if _is_interactive(r)]
        held_by = f"; held by {', '.join(sorted(sessions))}" if sessions else ""
        return (
            f"per-agent cap reached for {agent} "
            f"({len(mine)}/{MAX_RUNS_PER_AGENT} live runs{held_by})"
        )
    return None


def _is_interactive(record: dict) -> bool:
    return record.get("launched_by") == INTERACTIVE_LAUNCHED_BY


def _slot_name(record: dict) -> str:
    return interactive_label(record) if _is_interactive(record) else str(record.get("agent"))


def auth_outage_active() -> bool:
    """True while the auth-outage alert is inside its debounce window.

    alert_auth_blocked() debounced the ALERT and not the ATTEMPT, so a dead OAuth still
    burned one launch attempt per queued task per tick — and each of those attempts sent
    its task to `routing-failed` with a backoff, converting a 15-minute credential
    outage into a queue full of tasks that need chasing. Holding them at `submitted`
    instead costs nothing: they are re-read from scratch on the next tick.

    The stamp is not cleared on recovery, so launches stay held for up to
    AUTH_ALERT_DEBOUNCE_SEC after auth comes back. At a 2-minute tick that is a handful
    of delayed ticks, against a failure mode that previously needed manual cleanup.
    """
    return _auth_stamp_age() is not None


def task_queue_api_secret() -> str:
    """The shared secret for task-queue-mcp's control routes, or '' if unavailable.

    The dispatcher runs from a bare crontab line, so its environment is close to empty —
    the secret is normally read from a file here rather than inherited. Environment
    first regardless, so an operator running a tick by hand can override.
    """
    from_env = os.environ.get("TASK_QUEUE_API_SECRET", "").strip()
    if from_env:
        return from_env
    for path in SECRET_FILES:
        value = read_env_file(path).get("TASK_QUEUE_API_SECRET", "").strip()
        if value:
            return value
    return ""


def control_api_update(task_id: str, status: str, note: str, on_behalf_of: str) -> bool:
    """Sweep a task to a terminal status through the operator route. True on success.

    POST /tasks/{id}/update is the ONE path that may close another agent's work
    honestly: it binds `actor` to the shared secret (so it records `operator`), verifies
    `on_behalf_of` against the task's own target_agent, and writes both names into
    history. A sweep then reads as a sweep years later instead of as the agent having
    quietly closed its own task. task-queue-mcp's README §"The operator sweep" is the
    long version.

    THERE IS NO FALLBACK TO WRITING THE QUEUE FILE. The dispatcher has atomic_write()
    and could trivially set `status: failed` itself — and that is precisely the
    dishonest close this route was built to replace. Without the secret this returns
    False and the task is left alone.
    """
    secret = task_queue_api_secret()
    if not secret:
        log.error(
            "Cannot sweep stuck runs: TASK_QUEUE_API_SECRET is not in the environment "
            f"and not in {' or '.join(str(p) for p in SECRET_FILES)}. Refusing to write "
            "the queue file directly — a sweep that does not go through the operator "
            "route is indistinguishable in history from the agent closing its own work."
        )
        return False
    url = f"{TASK_QUEUE_API}/tasks/{task_id}/update"
    try:
        resp = httpx.post(
            url,
            json={"status": status, "note": note, "on_behalf_of": on_behalf_of},
            headers={"X-Task-Queue-Secret": secret},
            timeout=10.0,
        )
    except httpx.HTTPError as e:
        log.warning(f"Control API unreachable at {url}: {e}")
        return False
    if resp.status_code != 200:
        # The body carries the handler's own refusal text (a rejected transition, a
        # mismatched on_behalf_of). Logging the status alone turns a precise message
        # into "it didn't work".
        log.warning(
            f"Control API refused the sweep of {task_id[:8]}: {resp.status_code} {resp.text[:300]}"
        )
        return False
    return True


def run_outcome_text(record: dict) -> str:
    """What is known about how a run ended, for a sweep note or a log line.

    Built from checked values only: `exit_code` must be an int and `reaped` must match the
    wrapper's vocabulary, because a record is a same-uid file and this text lands in a
    task's history.
    """
    code = record.get("exit_code")
    reaped = record.get("reaped")
    if isinstance(code, int) and not isinstance(code, bool):
        return f"exit {code}"
    if isinstance(reaped, str) and run_wrap.SIGNAL_OUTCOME_RE.fullmatch(reaped):
        return f"killed by {reaped.removeprefix('signal:')}"
    return "exit code unknown (its wrapper was killed, or the run predates task-dispatcher 1.8.0)"


# The heading decision matrix §3 tells a halting session to end its turn with (item 5), the
# same text it writes into handoff.md (item 1).
_HALT_HEADING_RE = re.compile(r"^## Halted for Ted — \d{4}-\d{2}-\d{2}T", re.MULTILINE)
_HALT_TAIL_BYTES = 64 * 1024


def _halt_log(record: dict, task: dict | None) -> Path | None:
    """The log run_ended_on_halt() may read for this run, or None.

    A run logging directly in LAUNCH_DIR: its own `log_path`. A fixer run
    (`dispatcher-fixer`, vikunja#1748): it logs to ~/.pm2/logs, so the path is rebuilt from
    its `pre_audit` task's checked fields (check_fixer_task, fixer_log_path), never taken from
    the record, and the record must name that same file. Any other location is not read: the
    record is a same-uid file, and its `log_path` must not pick which file counts as a halt.
    """
    log_path = record.get("log_path")
    if not isinstance(log_path, str):
        return None
    path = Path(log_path)
    if path.parent == LAUNCH_DIR:
        return path
    if record.get("launched_by") != "dispatcher-fixer" or not isinstance(task, dict):
        return None
    try:
        task_id, agent, rnd, seq = check_fixer_task(task)
    except FixerRefused:
        return None
    expected = fixer_log_path(agent, task["build_name"], rnd, seq)
    if task_id != record.get("task_id") or path != expected:
        return None
    return expected


def run_ended_on_halt(record: dict, task: dict | None = None) -> bool:
    """True when the run's session ended its last turn on a §3 halt for Ted (audit F-01).

    A halt leaves the task `in-progress` on purpose: Ted answers in the CloudCLI session and
    the work goes on under the same task. Sweeping it to `failed`, which task-queue-mcp treats
    as terminal, would strand that work and tell the agent waiting on the task that it failed.

    `claude -p` writes only the final message to the run's log, and §3 item 5 makes that
    message the halt section, so the log's tail is the evidence. The log is a same-uid file
    (vikunja#1193): a false True only leaves a task `in-progress`, as before the sweep
    existed, and never closes one. Only a regular file directly in LAUNCH_DIR is read, or a
    fixer run's one fixed log under ~/.pm2/logs (_halt_log).
    """
    path = _halt_log(record, task)
    if path is None:
        return False
    # One open, checked on the fd: a check by path and then an open would follow a link or
    # block the tick on a FIFO swapped in between.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError):
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        os.lseek(fd, max(0, st.st_size - _HALT_TAIL_BYTES), os.SEEK_SET)
        tail = os.read(fd, _HALT_TAIL_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return False
    finally:
        os.close(fd)
    return _HALT_HEADING_RE.search(tail) is not None


def sweep_dead_runs(dead: list[dict]) -> None:
    """Move each dead run's task out of `in-progress`, if it is still sitting there.

    Evidence-gated on purpose, and this is the part that keeps it away from the existing
    backlog: a task is only swept if a run record says a session was launched for it and
    that session is gone. The 13 `in-progress` and 29 `approved` tasks that predate this
    build have no run record, so nothing here can reach them — they are reported to the
    operator by hand (see plan Phase 4.3), never bulk-closed.
    """
    for record in dead:
        task_id = record.get("task_id")
        if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
            continue
        task = find_task_by_id(task_id)
        if not task or task.get("status") != "in-progress":
            continue
        target_agent = task.get("target_agent", "")
        if run_ended_on_halt(record, task):
            log.info(
                f"Not sweeping {task_id[:8]}: run {record.get('run_id')} ended on a halt for "
                "Ted, and the task stays in-progress until he answers"
            )
            continue
        outcome = run_outcome_text(record)
        if outcome == "exit 0":
            # A clean exit is still a sweep: the session ended without closing its task.
            outcome = "exited 0 without closing its task"
        # Written by run_wrap into a same-uid file, and this note lands in task history: an
        # int or nothing (OE-16).
        child_pid = record.get("child_pid")
        if not isinstance(child_pid, int) or isinstance(child_pid, bool):
            child_pid = None
        note = (
            f"Swept by the dispatcher: run {record.get('run_id')} ended with its task still "
            f"in-progress: {outcome} (agent {record.get('agent')}, pid "
            f"{record.get('pid')}, child pid {child_pid}, started "
            f"{record.get('started')}, ended {record.get('ended')}). "
            f"Log: {record.get('log_path')}"
        )
        if not control_api_update(task_id, "failed", note, target_agent):
            continue
        log.info(f"Swept {task_id[:8]} in-progress → failed (run {record.get('run_id')} died)")
        # NO bus_log here since v1.5.0. The close went through task-queue-mcp's API, and
        # task-queue-mcp emits `task.failed` for every write it makes, with actor and
        # on_behalf_of. Emitting it here too would count the failure twice. The run that
        # died is named by `run.ended`, which reap_runs emitted when it closed the record.


# --- Headless agent launch ---
def launch_agent_headless(
    task: dict, path: Path | None = None, *, launched_by: str = "dispatcher"
) -> bool:
    """Launch the target agent headlessly via claude -p. True if a session was started.

    `path` is the task's queue file, where a refusal is recorded. Without it the refusal
    used to be written to `<task id>.yml`, a second file beside the real one (whose name
    is `<date>-<time>-<id8>.yml`), which left the original `approved` with no session.

    Passes FORGE_WORKFLOW_MODE into the subprocess environment so that child
    tasks submitted by the launched agent can inherit the parent's workflow_mode
    (FIX: TQMCP-2 — workflow_mode not propagated to child tasks by dispatcher).
    Agents should read FORGE_WORKFLOW_MODE when calling submit_task and pass it
    as workflow_mode if they do not have an explicit override.
    """
    target = task.get("target_agent", "")
    fail_path = path or TASK_QUEUE_DIR / f"{task.get('id', 'unknown')}.yml"
    project_dir = AGENT_PROJECT_DIRS.get(target)
    if project_dir is None:
        handle_routing_failure(
            fail_path,
            task,
            f"Unknown agent for headless launch: {target!r}",
        )
        return False
    if not project_dir.is_dir():
        handle_routing_failure(
            fail_path,
            task,
            f"Project dir missing: {project_dir}",
        )
        return False
    task_id = task.get("id", "unknown")
    if not TASK_ID_RE.fullmatch(task_id):
        task_id = "invalid-id"
    # SECURITY[resolved]: summary removed from prompt to prevent prompt injection.
    # Agent discovers task content via task-queue tools using task_id.
    # Audit: 2026-05-29/forge-build-workflow-infra-2026-05.
    workflow_mode = task.get("workflow_mode", "semi-auto")
    # PROPAGATION SITE 1 of 3 — the env var the launched agent reads and passes back to
    # submit_task. Downgraded, not copied: see child_workflow_mode(). The task's OWN mode
    # is what still gets logged below, because that is what the operator chose; this is
    # what its children will get.
    inherited_mode = child_workflow_mode(workflow_mode)
    # Minted before the env is built and before Popen, because it travels IN that env.
    run_id = str(uuid.uuid4())
    # Build env: inherit the running process env, layer in the target agent's
    # own .env (SCOPED_MCP_BEARER_TOKEN etc. — SMCP-28), then inject FORGE_WORKFLOW_MODE.
    # SECURITY[control]: workflow_mode is validated against VALID_WORKFLOW_MODES in task-queue-mcp
    # before reaching the dispatcher; we accept only the stored value, never user-supplied input.
    # SECURITY[deferred]: dict(os.environ) is a broad passthrough, not an explicit allowlist —
    # any var in the dispatcher's own process env reaches every headlessly launched agent.
    # Target: refactor alongside the instant-clone agent pool work. Audit: 2026-07-12/
    # dispatcher-auth-and-notify-2026-07 F-1. Ticket: MDISP-4.
    # Narrowed by scrub_child_env(): SCOPED_MCP_ALERT_* is dropped (vikunja#1685).
    child_env = dict(os.environ)
    run_as = AGENT_RUN_AS.get(target)
    if run_as is None:
        child_env.update(load_agent_env(target))
        scrub_child_env(child_env)
    child_env["FORGE_WORKFLOW_MODE"] = inherited_mode
    # The run's identity, in the child, so a Langfuse trace can be joined back to the
    # task that paid for it — "what did this build cost" has been unanswerable purely
    # because nothing downstream ever learned which task it was serving.
    child_env["FORGE_RUN_ID"] = run_id
    child_env["FORGE_TASK_ID"] = task_id
    # shared-build-review Step 0 works a return without Ted only when this says the
    # dispatcher started the session for it (audit R2-01): FORGE_TASK_ID alone is also set
    # by the CloudCLI plugin's Start, which is Ted's choice. Never inherited.
    # The same holds for `crossagent` (build-loop-autostart-2026-12 p4): the agents' Session
    # Start trusts it as "the dispatcher started this deploy/fix task unattended".
    child_env.pop("FORGE_LAUNCH_KIND", None)
    launch_kind_env = _LAUNCH_KIND_ENV.get(launched_by)
    if launch_kind_env is not None:
        child_env["FORGE_LAUNCH_KIND"] = launch_kind_env
    # SMCP-28 fail-loud guard: .mcp.json's ${VAR} header interpolation only
    # supports bare $VAR/${VAR} (no bash :?/:- operators), so an unresolved
    # bearer token fails silently as a 401 deep inside the launched session
    # instead of here. Catch it before spawning a session doomed to have no
    # scoped-mcp tools.
    prompt = f"You have a pending task (id={task_id}). Check your task queue and proceed."

    if run_as is None:
        if not child_env.get("SCOPED_MCP_BEARER_TOKEN"):
            handle_routing_failure(
                fail_path,
                task,
                f"SCOPED_MCP_BEARER_TOKEN unresolved for agent '{target}' — "
                f"refusing headless launch",
            )
            return False
        # SMCP-29 auth guard: don't launch a session that will just print
        # "Not logged in" — fail loud and alert instead.
        if not anthropic_creds_usable(child_env):
            alert_auth_blocked(target, task_id)
            handle_routing_failure(
                fail_path,
                task,
                f"No usable Anthropic credential (OAuth expired / no "
                f"ANTHROPIC_API_KEY) — refusing headless launch for '{target}'",
            )
            return False
        argv = ["claude", "-p", "--dangerously-skip-permissions", prompt]
    else:
        # Run-as agent. The two guards above are deliberately skipped rather
        # than adapted: both inspect child_env, and for a run-as agent the
        # credentials are not in child_env by design — the launcher sources
        # them as the target user from a file this process cannot read. Running
        # them here would fail every launch for the one agent whose isolation
        # is working correctly.
        #
        # The launcher performs the equivalent fail-loud checks itself
        # (SCOPED_MCP_BEARER_TOKEN, TASK_QUEUE_TOKEN, GITHOST_MCP_AUTH_TOKEN,
        # CLAUDE_CODE_OAUTH_TOKEN, all `: "${VAR:?}"`-guarded by name). What is
        # NOT covered there is the launcher itself going missing — an
        # undeployed script would surface as an uncaught FileNotFoundError from
        # Popen and kill the tick for every other agent too.
        run_user, launcher = run_as
        if not os.access(launcher, os.X_OK):
            handle_routing_failure(
                fail_path,
                task,
                f"Launcher missing or not executable for run-as agent '{target}': {launcher} "
                f"— deploy it with forge-scripts-deploy.sh",
            )
            return False
        # sudo resets the environment, so FORGE_WORKFLOW_MODE cannot be passed
        # through child_env here; the launcher takes it as a validated flag and
        # re-exports it. Setting it on the sudo command line instead would need
        # a SETENV tag in sudoers, which widens that rule for no gain.
        #
        # PROPAGATION SITE 2 of 3. Because the launcher re-exports this flag verbatim as
        # FORGE_WORKFLOW_MODE, it is the same channel as site 1 and takes the same
        # downgrade — passing the parent mode here would leave the one run-as agent
        # (steward, which is precisely the agent #533 is about) as the only one whose
        # children did not inherit correctly.
        argv = [
            "sudo",
            "-n",
            "-u",
            run_user,
            launcher,
            "--workflow-mode",
            inherited_mode,
        ]
        # PROPAGATION SITE for the run identity, and the reason it is conditional: sudo
        # scrubs the environment, so unlike every other agent the run-as agent cannot be
        # handed FORGE_RUN_ID through child_env — a flag is the only channel. See
        # launcher_accepts() for why an undeployed launcher must not be assumed to have
        # learned it.
        if launcher_accepts(launcher, "--run-id"):
            argv += ["--run-id", run_id, "--task-id", task_id]
        else:
            log.warning(
                f"Deployed launcher {launcher} does not accept --run-id; launching "
                f"{target} without a run identity in its environment. The run record is "
                f"still written. Redeploy host-forge-scripts to close this."
            )
        argv += ["--", prompt]

    # One launch-log destination, shared with the CloudCLI task-queue plugin
    # (task-queue-plugin-repair-2026-08 Phase 3). This used to be
    # ~/.pm2/logs/agent-launch-<agent>-<task8>.log while the plugin wrote
    # ~/.claude/comms/artifacts/task-launches/<taskId>.log — two destinations for one
    # concept, so no consumer could list "the launches" without knowing both.
    #
    # ~/.claude/comms is the side both can read: it is already in the plugin's
    # PREVIEW_ALLOWED_PREFIXES, whereas ~/.pm2/logs is not and must not be added — that
    # prefix covers every PM2 service log on the host, which would make the plugin's
    # file-preview endpoint a reader of all of them.
    LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LAUNCH_DIR / launch_log_name(target, task_id)
    # Under run_wrap, like every launcher (1.8.0). For a run-as agent the whole sudo argv is
    # wrapped: the wrapper runs as this user, and the code it records is sudo's, which is
    # the launcher's.
    with open(log_file, "a") as lf:
        proc = subprocess.Popen(
            wrap_argv(LAUNCH_DIR / run_record_name(target, task_id), run_id, argv),
            cwd=str(project_dir),
            stdout=lf,
            stderr=lf,
            env=child_env,
        )
    write_run_record(
        run_id=run_id,
        task_id=task_id,
        agent=target,
        launched_by=launched_by,
        pid=proc.pid,
        log_path=log_file,
        workflow_mode=workflow_mode,
        run_as_user=run_as[0] if run_as else None,
        launcher=run_as[1] if run_as else None,
        build_name=task.get("build_name"),
    )
    log.info(
        f"Headless launch: {target} (pid={proc.pid}) task={task_id[:8]} run={run_id[:8]} "
        f"workflow_mode={workflow_mode} child_workflow_mode={inherited_mode}"
    )
    return True


# --- Temporal workflow launch ---
# SECURITY[control]: workflow_type allowlisted before subprocess invocation.
# Audit: 2026-06-02/temporal-workflow-trigger-2026-06.
ALLOWED_WORKFLOW_TYPES = {"BuildPipelineWorkflow", "BuildPlanWorkflow"}


def launch_temporal_workflow(path: Path, task: dict) -> bool:
    """Submit a Temporal workflow for a task_type=workflow task.

    Returns True on success, False on failure (failure already handled via
    handle_routing_failure before returning).
    """
    payload = task.get("payload", {})
    workflow_type = payload.get("workflow_type", "BuildPipelineWorkflow")
    if workflow_type not in ALLOWED_WORKFLOW_TYPES:
        handle_routing_failure(
            path,
            task,
            f"Unknown workflow_type: {workflow_type!r} (allowed: {ALLOWED_WORKFLOW_TYPES})",
        )
        return False
    task_id = task.get("id", "unknown")
    if not TASK_ID_RE.fullmatch(task_id):
        task_id = "invalid-id"
    plan_name = payload.get("plan_name", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-]*", plan_name):
        handle_routing_failure(
            path, task, f"Invalid plan_name for workflow submission: {plan_name!r}"
        )
        return False
    workflow_id = f"{plan_name}-{task_id[:8]}"
    input_json = json.dumps(
        {
            "plan_name": plan_name,
            **{
                k: v
                for k, v in payload.items()
                if k not in ("workflow_type", "plan_name", "task_token")
            },
        }
    )
    log_file = Path.home() / ".pm2" / "logs" / f"temporal-start-{task_id[:8]}.log"
    try:
        with open(log_file, "a") as lf:
            result = subprocess.run(
                [str(TEMPORAL_START_SCRIPT), workflow_type, workflow_id, input_json],
                stdout=lf,
                stderr=lf,
                timeout=30,
            )
        if result.returncode != 0:
            handle_routing_failure(
                path, task, f"temporal-workflow-start.sh exited {result.returncode}"
            )
            return False
        log.info(f"Temporal workflow started: {workflow_type} id={workflow_id} task={task_id[:8]}")
        return True
    except subprocess.TimeoutExpired:
        handle_routing_failure(path, task, "temporal-workflow-start.sh timed out (30s)")
        return False


# --- Dead-letter queue ---
def _link_into_dead_letters(src: Path, name: str) -> Path:
    """Hard-link src into dead-letters/ under `name`, or `<stem>.<n><suffix>` if that is
    taken. os.link fails rather than replaces, so an earlier dead letter with the same
    name is never overwritten (FW-09), and there is no exists-then-write window."""
    stem, suffix = os.path.splitext(name)
    for n in range(100):
        dest = DEAD_LETTER_DIR / (name if n == 0 else f"{stem}.{n}{suffix}")
        try:
            os.link(src, dest, follow_symlinks=False)
        except FileExistsError:
            continue
        return dest
    raise FileExistsError(f"no free dead-letter name for {name}")


def move_to_dead_letter(
    path: Path,
    task: dict,
    reason: str,
    outcome: str = "failed after max retries",
    alert: bool = True,
) -> None:
    """Move a permanently failed task to the dead-letters directory and alert.

    `alert=False` for the quarantine path, which sends one summary alert per tick instead.
    """
    DEAD_LETTER_DIR.mkdir(exist_ok=True)
    task["failed_reason"] = {
        "timestamp": now_iso(),
        "reason": reason,
        "retry_count": task.get("retry_policy", {}).get("retry_count", 0),
    }
    tmp = DEAD_LETTER_DIR / f".{path.stem}.dead-letter.tmp"
    atomic_write(tmp, task)
    try:
        dest = _link_into_dead_letters(tmp, path.name)
    finally:
        tmp.unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    # vikunja#557: seventeen audits went here with one Matrix message each and no bus
    # record. High-priority in agent-bus, so it also pushes a notification.
    bus_log(
        "task.dead-lettered",
        source="dispatcher",
        summary=f"Dead-lettered: {task.get('summary', path.stem)}",
        target=task.get("target_agent"),
        artifact_path=str(dest),
        metadata=bus_metadata(task) | {"reason": str(reason)[:300]},
    )
    if not alert:
        return
    matrix_notify(
        "alerts",
        f"[dead-letter] {task.get('summary', path.stem)}",
        f"Task {task.get('id', path.stem)} {outcome}.\nReason: {reason}",
    )
    log.warning(f"{path.name}: moved to dead-letters (reason={reason})")


# --- Load manifests ---
def load_manifests() -> dict:
    """Returns dict keyed by agent name."""
    manifests = {}
    for path in MANIFEST_DIR.glob("*.yml"):
        if path.name.startswith(".") or path.stem == "example-manifest":
            continue
        try:
            data = load_yaml(path)
            name = data.get("agent_type") or data.get("name")
            if name:
                manifests[name] = data
        except Exception as e:
            log.warning(f"Failed to load manifest {path}: {e}")
    return manifests


# --- Parent task lookup ---
def find_task_by_id(task_id: str) -> dict | None:
    """Search main queue and archive for a task by UUID. Returns the task dict or None."""
    for search_path in [TASK_QUEUE_DIR, ARCHIVE_DIR]:
        for yml in search_path.glob("*.yml"):
            if yml.name.startswith(".") or yml.suffix == ".tmp":
                continue
            try:
                t = load_yaml(yml)
                if t.get("id") == task_id:
                    return t
            except Exception:
                continue
    return None


# --- Auto-routing for target_agent: auto ---
def find_agent(task: dict, manifests: dict) -> str | None:
    """Match task_type + scope to an agent. Returns agent name or None."""
    task_type = task.get("task_type")
    for name, m in manifests.items():
        caps = m.get("capabilities", [])
        hosts = m.get("scope", {}).get("hosts", [])
        if task_type in caps and ("all" in hosts or "forge" in hosts):
            return name
    for name, m in manifests.items():
        if task_type in m.get("capabilities", []):
            return name
    return None


# --- Phase 1: Process submitted tasks ---
# --- Shared dispatch steps ---
#
# Lifted out of process_submitted and process_routing_failed, and called by both. The
# approval decision and request_approval used to be process_submitted's alone, which is how
# the retry came to launch a task whose approval decision never ran.


def approval_decision(
    path: Path, task: dict, target_agent: str, manifests: dict
) -> tuple[bool, str, str, str]:
    """Whether the operator must approve this task: (needs_approval, reason, risk, max_auto).

    The one copy, read by both passes. process_submitted parks a `target_agent: auto` task
    that find_agent can't resolve before this runs, so the routing-failed retry has to run
    it too once the target resolves; without it, `requires_approval` and the risk ladder
    were skipped for exactly those tasks.

    Precedence: `bypass_approval`, then an explicit `requires_approval`, then the target
    manifest's `auto_approved` and `needs_approval` lists, then the `max_auto_risk` ceiling.
    The queue's submit tool stores `requires_approval` on every task (`false` unless the
    caller asked), so for a task submitted that way the explicit value decides, and the
    lists and the ceiling apply only to a task file that leaves the field out.
    """
    manifest = manifests.get(target_agent)
    risk = task.get("risk_level", "low")

    # Determine max auto risk from manifest
    if manifest:
        max_auto = manifest.get("max_auto_risk", "low")
    else:
        max_auto = "low"
        log.warning(f"{path.name}: no manifest for agent '{target_agent}', defaulting to low")

    source_agent = task.get("submitted_by") or task.get("source_agent", "")
    interaction_perms = (manifest or {}).get("interaction_permissions", {})
    auto_approved_agents = interaction_perms.get("auto_approved", [])
    needs_approval_agents = interaction_perms.get("needs_approval", [])

    bypass = task.get("bypass_approval", False)
    explicit_approval = task.get("requires_approval")

    if bypass:
        needs_approval = False
        approval_reason = "bypass_approval=true (system override)"
    elif explicit_approval is True:
        needs_approval = True
        approval_reason = "requires_approval=true (explicit)"
    elif explicit_approval is False:
        needs_approval = False
        approval_reason = "requires_approval=false (explicit)"
    elif source_agent and source_agent in auto_approved_agents:
        needs_approval = False
        approval_reason = f"source '{source_agent}' in target manifest auto_approved list"
    elif source_agent and source_agent in needs_approval_agents:
        needs_approval = True
        approval_reason = f"source '{source_agent}' in target manifest needs_approval list"
    elif risk not in RISK_ORDER or max_auto not in RISK_ORDER:
        # A level the rank map doesn't know asks the operator. It used to rank as `low`
        # (`.get(level, 0)`), so a `critical` task auto-approved under a `low` ceiling. The
        # text is fixed: both values are written by an agent or a manifest, not by us.
        needs_approval = True
        approval_reason = "unrecognised risk_level or max_auto_risk (fallback, fail closed)"
    else:
        needs_approval = RISK_ORDER[risk] > RISK_ORDER[max_auto]
        approval_reason = f"risk={risk} vs max_auto_risk={max_auto} (fallback)"

    if task.get("task_type") == "pre_audit":
        # A fixer never goes to the operator-approval pipeline: an approval there would
        # leave it `approved` with none of launch_fixer's checks run, the state the
        # launcher exists to prevent (IV-81). launch_fixer is its gate, and it refuses
        # requires_approval itself.
        needs_approval = False
        approval_reason = "pre_audit: checked by launch_fixer"
    elif task.get("task_type") == "fixcheck":
        # Nor does a fixcheck: an operator approval would skip the verdict check.
        # check_fixcheck_task refuses requires_approval, and READY is the approval.
        needs_approval = False
        approval_reason = "fixcheck: launched on a READY verdict"

    return needs_approval, approval_reason, risk, max_auto


def request_approval(
    path: Path,
    task: dict,
    risk: str,
    max_auto: str,
    approval_reason: str,
    target_agent: str,
) -> None:
    """Park a task in pending-approval and tell the operator it is waiting.

    The order is load-bearing: the queue file is written before anything announces the
    state. A crash between the two leaves a task an operator can still find, rather than
    an approval request pointing at a task still on disk as `submitted`.
    """
    from_status = task.get("status")
    task["status"] = "pending-approval"
    append_history(task, "pending-approval", "dispatcher", f"Needs approval: {approval_reason}")
    atomic_write(path, task)
    # Was `task.dispatched` "Dispatched for approval" until v1.5.0: the task had not been
    # dispatched anywhere, it was waiting for the operator. Any consumer filtering on
    # `task.dispatched` before then was counting approvals as launches.
    bus_log(
        "task.pending-approval",
        source="dispatcher",
        summary=f"Awaiting approval: {task.get('summary', path.stem)}",
        target=target_agent,
        artifact_path=str(path),
        metadata=bus_metadata(task, from_status=from_status, to_status="pending-approval"),
    )
    log.info(f"{path.name}: → pending-approval (risk={risk}, max_auto={max_auto})")
    matrix_notify(
        "approvals",
        f"[APPROVAL NEEDED] {task.get('summary', path.stem)}",
        f"Source: {task.get('source_agent')} | Type: {task.get('task_type')} "
        f"| Risk: {risk} | Agent: {target_agent}\n"
        f"`task-approve {task.get('id', path.stem)}`",
    )


# The launch kinds that hold a task for Ted: approved, nothing launched, a notice posted.
HELD_LAUNCHES = frozenset({"return-hold", "crossagent-hold"})


def approve_and_write(path: Path, task: dict, note: str, metadata: dict | None = None) -> None:
    """Mark a task approved, record why in its history, persist it, and say so on the bus.

    The ONE place the dispatcher writes `approved`, and the event is emitted here, right
    after the write. It used to be emitted near the end of process_submitted's success
    path, so every branch that `continue`d first — a Temporal launch, a refused audit
    launch — wrote `approved` with no event, and the routing-failed retry path never
    emitted one at all.

    `metadata` adds fields to the event. A security return passes return_metadata(), a
    crossagent task crossagent_metadata(). A held one (`launch: return-hold` or
    `crossagent-hold`) then gets a second event, `task.held` (agent-bus 0.8.0,
    vikunja#1740). `task.approved` records the status change, and every
    status-flow query reads it. `task.held` records the decision, so it carries the same
    return fields and no `from_status`/`to_status`: the coverage check matches events to
    queue history by `(task_id, to_status)`, and one write must match one event.
    """
    from_status = task.get("status")
    task["status"] = "approved"
    append_history(task, "approved", "dispatcher", note)
    atomic_write(path, task)
    bus_log(
        "task.approved",
        source="dispatcher",
        summary=task.get("summary", path.stem),
        target=task.get("target_agent"),
        artifact_path=str(path),
        metadata=bus_metadata(task, from_status=from_status, to_status="approved", extra=metadata),
    )
    if metadata is not None and metadata.get("launch") in HELD_LAUNCHES:
        bus_log(
            "task.held",
            source="dispatcher",
            summary=f"Held for Ted: {task.get('summary', path.stem)}",
            target=task.get("target_agent"),
            artifact_path=str(path),
            metadata=bus_metadata(task, extra=metadata),
        )


def return_metadata(task: dict, kind: str, reason: str | None) -> dict:
    """The task.approved fields for a security return: what was decided and on what.

    The hold reason's text is not carried, only which rule held it: an operator_hold is
    security-written free text, and bus metadata is a fixed set of short fields.
    """
    md: dict = {"launch": kind}
    if reason is not None:
        if reason == _MALFORMED:
            md["hold_rule"] = "malformed"
        elif reason.startswith("security hold"):
            md["hold_rule"] = "operator_hold"
        elif reason == _ROUND_UNAVAILABLE:
            # Not the rule: the script couldn't answer (audit F-01). Kept apart so a query or a
            # later session can tell an outage from a round-ceiling decision.
            md["hold_rule"] = "round_unavailable"
        else:
            md["hold_rule"] = "round_ceiling"
    outcome = task.get("audit_outcome")
    if isinstance(outcome, dict):
        severity = outcome.get("severity_max")
        if isinstance(severity, str) and severity in AUDIT_OUTCOME_SEVERITIES:
            md["severity_max"] = severity
        count = outcome.get("finding_count")
        if type(count) is int and 0 <= count <= FINDING_COUNT_MAX:
            md["finding_count"] = count
    return md


def crossagent_metadata(kind: str) -> dict:
    """The task.approved fields for a crossagent task. The only hold rule is the cap."""
    md: dict = {"launch": kind}
    if kind == "crossagent-hold":
        md["hold_rule"] = "launch_cap"
    return md


def mark_return_hold(task: dict, reason: str | None) -> None:
    """Put the hold on the record itself, before the write that approves the task.

    `return_hold.rule` is how a later session tells a held return from one it may work
    without Ted (shared-build-review Step 0, audit F-01), and `notified` is how the next tick
    knows the [INPUT NEEDED] notice never went out (audit F-02). Both are fixed vocabulary;
    the reason's text stays in the history note.
    """
    task["return_hold"] = {
        "rule": return_metadata(task, "return-hold", reason or _MALFORMED)["hold_rule"],
        "notified": False,
    }


def mark_crossagent_hold(task: dict) -> None:
    """The crossagent counterpart of mark_return_hold(): the agents' Session Start reads it."""
    task["crossagent_hold"] = {"rule": "launch_cap", "notified": False}


@contextlib.contextmanager
def _queue_task_lock(task_id: str):
    """task-queue-mcp's per-task flock, `<queue>/.locks/<id>.lock` (its `_task_lock`).

    update_task holds it across its read and its rename, so a write made under it cannot
    land between a claim's read and the claim's write (audit R2-03). The container mounts
    this queue directory, so both sides lock the same file. Callers pass a TASK_ID_RE id.

    BOUNDED, for the reason run_wrap.record_lock is. The container and every same-uid agent
    can open this file, so a blocking flock would let one holder (a container paused in
    update_task, a stray `flock ... sleep`) hang every tick for good, with cron starting a
    new one every two minutes. It polls against run_wrap.LOCK_TIMEOUT_SECONDS and raises
    TimeoutError, an OSError, which every caller treats as a failed write for that task.
    """
    lock_dir = TASK_QUEUE_DIR / ".locks"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    # No O_TRUNC and no link-following: a link planted at the lock path is refused (the
    # caller logs it as a failed write), never written through. A FIFO or device there is
    # refused before it is opened (lstat), and O_NONBLOCK keeps one swapped in from hanging
    # the tick.
    lock_path = lock_dir / f"{task_id}.lock"
    with contextlib.suppress(FileNotFoundError):
        if not stat.S_ISREG(os.lstat(lock_path).st_mode):
            raise OSError(f"{lock_path.name} is not a regular file")
    fd = os.open(
        lock_path,
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{lock_path.name} is not a regular file")
        # Read at call time, not import time, so the one value stays run_wrap's.
        timeout = run_wrap.LOCK_TIMEOUT_SECONDS
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{lock_path.name} held for over {timeout}s") from None
                time.sleep(run_wrap.LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class HoldKind(NamedTuple):
    """One kind of held task: where its hold lives on the record, and how it is announced.

    A security return (`return_hold`) and a crossagent task (`crossagent_hold`) share one
    notify, re-notify and escalate path (build-loop-autostart-2026-12 p4). They differ only
    in these fields.
    """

    field: str  # the record field holding {rule, notified, attempts?, escalated?}
    what: str  # how the #alerts text names the task, fixed text
    eligible: Callable[[dict], bool]  # re-notify reads only tasks this accepts
    reason: Callable[[dict], str]  # the reason a re-post gives
    notice: Callable[[dict, str], bool]  # posts the [INPUT NEEDED] notice


def _update_hold(path: Path, task_id: str, field: str, change) -> dict | None:
    """Apply change() to the stored hold in `field`, under the task's lock.

    Re-reads the file and writes only if it is still the same task, still `approved` and
    still held, so a claim made while the notice was posting is never put back to
    `approved` (FW-37), and no claim can land between this read and this write (R2-03).
    Returns the updated hold, or None when there was nothing to update. A failed write
    raises.
    """
    with _queue_task_lock(task_id):
        current = load_yaml(path)
        if not (
            isinstance(current, dict)
            and current.get("id") == task_id
            and current.get("status") == "approved"
            and isinstance(current.get(field), dict)
        ):
            return None
        change(current[field])
        atomic_write(path, current)
        return current[field]


def _hold_attempts(hold: dict) -> int:
    n = hold.get("attempts")
    return n if type(n) is int and 0 <= n < 1_000_000 else 0


def _hold_target(task: dict) -> str:
    target = task.get("target_agent")
    return target if isinstance(target, str) and _AGENT_NAME_RE.fullmatch(target) else "?"


def _held_since_seconds(task: dict) -> float | None:
    """Seconds since the dispatcher approved (and so held) the task, from its history.

    The latest dispatcher `approved` entry. None when there is none or it can't be read.
    """
    history = task.get("history")
    if not isinstance(history, list):
        return None
    for entry in reversed(history):
        if not isinstance(entry, dict):
            continue
        if entry.get("status") != "approved" or entry.get("actor") != "dispatcher":
            continue
        try:
            at = datetime.fromisoformat(str(entry.get("timestamp", "")))
        except (ValueError, TypeError):
            return None
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        return (datetime.now(UTC) - at).total_seconds()
    return None


# The uncounted-failure alert (#1738 R3-02(a)): when the queue can't be written, the
# `attempts` count can't move, so the hold's age decides instead. The threshold matches
# HOLD_NOTIFY_ESCALATE_AFTER failed ticks of 2 minutes. Nothing can be recorded either, so
# the alert repeats: it goes out on the ticks whose age falls in the first
# HOLD_UNCOUNTED_ALERT_SLOT seconds of each HOLD_UNCOUNTED_REALERT period past the
# threshold. The slot is 1.5 ticks wide, so every period gets one or two alerts.
HOLD_UNCOUNTED_ESCALATE_SEC = HOLD_NOTIFY_ESCALATE_AFTER * 120
HOLD_UNCOUNTED_REALERT_SEC = 3600
HOLD_UNCOUNTED_ALERT_SLOT = 180


def _alert_uncounted_failure(path: Path, task: dict, task_id: str, kind: HoldKind) -> None:
    """Tell #alerts about a failing notice that can't be counted, by the hold's age."""
    age = _held_since_seconds(task)
    if age is None:
        log.warning(f"{path.name}: hold age unreadable; uncounted failure not escalated")
        return
    past = age - HOLD_UNCOUNTED_ESCALATE_SEC
    if past < 0 or past % HOLD_UNCOUNTED_REALERT_SEC >= HOLD_UNCOUNTED_ALERT_SLOT:
        return
    matrix_notify(
        "alerts",
        f"[hold notice failing] task {task_id[:8]}",
        f"The [INPUT NEEDED] post for {kind.what} for {_hold_target(task)} "
        f"(task {task_id[:8]}) to #{HOLD_NOTIFY_ROOM} has been failing for "
        f"{int(age // 60)} min, and the task queue can't be written, so the failures aren't "
        f"counted. Check the room name, the bot's membership and the queue directory. The "
        f"dispatcher keeps retrying and repeats this alert about once an hour.",
    )


def _note_failed_hold_post(path: Path, task: dict, task_id: str, kind: HoldKind) -> None:
    """Count a failed post, and past HOLD_NOTIFY_ESCALATE_AFTER say so once in #alerts.

    Without this a notice that can never go out (a room the bot isn't in, matrix-mcp down)
    is retried every tick with only a log line, and the task stays held unannounced (audit
    R2-02). The alert is fixed text plus checked values; `escalated` is set only once it is
    delivered, so a failed alert is tried again next tick too. When the count itself can't
    be written, the hold's age decides (#1738 R3-02(a), _alert_uncounted_failure()).
    """

    def bump(hold: dict) -> None:
        hold["attempts"] = _hold_attempts(hold) + 1

    try:
        hold = _update_hold(path, task_id, kind.field, bump)
    except Exception as e:
        log.warning(f"{path.name}: hold notice failure not counted ({type(e).__name__})")
        _alert_uncounted_failure(path, task, task_id, kind)
        return
    if hold is None or hold.get("escalated") is True:
        return
    attempts = _hold_attempts(hold)
    if attempts < HOLD_NOTIFY_ESCALATE_AFTER:
        return
    if not matrix_notify(
        "alerts",
        f"[hold notice failing] task {task_id[:8]}",
        f"The [INPUT NEEDED] post for {kind.what} for {_hold_target(task)} "
        f"(task {task_id[:8]}) to #{HOLD_NOTIFY_ROOM} is failing: {attempts} failed attempts "
        f"since it was last delivered. Check the room name and the bot's membership. "
        f"The dispatcher keeps retrying.",
    ):
        return

    def escalated(hold: dict) -> None:
        hold["escalated"] = True

    try:
        _update_hold(path, task_id, kind.field, escalated)
    except Exception as e:
        log.error(f"{path.name}: failing-notice alert delivered; not recorded ({type(e).__name__})")


def post_hold(path: Path, task: dict, reason: str, kind: HoldKind) -> bool:
    """Post the hold notice and, once it is out, record that on the task.

    A failed post leaves `notified: false`, and renotify_holds() tries again on every tick
    until it goes out or someone picks the task up. Nothing else announces a held task, so
    a post that is lost once must not be lost for good. Failures since the last delivered
    post are counted, and past a threshold #alerts is told once (audit R2-02); a delivered
    post resets the count (R3-02). A task whose id fails TASK_ID_RE is posted once and never
    retried: no lock path can be built from it, so nothing about it is recorded.
    """
    task_id = task.get("id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        # No lock path can be built from it; renotify skips such a file, so this post is
        # the only one (R3-02).
        kind.notice(task, reason)
        log.error(f"{path.name}: hold notice for a task with no valid id; posted once, not retried")
        return False
    if not kind.notice(task, reason):
        log.warning(f"{path.name}: hold notice not delivered; retrying next tick")
        _note_failed_hold_post(path, task, task_id, kind)
        return False

    # The post is a network call: Ted may have claimed the task meanwhile. Only the flag
    # is set, on what is stored now, never on the copy read before the post.
    def delivered(hold: dict) -> None:
        hold["notified"] = True
        hold.pop("attempts", None)  # failures since the last delivered post (R3-02)

    try:
        _update_hold(path, task_id, kind.field, delivered)
    except Exception as e:
        # Delivered, so never reported as failed. The flag stays false, so the next tick
        # posts again; that repeats only while every queue write is failing.
        log.error(
            f"{path.name}: hold notice delivered; notified flag not recorded ({type(e).__name__})"
        )
    return True


def post_return_hold(path: Path, task: dict, reason: str) -> bool:
    return post_hold(path, task, reason, RETURN_HOLD)


def post_crossagent_hold(path: Path, task: dict, reason: str) -> bool:
    return post_hold(path, task, reason, CROSSAGENT_HOLD)


def renotify_holds() -> None:
    """Re-post the notice for every held task whose notice did not go out (audit F-02).

    Only a task still `approved`, of a kind in HOLD_KINDS, with `<field>.notified` false: one
    that Ted or an agent has claimed since is left alone.
    """
    for path in sorted(TASK_QUEUE_DIR.glob("*.yml")):
        if path.name.startswith("."):
            continue
        try:
            task = load_yaml(path)
        except Exception:
            continue
        if not isinstance(task, dict) or task.get("status") != "approved":
            continue
        if not isinstance(task.get("id"), str) or not TASK_ID_RE.fullmatch(task["id"]):
            continue
        for kind in HOLD_KINDS:
            hold = task.get(kind.field)
            if not isinstance(hold, dict) or hold.get("notified") is not False:
                continue
            # Per item (OV-33): one file that raises must not stop the rest being announced.
            try:
                if not kind.eligible(task):
                    continue
                post_hold(path, task, kind.reason(task), kind)
            except Exception as e:
                log.warning(f"{path.name}: hold notice retry failed ({type(e).__name__})")


def notify_return_hold(task: dict, reason: str) -> bool:
    """Post the [INPUT NEEDED] notice for a held return to HOLD_NOTIFY_ROOM.

    Every value in it is checked or fixed text: the build name against the queue's charset,
    the id against TASK_ID_RE, the round and severity against their vocabularies. The round
    is labelled `audit_round`: the script's reason counts security rounds, which a fix-verify
    re-baseline skips, and names them as such (audit R2-01). A first post's
    reason comes from return_verdict(), which bounds and code-quotes security's text; a
    re-post's from _return_hold_reason(): fixed text for the recorded rule, or for
    operator_hold the record's text through _shown() (audit R3-02). The notice never reaches
    a launch prompt; the held task launches nothing.
    """
    build = task.get("build_name")
    if not isinstance(build, str) or not _BUILD_NAME_RE.fullmatch(build):
        build = "(no build name)"
    task_id = task.get("id")
    id8 = task_id[:8] if isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id) else "?"
    target = _hold_target(task)
    rnd = task.get("audit_round")
    rnd_text = str(rnd) if type(rnd) is int and 1 <= rnd <= FIXER_AUDIT_ROUND_MAX else "none"
    outcome = task.get("audit_outcome")
    severity = outcome.get("severity_max") if isinstance(outcome, dict) else None
    if not isinstance(severity, str) or severity not in AUDIT_OUTCOME_SEVERITIES:
        severity = "unknown"
    return matrix_notify(
        HOLD_NOTIFY_ROOM,
        f"[INPUT NEEDED] {build}",
        f"Agent: {target} | Task: {id8} | audit_round: {rnd_text} | Severity max: {severity}\n"
        f"Held: {reason}\n"
        f"Start it in CloudCLI by naming the task: a new {target} session, "
        f'"pick up task {id8}".',
    )


def notify_crossagent_hold(task: dict, reason: str) -> bool:
    """Post the [INPUT NEEDED] notice for a held crossagent task to HOLD_NOTIFY_ROOM.

    Checked or fixed text only, as in notify_return_hold(). The reason is
    crossagent_cap_reason()'s, which holds only numbers, or crossagent_verdict()'s fixed
    unreadable-records text.
    """
    build = task.get("build_name")
    if not isinstance(build, str) or not _BUILD_NAME_RE.fullmatch(build):
        build = "(no build name)"
    task_id = task.get("id")
    id8 = task_id[:8] if isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id) else "?"
    target = _hold_target(task)
    source = task.get("source_agent")
    source = source if source in CROSSAGENT_AGENTS else "?"
    task_type = task.get("task_type")
    task_type = task_type if task_type in CROSSAGENT_TYPES else "?"
    return matrix_notify(
        HOLD_NOTIFY_ROOM,
        f"[INPUT NEEDED] {build}",
        f"Agent: {target} | Task: {id8} | From: {source} | Type: {task_type}\n"
        f"Held: {reason}\n"
        f"Start it in CloudCLI by naming the task: a new {target} session, "
        f'"pick up task {id8}".',
    )


def _is_security_return(task: dict) -> bool:
    return task.get("source_agent") == AUDIT_OUTCOME_SOURCE and task.get("task_type") == "build"


# A re-posted notice names the rule the hold recorded, never a fresh answer (audit R2-02): the
# script may answer differently a tick later (an outage over, a queue file moved), and a
# re-post that re-asked it could tell Ted "malformed" about an outage hold. The script's own
# reason is in the task's history note, written at the hold.
_REPOST_ROUND_CEILING = "round decision: halt (the reason is in the task's history note)"


def _return_hold_reason(task: dict) -> str:
    hold = task.get("return_hold")
    rule = hold.get("rule") if isinstance(hold, dict) else None
    if rule == "round_unavailable":
        return _ROUND_UNAVAILABLE
    if rule == "round_ceiling":
        return _REPOST_ROUND_CEILING
    if rule == "operator_hold":
        # security's own text, filtered as at the hold; read here, not through return_verdict(),
        # which would run the script if the record's operator_hold were edited away since
        outcome = task.get("audit_outcome")
        hold_text = outcome.get("operator_hold") if isinstance(outcome, dict) else None
        if isinstance(hold_text, str):
            return f"security hold: `{_shown(hold_text) or '(no reason given)'}`"
        return "security hold"
    return _MALFORMED


RETURN_HOLD = HoldKind(
    field="return_hold",
    what="a held security return",
    eligible=_is_security_return,
    reason=_return_hold_reason,
    notice=notify_return_hold,
)
# A re-post names the cap, not a recount: the window moves, and the task stays held for Ted
# whatever the count is now.
CROSSAGENT_HOLD = HoldKind(
    field="crossagent_hold",
    what="a held cross-agent task",
    eligible=lambda task: crossagent_eligible(task, task.get("target_agent")),
    reason=lambda task: crossagent_cap_reason(CROSSAGENT_BUILD_CAP),
    notice=notify_crossagent_hold,
)
HOLD_KINDS = (RETURN_HOLD, CROSSAGENT_HOLD)


def launch_security_audit(path: Path, task: dict, *, retry: bool = False) -> bool:
    """Resolve an audit request and launch the security agent headlessly against it.

    Returns True if a session was launched. Returns False when the request could not be
    validated — in that case handle_routing_failure has already parked the task, and the
    caller must `continue` rather than fall through to its success tail.

    THIS BLOCK WAS DUPLICATED across process_submitted and process_routing_failed, and it
    had drifted. Both copies carried the build_name charset check and the
    relative_to(audit_root) containment check. Only the process_submitted copy carried the
    TASK_ID_RE guard and passed `Task ID:` in the prompt — so an audit reached by the
    routing-failed retry path launched with no task id at all, leaving the security agent
    no way to learn which queue entry to claim and close. Headlessly there is no
    session-start sweep to fall back on and build_name does not identify a task, so that
    session had no route to closing its own work. Unifying the two copies fixes it.
    `retry` now varies the log line and nothing else.

    Still no `summary` in the prompt — that was deliberately removed as a prompt-injection
    vector, and a malformed id degrades to a literal rather than reaching the prompt.
    """
    payload = task.get("payload", {})
    request_path_str = payload.get("request", "") or next(
        (r for r in (payload.get("context_refs") or []) if "audit-requests" in r), ""
    )
    build_name = (
        Path(request_path_str).parent.name
        if request_path_str
        else next(
            iter(re.findall(r"audit-requests/([a-zA-Z0-9_\-]+)", payload.get("description", ""))),
            "unknown",
        )
    )
    # SECURITY[resolved]: reject "unknown" build_name to prevent silent non-functional
    # audit launches. Audit: 2026-05-29/forge-build-workflow-infra-2026-05.
    if build_name == "unknown" or not re.fullmatch(r"[a-zA-Z0-9_\-]+", build_name):
        handle_routing_failure(
            path, task, f"Invalid or missing build_name in payload: {build_name!r}"
        )
        return False
    audit_root = (Path.home() / ".claude/comms/artifacts/audit-requests").resolve()
    request_path = (
        Path(request_path_str).expanduser().resolve()
        if request_path_str
        else (audit_root / build_name / "request.md")
    )
    # Containment: a payload-supplied `request` path is attacker-adjacent input, and
    # resolve() has already followed any symlink, so this compares real paths.
    try:
        request_path.relative_to(audit_root)
    except ValueError:
        handle_routing_failure(path, task, f"request_path outside audit-requests: {request_path}")
        return False
    # SECURITY[resolved]: verify request_path exists on disk before launching.
    # Audit: 2026-05-29/forge-build-workflow-infra-2026-05.
    if not request_path.exists():
        handle_routing_failure(path, task, f"request_path does not exist: {request_path}")
        return False
    security_project_dir = Path.home() / ".claude" / "projects" / "security"
    audit_log = Path.home() / ".pm2" / "logs" / f"security-audit-{build_name}.log"
    # SMCP-28: layer in security agent's .env (SCOPED_MCP_BEARER_TOKEN etc.)
    audit_env = dict(os.environ)
    audit_env.update(load_agent_env("security"))
    scrub_child_env(audit_env)  # no SCOPED_MCP_ALERT_* in the session (vikunja#1685)
    if not audit_env.get("SCOPED_MCP_BEARER_TOKEN"):
        handle_routing_failure(
            path,
            task,
            "SCOPED_MCP_BEARER_TOKEN unresolved for agent 'security' — "
            "refusing headless audit launch",
        )
        return False
    if not anthropic_creds_usable(audit_env):  # SMCP-29 auth guard
        alert_auth_blocked("security", task.get("id", "unknown"))
        handle_routing_failure(
            path,
            task,
            "No usable Anthropic credential (OAuth expired / no "
            "ANTHROPIC_API_KEY) — refusing headless audit launch",
        )
        return False
    audit_task_id = task.get("id", "unknown")
    if not TASK_ID_RE.fullmatch(audit_task_id):
        audit_task_id = "invalid-id"
    # THIS IS THE THIRD LAUNCHER, and it gets a run record for the same reason the other
    # two do — plus one specific to Phase 4. An audit launches headlessly even in
    # semi-auto (see the dispatch branch), which makes it the single most common kind of
    # concurrent session on this host. A concurrency cap that counted the other two and
    # not this one would be a cap in name only.
    #
    # Its log stays at ~/.pm2/logs/security-audit-<build>.log, keyed by build name, which
    # is what an operator chasing an audit actually knows. So the record lives in the
    # launch directory with `log_path` pointing out of it; the plugin's reader was taught
    # to render that case rather than the log being relocated to suit the reader.
    audit_run_id = str(uuid.uuid4())
    audit_env["FORGE_RUN_ID"] = audit_run_id
    audit_env["FORGE_TASK_ID"] = audit_task_id
    audit_argv = [
        "claude",
        "-p",
        "--dangerously-skip-permissions",
        f"Run security audit for build: {build_name}. "
        f"Task ID: {audit_task_id}. "
        f"Request at: {request_path}",
    ]
    with open(audit_log, "a") as audit_log_fh:
        proc = subprocess.Popen(
            wrap_argv(
                LAUNCH_DIR / run_record_name("security", audit_task_id), audit_run_id, audit_argv
            ),
            cwd=str(security_project_dir),
            stdout=audit_log_fh,
            stderr=audit_log_fh,
            env=audit_env,
        )
    write_run_record(
        run_id=audit_run_id,
        task_id=audit_task_id,
        agent="security",
        launched_by="dispatcher-audit",
        pid=proc.pid,
        log_path=audit_log,
        workflow_mode=task.get("workflow_mode", "semi-auto"),
        build_name=task.get("build_name"),
    )
    suffix = "— routing-failed retry" if retry else f"log={audit_log}"
    log.info(
        f"{path.name}: headless audit launched for {build_name} "
        f"(pid={proc.pid}, run={audit_run_id[:8]}) {suffix}"
    )
    return True


# --- The fixer launcher (audit-fixer-2026-11 p2) ---------------------------------------
#
# THE FOURTH LAUNCHER. A build agent finishes a build, writes a handoff file and queues a
# `pre_audit` task to itself; this launches a fresh session of that agent to run the
# pre-audit loop (shared-build-fixer). Modelled on launch_security_audit, with more
# checks, because the input it trusts is weaker:
#
#   - The handoff path is BUILT from the task's validated build_name, audit_round and
#     handoff_seq, never read from the payload. There is no path input to contain.
#   - ~/.claude/comms is writable by every agent (`write: all` in workspace-policy.yml),
#     so a file sitting at the built path proves nothing about who wrote it. Its front
#     matter must name this task's build, round, seq and agent, and a live `build` task of
#     that build addressed to that agent.
#   - The plan's **Repos:** line, found by build_name under build-plans/ and never by a
#     path the handoff names, must be covered by the handoff's repos: (audit R2-04). A build
#     with no plan, or a plan without the line, launches with `Repos: unverified`, which
#     the fixer reports; anything else that hides the plan is a refusal.
#   - The PreCompact guard must be installed. A fixer session must not compact (Ted,
#     2026-11-02), and without the guard it compacts silently.
#
# task-queue-mcp checks the task's own fields at submit time and binds source_agent to the
# caller's token. They are checked again here because a queue file can be written without
# submit_task (#324). Same-uid limit, stated rather than overclaimed: every agent except
# steward runs as ted, so a process that reads another agent's token, or writes a queue
# file and a handoff directly, can still launch a fixer of that agent on a file it wrote.
# What it cannot do is point the session at a path outside fixer-handoffs/, at another
# build's live task, or put a byte of free text into the prompt. Agent isolation
# (vikunja#1193) is the fix for the rest.

# Kept in step by hand with task-queue-mcp's src/tools/queue.py FIXER_AGENTS;
# tests/test_task_queue_vocabulary.py asserts they are equal.
FIXER_AGENTS = frozenset({"developer", "sysadmin", "fleet"})
# FIXER_AUDIT_ROUND_MAX is in round_gate.py (a return's round is bounded by it too), imported above.
FIXER_HANDOFF_SEQ_MAX = 2  # pre-audit-gate.py --max-relays
FIXER_HANDOFF_MAX = 512 * 1024  # the fixer skill's `show` cap
# The front matter is parsed only up to its closing `---`, which must come within this
# many bytes. Not a line cut: a rendered handoff's front matter runs to ~50 lines (the
# template keeps its own header keys), and a 40-line cut would split `repos:`.
FIXER_FRONT_MAX = 16 * 1024
FIXER_REPOS_MAX = 32
FIXER_GUARD_PATH = Path("/usr/local/sbin/forge/fixer-precompact-guard.py")
FIXER_GUARD_OWNER_UID = 0  # a module constant so the tests, which are not root, can set it
# Every directory from here down to the guard's must be owned by FIXER_GUARD_OWNER_UID and
# not group- or world-writable: one writable ancestor lets its owner swap the subtree. "/"
# in production; a module constant so the tests can root the chain in a tmp dir.
FIXER_GUARD_TRUST_ROOT = Path("/")
# find_plan reads at most this many entries of build-plans/ (138 today) before it refuses:
# the directory is agent-writable, and an unbounded listing is a tick an agent can stall.
FIXER_PLAN_DIRS_MAX = 2048
# _pin_root checks every directory below this one for write by anyone but this uid (FW-35).
# "/" in production; a module constant so the tests, under a world-writable /tmp, can root
# the chain in their own tmp dir.
FIXER_ROOT_TRUST_ROOT = Path("/")
_PLAN_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_PLAN_REPOS_PREFIX = "**Repos:**"
_MERGE_TAG = "tag:yaml.org,2002:merge"


class FixerRefused(Exception):
    """A fixer task failed a check. The message is the routing-failure reason."""


class _NoMergeSafeLoader(yaml.SafeLoader):
    """SafeLoader without merge keys (host-forge-scripts lib/safe_yaml.py, R3-01).

    A chain of anchors each merging the last copies O(n²) pairs inside yaml.load, before
    any size check a caller applies afterwards. The front matter is capped at 16 KiB, but
    that is still a few hundred links; refusing `<<` costs nothing for a file the template
    wrote, which has none.
    """

    def compose_node(self, parent, index):
        # Aliases too: a template-written handoff has none, and refusing them removes the
        # many-aliases-of-one-large-node shape along with merge chains (IV-80).
        if self.check_event(yaml.events.AliasEvent):
            raise yaml.composer.ComposerError(
                None, None, "YAML aliases are refused", self.peek_event().start_mark
            )
        return super().compose_node(parent, index)

    def flatten_mapping(self, node):
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                raise yaml.constructor.ConstructorError(
                    None, None, "YAML merge keys (<<) are refused", key_node.start_mark
                )
        super().flatten_mapping(node)


def fixer_handoff_root() -> Path:
    # Path.home() at call time, like launch_security_audit's audit root, so a test can
    # redirect HOME. Changing the root means changing audit-round-ledger.py's
    # DEFAULT_HANDOFFS in host-forge-scripts first; that is where it is defined.
    return Path.home() / ".claude" / "comms" / "artifacts" / "fixer-handoffs"


def build_plans_root() -> Path:
    return Path.home() / ".claude" / "comms" / "artifacts" / "build-plans"


def _bounded_int(value: object, lo: int, hi: int) -> bool:
    # bool is an int subclass; True must not read as round 1.
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _close(fd: int) -> None:
    # Cleanup must not replace the result or the refusal it follows (OV-59).
    with contextlib.suppress(OSError):
        os.close(fd)


def _lstat_at(dir_fd: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _writable_by_others(st: os.stat_result, uid: int) -> bool:
    """World-writable, or group-writable by a group with a member other than `uid`.

    A sticky bit doesn't help: the owner of a sticky directory can still swap entries in
    it. Group write by a group only this uid is in (forge's ~/.claude is 0775 group ted,
    whose only member is ted) is no write by anyone else.
    """
    if st.st_mode & 0o002:
        return True
    if not st.st_mode & 0o020:
        return False
    try:
        import grp
        import pwd

        g = grp.getgrgid(st.st_gid)
        me = pwd.getpwuid(uid).pw_name
    except (KeyError, ImportError):
        return True
    if any(m != me for m in g.gr_mem):
        return True
    return any(u.pw_gid == st.st_gid and u.pw_uid != uid for u in pwd.getpwall())


def _pin_root(root: Path, what: str) -> int:
    """An fd on `root`, reached one component at a time from `/`. Raises FixerRefused.

    Each component is opened O_DIRECTORY|O_NOFOLLOW relative to the fd of the one above
    it and fstat-checked: a real directory owned by this uid or root, and (below
    FIXER_ROOT_TRUST_ROOT) not writable by another user (_writable_by_others, FW-35).
    Everything below is then opened relative to the returned fd, so a link swapped in for
    fixer-handoffs/, build-plans/ or any directory above them after the check is never
    followed (FW-25): there is no second path-based resolution to redirect.
    """
    root = Path(os.path.abspath(root))
    uid = os.getuid()
    trust = Path(os.path.abspath(FIXER_ROOT_TRUST_ROOT)).parts
    try:
        fd = os.open("/", _DIR_FLAGS)
    except OSError as e:
        raise FixerRefused(f"the {what} root could not be opened ({type(e).__name__})") from e
    try:
        for i, part in enumerate(root.parts[1:], start=2):
            # root.parts[:i] is the directory this iteration opens; it is checked for write
            # by others when it lies strictly below the trust root.
            below_trust = i > len(trust) and root.parts[: len(trust)] == trust
            if part in (".", ".."):
                raise FixerRefused(f"the {what} root has a {part!r} component")
            try:
                nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError as e:
                raise FixerRefused(f"the {what} root is missing") from e
            except OSError as e:
                # ELOOP / ENOTDIR: a link or another file type where a directory belongs.
                raise FixerRefused(
                    f"the {what} root could not be opened: a component is a link or not a "
                    f"directory ({type(e).__name__})"
                ) from e
            _close(fd)
            fd = nfd
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise FixerRefused(f"the {what} root has a component that is not a directory")
            if st.st_uid not in (uid, 0):
                raise FixerRefused(f"the {what} root has a component not owned by this user")
            if below_trust and _writable_by_others(st, uid):
                raise FixerRefused(f"the {what} root has a component another user can write")
    except BaseException:
        _close(fd)
        raise
    return fd


def _check_root_chain(root: Path) -> None:
    """Refuse a root that is not under $HOME, or is reached through a link or through a
    directory someone else owns (_pin_root's rules)."""
    home = Path.home()
    try:
        root.relative_to(home)
    except ValueError as e:
        raise FixerRefused("a root is not under $HOME") from e
    _close(_pin_root(root, "build-plans or handoff"))


def read_contained(root: Path, parts: list[str], cap: int, what: str = "file") -> bytes:
    """The bytes of root/parts[0]/.../parts[-1], read without following a link and capped
    at `cap`. Raises FixerRefused.

    Each part is a single path component the caller built from validated values. The root
    is pinned by an fd chain from `/` (_pin_root), every component below it is checked and
    opened relative to its parent's fd with O_NOFOLLOW, so containment holds by
    construction rather than by a resolve() that a swapped link could redirect (FW-25).
    The final open is O_NOFOLLOW|O_NONBLOCK, so a FIFO is not waited on, and the fstat
    comparison catches a swap between the check and the open. The read is capped at
    cap + 1 from the fd, so a file grown since the check is refused rather than read.

    Reasons name `what` and the component's position, never the path: a component can be
    an agent-written directory name (a build-plans programme), and the reason reaches the
    task history and, on dead-letter, a markdown Matrix alert (OE-01, OV-19).
    """
    for i, part in enumerate(parts):
        if part in ("", ".", "..") or "/" in part:
            raise FixerRefused(
                f"the {what} path, component {i + 1} of {len(parts)}, is not a single path "
                "component"
            )
    dfd = _pin_root(root, what)
    try:
        for i, part in enumerate(parts[:-1]):
            at = f"the {what} path, component {i + 1} of {len(parts)},"
            try:
                st = _lstat_at(dfd, part)
            except OSError as e:
                raise FixerRefused(f"{at} does not exist ({type(e).__name__})") from e
            if stat.S_ISLNK(st.st_mode):
                raise FixerRefused(f"{at} is a symlink")
            if not stat.S_ISDIR(st.st_mode):
                raise FixerRefused(f"{at} is not a directory")
            try:
                nfd = os.open(part, _DIR_FLAGS, dir_fd=dfd)
            except OSError as e:
                raise FixerRefused(f"{at} could not be opened ({type(e).__name__})") from e
            _close(dfd)
            dfd = nfd
        name = parts[-1]
        at = f"the {what} path, component {len(parts)} of {len(parts)},"
        try:
            st = _lstat_at(dfd, name)
        except OSError as e:
            raise FixerRefused(f"{at} does not exist ({type(e).__name__})") from e
        if stat.S_ISLNK(st.st_mode):
            raise FixerRefused(f"{at} is a symlink")
        if not stat.S_ISREG(st.st_mode):
            raise FixerRefused(f"the {what} is not a regular file")
        if st.st_size > cap:
            raise FixerRefused(f"the {what} is larger than {cap} bytes")
        try:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd
            )
        except OSError as e:
            raise FixerRefused(f"the {what} could not be opened ({type(e).__name__})") from e
    finally:
        _close(dfd)
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(fst.st_mode):
            raise FixerRefused(f"the {what} changed while being opened")
        chunks: list[bytes] = []
        total = 0
        while total <= cap:
            chunk = os.read(fd, cap + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > cap:
            raise FixerRefused(f"the {what} grew past {cap} bytes while being read")
        return b"".join(chunks)
    finally:
        _close(fd)


def parse_front_matter(data: bytes) -> dict:
    """The handoff's front matter as a mapping. Raises FixerRefused.

    The same delimiters pre-audit-gate.py's front_matter() accepts: the file starts with
    `---\\n` and the block ends at the next `\\n---\\n`.
    """
    text = data[: FIXER_FRONT_MAX + 8].decode("utf-8", "replace")
    if not text.startswith("---\n"):
        raise FixerRefused("handoff has no front matter")
    end = text.find("\n---\n", 4)
    if end < 0 or end > FIXER_FRONT_MAX:
        raise FixerRefused(f"handoff front matter is not closed within {FIXER_FRONT_MAX} bytes")
    try:
        fm = yaml.load(text[4:end], Loader=_NoMergeSafeLoader)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError) as e:
        # SafeLoader raises ValueError on a timestamp-shaped scalar that is no real date
        # (2026-02-30), and the caller's contract is FixerRefused, never a stray exception.
        raise FixerRefused(f"handoff front matter does not parse ({type(e).__name__})") from e
    if not isinstance(fm, dict):
        raise FixerRefused("handoff front matter is not a mapping")
    return fm


def find_plan(build_name: str) -> list[str] | None:
    """The path parts, under build_plans_root(), of the one plan for this build, or None.

    Looked up by build_name, never by a path the handoff names: build-plans/<build>/plan.md
    for a single-plan build, build-plans/<programme>/<build>/plan.md for a programme part.
    `archive`, `.*` and `_*` directories and links are not searched (a plan in an archive
    belongs to a finalized build). None means neither location has a plan (a plan nested
    deeper is not searched), and no linked directory is on the way to one: a plan found only
    under a directory that is not searched, two plans, an unreadable directory, or more
    than FIXER_PLAN_DIRS_MAX entries is a refusal (FixerRefused), never a quiet
    "unverified".
    """
    root = build_plans_root()
    _check_root_chain(root.parent)
    try:
        os.lstat(root)
    except FileNotFoundError:
        return None
    except OSError as e:
        # os.path.lexists() would read this as "no plan" and launch unverified (SH-15).
        raise FixerRefused(f"build-plans is unreadable ({type(e).__name__})") from e
    # Listed and probed through a pinned fd, not by path (FW-25). The plan itself is read
    # by read_contained, which pins the root again and walks without following links.
    rfd = _pin_root(root, "build-plans")
    try:
        return _find_plan_in(rfd, build_name)
    finally:
        _close(rfd)


def _find_plan_in(rfd: int, build_name: str) -> list[str] | None:
    def present(parts: list[str]) -> bool:
        # One component at a time from the pinned fd: a multi-component stat with
        # follow_symlinks=False still follows a link at every component but the last
        # (FW-25). A linked directory on the way is refused, not followed and not read as
        # "absent": a plan behind it would otherwise launch `Repos: unverified`.
        fd = rfd
        try:
            for part in parts[:-1]:
                st = _lstat_at(fd, part)
                if stat.S_ISLNK(st.st_mode):
                    raise FixerRefused(
                        f"a linked directory in build-plans is on the way to {build_name}'s "
                        "plan; not followed, not searched"
                    )
                if not stat.S_ISDIR(st.st_mode):
                    return False
                nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                if fd != rfd:
                    _close(fd)
                fd = nfd
            _lstat_at(fd, parts[-1])
        except FileNotFoundError:
            return False
        except OSError as e:
            raise FixerRefused(
                f"build-plans entry for {build_name} is unreadable ({type(e).__name__})"
            ) from e
        finally:
            if fd != rfd:
                _close(fd)
        return True

    candidates = [[build_name, "plan.md"]]
    skipped: list[list[str]] = []
    try:
        with os.scandir(rfd) as it:
            for n, entry in enumerate(it):
                if n >= FIXER_PLAN_DIRS_MAX:
                    raise FixerRefused(
                        f"build-plans has more than {FIXER_PLAN_DIRS_MAX} entries; not searched"
                    )
                name = entry.name
                if name == build_name:
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    if entry.is_symlink():
                        skipped.append([name, build_name, "plan.md"])
                    continue
                parts = [name, build_name, "plan.md"]
                if name.startswith((".", "_")) or name == "archive":
                    skipped.append(parts)
                else:
                    candidates.append(parts)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise FixerRefused(f"build-plans is unreadable ({type(e).__name__})") from e
    found = [c for c in candidates if present(c)]
    if len(found) > 1:
        # A count, not the names: directory names are agent-written, and this reason
        # reaches the task history and, on dead-letter, a Matrix alert.
        raise FixerRefused(f"{len(found)} plans for build {build_name}; expected one")
    if found:
        return found[0]
    if any(present(c) for c in skipped):
        raise FixerRefused(
            f"the only plan for build {build_name} is under an archive, hidden or linked "
            "directory, which is not searched"
        )
    return None


def plan_repos(build_name: str) -> list[str] | None:
    """The plan's **Repos:** list (`owner/repo` each), or None when the build has no plan
    or the plan has no such line (every plan before audit-fixer-2026-11 p2).

    Only the header is read: the lines before the first `## ` heading. A **Repos:** line in
    a plan's body is an example, not the build's repo set. Raises FixerRefused for a
    malformed line, which is the plan author's error and must not read as "unverified".
    """
    # SECURITY[accepted]: the plan is in build-plans/, which every agent's uid can write, so
    # the agent whose fixer this launches can narrow the line (or delete it, which launches
    # as `Repos: unverified`) and the check then covers less. Not a boundary against that
    # uid: it could equally write the handoff and the queue file. The line guards against an
    # honest h0 that leaves a repo out (R2-04), and the audit request's Repos Changed still
    # goes to security. Same-uid residual, vikunja#1193. Ted, 2026-11-02 (pre-audit
    # HA-61, audit-fixer-2026-11-p2-fixer-autolaunch); knowledge-base accepted-risks.md.
    parts = find_plan(build_name)
    if parts is None:
        return None
    text = read_contained(build_plans_root(), parts, FIXER_HANDOFF_MAX, "plan")
    text = text.decode("utf-8", "replace")
    header = []
    for line in text.split("\n"):
        if line.startswith("## "):
            break
        header.append(line)
    repos_lines = [ln for ln in header if ln.startswith(_PLAN_REPOS_PREFIX)]
    if len(repos_lines) > 1:
        # The first line alone would leave the second's repos out of the check.
        raise FixerRefused(f"plan header for {build_name} has {len(repos_lines)} **Repos:** lines")
    if repos_lines:
        line = repos_lines[0]
        raw = [r.strip().strip("`").strip() for r in line[len(_PLAN_REPOS_PREFIX) :].split(",")]
        repos = [r for r in raw if r]
        if not repos or len(repos) > FIXER_REPOS_MAX:
            raise FixerRefused(f"plan **Repos:** line for {build_name} lists no repos")
        bad = [i for i, r in enumerate(repos, 1) if not _PLAN_REPO_RE.fullmatch(r)]
        if bad:
            # The position, not the value: the plan is agent-written (OE-01).
            raise FixerRefused(
                f"plan **Repos:** line for {build_name} has a malformed entry "
                f"(want owner/repo) at position {bad[0]}"
            )
        return repos
    return None


def repo_names_for(plan_repo: str) -> set[str]:
    """The handoff `repos:` names that cover a plan's `owner/repo`: `repo` or `owner-repo`,
    case-insensitively. host-forge/scripts is `host-forge-scripts` in a handoff and
    TadMSTR/task-queue-mcp is `task-queue-mcp`. pre-audit-gate.py --expect-repos uses the
    same rule."""
    owner, repo = plan_repo.lower().split("/", 1)
    return {repo, f"{owner}-{repo}"}


def handoff_repo_names(fm: dict) -> set[str]:
    entries = fm.get("repos")
    if not isinstance(entries, list) or not entries or len(entries) > FIXER_REPOS_MAX:
        raise FixerRefused(f"handoff repos: is not a list of 1..{FIXER_REPOS_MAX} entries")
    names = set()
    for e in entries:
        name = e.get("name") if isinstance(e, dict) else None
        if isinstance(name, str) and 0 < len(name) <= 200:
            names.add(name.lower())
    return names


def fixer_guard_problem() -> str | None:
    """Why the PreCompact guard can't be relied on, or None if it is installed properly:
    a regular file owned by root and not group- or world-writable, and every directory
    from FIXER_GUARD_TRUST_ROOT down to it the same. A guard someone else can rewrite, or
    whose directory chain someone else can swap, is no guard."""
    try:
        rel = FIXER_GUARD_PATH.parent.relative_to(FIXER_GUARD_TRUST_ROOT)
    except ValueError:
        return f"{FIXER_GUARD_PATH} is not under {FIXER_GUARD_TRUST_ROOT}"
    chain = [FIXER_GUARD_TRUST_ROOT]
    for part in rel.parts:
        chain.append(chain[-1] / part)
    for p, want_dir in [(d, True) for d in chain] + [(FIXER_GUARD_PATH, False)]:
        try:
            st = os.lstat(p)
        except OSError:
            return f"{p} is not installed"
        kind_ok = stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)
        if not kind_ok:
            return f"{p} is not a regular {'directory' if want_dir else 'file'}"
        if st.st_uid != FIXER_GUARD_OWNER_UID:
            return f"{p} is not owned by uid {FIXER_GUARD_OWNER_UID}"
        if st.st_mode & 0o022:
            return f"{p} is group- or world-writable"
    return None


def fixer_log_path(agent: str, build_name: str, rnd: int, seq: int) -> Path:
    """A fixer run's log: one fixed file in PM2's log directory (which logrotate bounds), from
    check_fixer_task()'s parts. Resolved at call time, as launch_fixer always did.

    run_ended_on_halt() rebuilds it from the task to find a fixer's log, so this is the one
    place the name is spelled.
    """
    return Path.home() / ".pm2" / "logs" / f"fixer-{agent}-{build_name}-r{rnd}-h{seq}.log"


def check_fixer_task(task: dict) -> tuple[str, str, int, int]:
    """(task_id, agent, round, seq) for a well-formed fixer task. Raises FixerRefused."""
    if task.get("task_type") != "pre_audit":
        raise FixerRefused("not a pre_audit task")
    agent = task.get("target_agent")
    if not isinstance(agent, str) or task.get("source_agent") != agent:
        raise FixerRefused("pre_audit task is not addressed to its submitter")
    if agent not in FIXER_AGENTS:
        # The field, not the value: queue files are agent-writable (OE-01).
        raise FixerRefused("pre_audit target_agent is not a build agent")
    entry = LAUNCH_POLICY.get(agent)
    if entry is None:
        raise FixerRefused(f"{agent} is not in the launch roster")
    if entry["run_as_user"] is not None:
        # Every fixer agent runs as the dispatcher's own user today. A run-as agent would
        # need its launcher to carry the fixer prompt and FORGE_LAUNCH_KIND, which it
        # doesn't; refuse rather than launch it the generic way.
        raise FixerRefused(f"{agent} is a run-as agent; the fixer launcher does not support it")
    task_id = task.get("id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        # The fixer claims its task by this id and Stops if it doesn't match, so a session
        # launched with a placeholder could only exit.
        raise FixerRefused("pre_audit task id is not a UUID")
    build_name = task.get("build_name")
    if not isinstance(build_name, str) or not _BUILD_NAME_RE.fullmatch(build_name):
        raise FixerRefused("pre_audit build_name is missing or malformed")
    rnd = task.get("audit_round")
    if not _bounded_int(rnd, 1, FIXER_AUDIT_ROUND_MAX):
        raise FixerRefused(f"pre_audit audit_round is not an integer 1-{FIXER_AUDIT_ROUND_MAX}")
    seq = task.get("handoff_seq")
    if not _bounded_int(seq, 0, FIXER_HANDOFF_SEQ_MAX):
        raise FixerRefused(f"pre_audit handoff_seq is not an integer 0-{FIXER_HANDOFF_SEQ_MAX}")
    payload = task.get("payload", {})
    if not isinstance(payload, dict):
        raise FixerRefused("pre_audit payload is not a mapping")
    if payload.get("originating_task_id") is not None:
        raise FixerRefused("pre_audit task carries originating_task_id")
    if task.get("requires_approval") is True:
        # task-queue-mcp refuses this at submit; a hand-written file gets the same answer
        # here, not an operator approval that would skip every check below.
        raise FixerRefused("pre_audit task asks for requires_approval")
    if task.get("workflow_mode", "semi-auto") not in VALID_WORKFLOW_MODES:
        raise FixerRefused("pre_audit workflow_mode is not in the vocabulary")
    return task_id, agent, rnd, seq


def check_fixer_handoff(build_name: str, agent: str, rnd: int, seq: int) -> dict:
    """The handoff's front matter, once it is bound to this task. Raises FixerRefused.

    Mismatch reasons name the field, never the value: the value is whatever the file's
    writer put there, and it reaches a task's history and the dispatcher log.
    """
    _check_root_chain(fixer_handoff_root())
    data = read_contained(
        fixer_handoff_root(), [build_name, f"r{rnd}-h{seq}.md"], FIXER_HANDOFF_MAX, "handoff"
    )
    fm = parse_front_matter(data)
    want = {"build_name": build_name, "round": rnd, "handoff_seq": seq, "agent": agent}
    for field, value in want.items():
        got = fm.get(field)
        if type(got) is not type(value) or got != value:
            raise FixerRefused(f"handoff front matter {field} does not match the task")
    build_task = fm.get("build_task")
    if not isinstance(build_task, str) or not TASK_ID_RE.fullmatch(build_task):
        raise FixerRefused("handoff build_task is not a task id")
    parent = find_task_by_id(build_task)
    if parent is None:
        raise FixerRefused(f"handoff build_task {build_task[:8]} is not in the queue")
    if (
        parent.get("task_type") != "build"
        or parent.get("build_name") != build_name
        or parent.get("target_agent") != agent
    ):
        raise FixerRefused(
            f"handoff build_task {build_task[:8]} is not a build task of {build_name} for {agent}"
        )
    status = parent.get("status")
    if not isinstance(status, str) or status not in VALID_STATUSES - TERMINAL_STATUSES:
        raise FixerRefused(f"handoff build_task {build_task[:8]} is not live")
    return fm


# Inherited names a fixer's environment must take from the agent's .env or not at all:
# the per-agent credentials the run-as launcher also guards by name (see launch_headless).
# One the dispatcher happens to carry must not stand in for the agent's own (SC-43).
FIXER_SCRUBBED_ENV = (
    "SCOPED_MCP_BEARER_TOKEN",
    "TASK_QUEUE_TOKEN",
    "GITHOST_MCP_AUTH_TOKEN",
)

# Name prefixes no direct (non-run-as) launch may carry, from os.environ or the agent's .env.
# The run-as path is not covered: sudo resets the dispatcher's env, but the run-as wrapper
# may source the agent's own .env itself, so a scrub for it belongs in that wrapper.
# SCOPED_MCP_ALERT_* is the ops-alert sink config of the scoped-mcp PM2 servers, which
# source the .env themselves; a session reaches them over HTTP and never needs it. In a
# session it only lets a test suite post real ntfy/Matrix alerts (vikunja#1685). A prefix,
# not names: a new sink must not leak by default. The CloudCLI task-queue plugin's
# launch-guards.ts holds the twin list and must match.
CHILD_ENV_DROP_PREFIXES = ("SCOPED_MCP_ALERT_",)


def scrub_child_env(env: dict) -> dict:
    """Drop every key starting with a CHILD_ENV_DROP_PREFIXES entry, in place; return env."""
    for key in [k for k in env if k.startswith(CHILD_ENV_DROP_PREFIXES)]:
        del env[key]
    return env


def open_fixer_log(log_path: Path) -> int:
    """An append fd on the fixer's session log, mode 0600. Raises FixerRefused.

    Every directory from $HOME down to the log is lstat-checked: a real directory (not a
    link) owned by this uid. It must not be group- or world-writable unless an ancestor
    already shuts out every other uid (mode & 0o077 == 0): on forge ~/.pm2 is 0700, so
    PM2's own 0775 ~/.pm2/logs under it is reachable by no one else. A directory that is
    missing is created and then chmod 0700, because mkdir's mode is masked by the umask
    (FW-07, FW-12); an existing one is never changed (~/.pm2/logs is PM2's). The file is
    opened O_NOFOLLOW, created 0600 and fchmod 0600, so a re-run never keeps a looser mode.
    """
    home = Path.home()
    uid = os.getuid()
    shielded = False
    for cur in [
        home,
        *[
            home.joinpath(*log_path.parent.relative_to(home).parts[: i + 1])
            for i in range(len(log_path.parent.relative_to(home).parts))
        ],
    ]:
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            try:
                os.mkdir(cur, 0o700)
                os.chmod(cur, 0o700, follow_symlinks=False)
                st = os.lstat(cur)
            except OSError as e:
                raise FixerRefused(
                    f"log directory could not be created ({type(e).__name__})"
                ) from e
        except OSError as e:
            raise FixerRefused(f"log directory is unreadable ({type(e).__name__})") from e
        if not stat.S_ISDIR(st.st_mode):
            raise FixerRefused("a log directory component is not a directory (or is a link)")
        if st.st_uid != uid:
            raise FixerRefused("a log directory is not owned by this user")
        if st.st_mode & 0o022 and not shielded:
            raise FixerRefused("a log directory is group/world-writable and reachable by others")
        shielded = shielded or not st.st_mode & 0o077
    try:
        fd = os.open(
            log_path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
        )
    except OSError as e:
        raise FixerRefused(f"session log could not be opened ({type(e).__name__})") from e
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != uid:
            raise FixerRefused("session log is not a regular file owned by this user")
        os.fchmod(fd, 0o600)
        os.set_blocking(fd, True)
    except BaseException:
        _close(fd)
        raise
    return fd


def launch_fixer(path: Path, task: dict, *, approval_note: str, retry: bool = False) -> bool:
    """Check a `pre_audit` task and its handoff, approve it, and launch the fixer session.

    Returns True if a session was launched. On any failed check the task goes to
    handle_routing_failure with the reason and nothing is approved or launched; the caller
    `continue`s. Both call paths, the submitted tick and the routing-failed retry, come
    through here: launch_security_audit's history is what two copies of a launcher do.

    Approval is written here, after every check and before Popen, so the session finds its
    task `approved` and can claim it. On the submitted path the caller has already applied
    the backpressure gate. The retry path has not, so it is applied here: a relay must wait
    for the session that queued it to exit, and a denied retry stays `routing-failed` for
    the next tick without spending a retry.
    """
    try:
        task_id, agent, rnd, seq = check_fixer_task(task)
        build_name = task["build_name"]
        if retry:
            denial = slot_denial(agent)
            if denial or auth_outage_active():
                log.info(
                    f"{path.name}: fixer retry held — {denial or 'auth outage is live'}; "
                    f"retry next tick"
                )
                return False
        fm = check_fixer_handoff(build_name, agent, rnd, seq)
        repos = plan_repos(build_name)
        if repos is not None:
            names = handoff_repo_names(fm)
            missing = [r for r in repos if not (repo_names_for(r) & names)]
            if missing:
                raise FixerRefused(
                    f"plan repos missing from handoff r{rnd}-h{seq}.md repos: {', '.join(missing)}"
                )
        guard = fixer_guard_problem()
        if guard:
            raise FixerRefused(f"PreCompact guard: {guard}; a fixer session must not compact")
        project_dir = LAUNCH_POLICY[agent]["project_dir"]
        if not project_dir.is_dir():
            raise FixerRefused(f"project dir missing: {project_dir}")
        # SECURITY[deferred]: dict(os.environ) is the same broad passthrough as the headless
        # launcher's (MDISP-4; audit 2026-07-12/dispatcher-auth-and-notify-2026-07 F-1).
        # Narrowed by scrub_child_env(): SCOPED_MCP_ALERT_* is dropped (vikunja#1685).
        child_env = dict(os.environ)
        # The bearer token is the agent's identity. One the dispatcher inherited must not
        # stand in for an agent .env that lacks it (SC-43): the presence check below has to
        # see the agent's own token or nothing.
        for name in FIXER_SCRUBBED_ENV:
            child_env.pop(name, None)
        child_env.update(load_agent_env(agent))
        scrub_child_env(child_env)
        if not child_env.get("SCOPED_MCP_BEARER_TOKEN"):
            raise FixerRefused(f"SCOPED_MCP_BEARER_TOKEN unresolved for agent '{agent}'")
        if not anthropic_creds_usable(child_env):  # SMCP-29
            alert_auth_blocked(agent, task_id)
            raise FixerRefused("no usable Anthropic credential (OAuth expired / no API key)")
        log_path = fixer_log_path(agent, build_name, rnd, seq)
        # Opened before the approval, so a log path that can't be used is a refusal like any
        # other check, not an approved task that never launched (OV-18).
        log_fd = open_fixer_log(log_path)
    except FixerRefused as e:
        handle_routing_failure(path, task, f"Fixer launch refused: {e}")
        return False
    except Exception as e:
        # Any other exception from a check is malformed input reaching code that expected
        # a shape (OV-18, OV-33). It must still end in routing-failed: escaping here would
        # abort the whole tick, every tick, on this one file.
        handle_routing_failure(
            path,
            task,
            f"Fixer launch refused: a check failed on malformed input ({type(e).__name__})",
        )
        return False

    workflow_mode = task.get("workflow_mode", "semi-auto")
    run_id = str(uuid.uuid4())
    child_env["FORGE_WORKFLOW_MODE"] = child_workflow_mode(workflow_mode)
    child_env["FORGE_RUN_ID"] = run_id
    child_env["FORGE_TASK_ID"] = task_id
    # The fixer skill's Step 0 accepts an unattended start only with this set and the
    # prompt's task id equal to the task it claims.
    child_env["FORGE_LAUNCH_KIND"] = "fixer"
    handoff = f"r{rnd}-h{seq}.md"
    # Fixed text and validated values only. No `summary`, no description: both are the
    # submitter's free text, and the dispatcher keeps them out of every prompt.
    prompt = (
        f"Run shared-build-fixer. Task ID: {task_id}. Build: {build_name}. Round: {rnd}. "
        f"Handoff: {handoff}. Repos: {'verified' if repos is not None else 'unverified'}."
    )
    approve_and_write(path, task, approval_note)
    try:
        proc = subprocess.Popen(
            wrap_argv(
                LAUNCH_DIR / run_record_name(agent, task_id),
                run_id,
                ["claude", "-p", "--dangerously-skip-permissions", prompt],
            ),
            cwd=str(project_dir),
            stdout=log_fd,
            stderr=log_fd,
            env=child_env,
        )
    except Exception as e:
        # Approved but not launched: route it to failure, so the retry path picks it up and
        # it is never left `approved` with no session (OV-18).
        handle_routing_failure(path, task, f"Fixer session failed to start ({type(e).__name__})")
        return False
    finally:
        _close(log_fd)
    write_run_record(
        run_id=run_id,
        task_id=task_id,
        agent=agent,
        launched_by="dispatcher-fixer",
        pid=proc.pid,
        log_path=log_path,
        workflow_mode=workflow_mode,
        build_name=build_name,
    )
    verified = "verified" if repos is not None else "unverified"
    log.info(
        f"{path.name}: fixer launched for {build_name} {handoff} (agent={agent}, "
        f"pid={proc.pid}, run={run_id[:8]}, repos={verified})"
        + (" — routing-failed retry" if retry else "")
    )
    return True


# --- Fixcheck tasks (fixcheck-lane-2026-12 p2, vikunja#1716) ---
#
# THE FIFTH LAUNCH KIND, and the only one a non-agent identity can trigger. The nightly
# code-review sweep (host-forge/scripts code-review-ledger.py, as `code-review-sweep`)
# keeps one `fixcheck` task per repo while a fix build's fingerprints wait for their
# re-review. Each morning it writes the repo's verdict to
# code-review/fixcheck/results/<repo>@<ref8>.json. This holds the task in `submitted`
# until that file and the task's own verdict line read READY for every fingerprint the wait
# registered, then approves it and starts developer headlessly (Ted, 2026-12-15: a named
# exception to manual start, like security audits). PRESENT, PENDING and GAP launch
# nothing: the sweep sends those to research.
#
# What is trusted, and what is not:
#   - The task's shape is checked again here (check_fixcheck_task), as task-queue-mcp
#     checks it at submit, because a queue file can be written without submit_task (#324).
#     A task that fails is a routing failure, never a launch.
#   - The launch needs a READY verdict line in the task's newest code-review-sweep record
#     (fixcheck_record_line). Through task-queue-mcp only that identity's token can write
#     it, so the files below can't start a session alone by that route (audit F-01: the
#     workspace policy lets every agent write ~/.claude/comms). A shell write to the queue
#     file is the same-uid residual below.
#   - The wait and result files are agent-writable (~/.claude/comms). They are read through
#     _pin_root/read_contained from paths built only from the checked repo and ref, capped,
#     and parsed as JSON only. Any problem with them is a hold, never a dead letter: the
#     morning ingest already reports wait and result gaps.
#   - READY is judged against the WAIT's fingerprints, not only the result's, so a
#     registration merged after the verdict was written, or one a re-register dropped from
#     the shrink record (R2-01, vikunja#1718), holds the task.
#   - The prompt is the headless launcher's fixed text; nothing from either file or the
#     task's description reaches it.
# Same-uid limit (vikunja#1193): a process that bypasses task-queue-mcp and writes the
# queue directory (an agent's shell write is one: the workspace hook gates file tools only),
# as well as the wait and result files, can start a developer session that reads them.
# It cannot choose the prompt, the agent or the paths.

# Kept in step by hand with task-queue-mcp's src/tools/queue.py constants of the same
# names; tests/test_task_queue_vocabulary.py asserts they are equal.
FIXCHECK_SOURCE = "code-review-sweep"
FIXCHECK_TARGET = "developer"
FIXCHECK_REPO_PATTERN = "[a-z0-9][a-z0-9-]{0,99}"
FIXCHECK_KEY_SEQ_MAX = 99
# task-queue-mcp refuses any other mode at submit. launch_agent_headless hands the task's
# mode to the session as FORGE_WORKFLOW_MODE, so `auto` would make its children headless.
FIXCHECK_WORKFLOW_MODE = "semi-auto"
_FIXCHECK_KEY_RE = re.compile(rf"fixcheck:({FIXCHECK_REPO_PATTERN})(?::([1-9][0-9]?))?")
# host-forge/scripts lib/fixcheck_wait.py WAIT_MAX. A result file lists at most FPS_MAX
# (200) fingerprints, each with its possible splits: 1 MiB is far above any real one.
FIXCHECK_WAIT_MAX = 256 * 1024
FIXCHECK_RESULT_MAX = 1024 * 1024
FIXCHECK_RESULT_VERSION = 1
FIXCHECK_VERDICTS = ("ready", "present", "pending", "gap")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_FP16_RE = re.compile(r"[0-9a-f]{16}")
# host-forge/scripts lib/fixcheck_wait.py VERDICT_LINE_RE and fingerprints_digest(): the verdict
# as one machine line on the task, which only code-review-sweep's queue token can write (audit
# F-01). Copied by hand like the paths above, and so are FIXCHECK_RESULT_KEYS and
# FIXCHECK_ENTRY_KEYS below: no test reads both repos (audit R2-03). A drift holds every
# fixcheck, and the ledger posts a READY still held the next morning to #security (audit F-03,
# F-10). "Only the sweep's token" holds through task-queue-mcp; the queue directory's
# `write: none` is hook-enforced for file-writing tools only, so an agent's shell write to the
# queue file is the same-uid residual below (audit R2-04).
_VERDICT_LINE_RE = re.compile(
    r"^FIXCHECK-VERDICT 1 (ready|present|pending|gap) ([0-9a-f]{40}) ([0-9a-f]{64})$", re.M
)
FIXCHECK_RECORD_MAX = 64 * 1024
# The keys code-review-ledger.py writes, at the top of a result file and in each fingerprint
# entry (its fixcheck_report), copied by hand: a new ledger field needs an edit here too.
# Anything else is a hold: no field the ledger doesn't write reaches the session through a
# file the dispatcher passed (audit F-01).
FIXCHECK_RESULT_KEYS = frozenset(
    {
        "version",
        "repo",
        "ref",
        "verdict",
        "night",
        "evaluated_at",
        "task_id",
        "fingerprints",
        "pending_units",
        "gaps",
        "shrunk",
    }
)
FIXCHECK_ENTRY_KEYS = frozenset(
    {
        "fingerprint",
        "ticket",
        "aliases",
        "status",
        "reason",
        "file",
        "symbol",
        "line",
        "title",
        "ref",
        "night",
        "unit",
        "runs",
        "via",
        "possible_splits",
        "waits_on",
    }
)


class FixcheckHold(Exception):
    """A fixcheck is not READY. The message is the hold reason: fixed text, no file values."""


def fixcheck_root() -> Path:
    # Path.home() at call time, like fixer_handoff_root(). Defined in host-forge/scripts
    # lib/fixcheck_wait.py (FIXCHECK_REL); change it there first.
    return Path.home() / ".claude" / "comms" / "artifacts" / "code-review" / "fixcheck"


def fixcheck_holds_dir() -> Path:
    """Where the last hold reason per task is kept, so the info line fires only on a change.

    Beside the run records, not in the queue file: the dispatcher's queue writes take no
    lock (vikunja#1719), and a hold is the dispatcher's own state, not the task's.
    """
    return LAUNCH_DIR / "fixcheck-holds"


def check_fixcheck_task(task: dict) -> tuple[str, str]:
    """(task_id, repo) for a well-formed fixcheck task. Raises FixerRefused.

    Reasons name the field, never the value: queue files are agent-writable (OE-01).
    """
    if task.get("task_type") != "fixcheck":
        raise FixerRefused("not a fixcheck task")
    if task.get("source_agent") != FIXCHECK_SOURCE:
        raise FixerRefused(f"fixcheck source_agent is not {FIXCHECK_SOURCE}")
    if task.get("target_agent") != FIXCHECK_TARGET:
        raise FixerRefused(f"fixcheck target_agent is not {FIXCHECK_TARGET}")
    if FIXCHECK_TARGET not in LAUNCH_POLICY:
        raise FixerRefused(f"{FIXCHECK_TARGET} is not in the launch roster")
    task_id = task.get("id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise FixerRefused("fixcheck task id is not a UUID")
    # The top-level field _create_task writes. `dedupe.key` appears only after an absorb.
    key = task.get("dedupe_key")
    m = _FIXCHECK_KEY_RE.fullmatch(key) if isinstance(key, str) else None
    if m is None:
        raise FixerRefused("fixcheck dedupe_key is missing or malformed")
    if m.group(2) is not None and not 2 <= int(m.group(2)) <= FIXCHECK_KEY_SEQ_MAX:
        raise FixerRefused(f"fixcheck dedupe_key successor number is not 2-{FIXCHECK_KEY_SEQ_MAX}")
    repo = m.group(1)
    if task.get("build_name") != f"fixcheck-{repo}":
        raise FixerRefused("fixcheck build_name does not name the dedupe_key's repo")
    if task.get("requires_approval") is True:
        # task-queue-mcp refuses this at submit. Honouring it would put a fixcheck in the
        # operator-approval pipeline, where an approval skips the verdict check.
        raise FixerRefused("fixcheck task asks for requires_approval")
    if task.get("risk_level", "low") != "low":
        raise FixerRefused("fixcheck risk_level is not low")
    if task.get("workflow_mode", "semi-auto") != FIXCHECK_WORKFLOW_MODE:
        raise FixerRefused(f"fixcheck workflow_mode is not {FIXCHECK_WORKFLOW_MODE}")
    payload = task.get("payload", {})
    if not isinstance(payload, dict):
        raise FixerRefused("fixcheck payload is not a mapping")
    if payload.get("originating_task_id") is not None:
        raise FixerRefused("fixcheck task carries originating_task_id")
    return task_id, repo


def _fixcheck_json(parts: list[str], cap: int, what: str) -> dict:
    """A fixcheck file as a JSON object. Raises FixcheckHold."""
    try:
        data = read_contained(fixcheck_root(), parts, cap, what)
    except FixerRefused as e:
        raise FixcheckHold(str(e)) from e
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise FixcheckHold(f"the {what} is not JSON ({type(e).__name__})") from e
    if not isinstance(obj, dict):
        raise FixcheckHold(f"the {what} is not a JSON object")
    return obj


def _aware(value: object) -> datetime | None:
    """An ISO timestamp with a timezone, or None. A naive one can't be ordered against one."""
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def fingerprints_digest(fps) -> str:
    """sha256 over the sorted, distinct fingerprints, newline-joined (lib/fixcheck_wait.py)."""
    return hashlib.sha256("\n".join(sorted(set(fps))).encode()).hexdigest()


def fixcheck_record_line(task: dict) -> tuple[str, str, str]:
    """(verdict, ref, digest) from the task's newest record code-review-sweep wrote. Raises
    FixcheckHold.

    The record is the newest amendment whose actor is code-review-sweep, else the
    description, which that identity wrote at submit (check_fixcheck_task has checked the
    source). task-queue-mcp binds the actor to the caller's token, so through it only the
    sweep can write this record. An agent's shell write to the queue file is the vikunja#1193
    residual, as for the wait and result files.
    Its last verdict line counts; a newest record with none is a hold, not a fall-back to an
    older one.
    """
    payload = task.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    record = payload.get("description")
    amendments = payload.get("amendments")
    if isinstance(amendments, list):
        for a in amendments:
            if isinstance(a, dict) and a.get("actor") == FIXCHECK_SOURCE:
                record = a.get("text")
    if not isinstance(record, str):
        raise FixcheckHold("the task has no record from code-review-sweep")
    found = _VERDICT_LINE_RE.findall(record[:FIXCHECK_RECORD_MAX])
    if not found:
        raise FixcheckHold("the task's newest code-review-sweep record has no verdict line")
    return found[-1]


def fixcheck_ready(task_id: str, repo: str, task: dict) -> str:
    """The approval note when the repo's verdict is READY for this task. Raises FixcheckHold.

    READY means every one of these holds (host-forge/scripts lib/fixcheck_wait.py has the
    two schemas):
      - the task's newest code-review-sweep record has a verdict line reading `ready` at the
        wait's ref, over exactly the result file's fingerprints (audit F-01: the files are
        agent-writable, the queue record is not);
      - the wait names this task;
      - the result is version 1, and its repo, ref and task_id are the wait's;
      - its verdict is `ready`, with no gaps, no pending units and no shrunk fingerprints;
      - every fingerprint entry it lists reads `absent`;
      - every fingerprint the WAIT registered is among them (R2-01: a re-register clears the
        shrink record, so the result's own list can't be the one that must be covered);
      - it was evaluated after the wait's newest registration.
    """
    wait = _fixcheck_json(["waits", f"{repo}.json"], FIXCHECK_WAIT_MAX, "wait file")
    if type(wait.get("version")) is not int or wait.get("version") != 1:
        raise FixcheckHold("the wait file is not version 1")
    if wait.get("repo") != repo:
        raise FixcheckHold("the wait file names another repo")
    ref = wait.get("ref")
    if not isinstance(ref, str) or not _SHA40_RE.fullmatch(ref):
        raise FixcheckHold("the wait file's ref is not a commit sha")
    if wait.get("task_id") != task_id:
        raise FixcheckHold("the wait file names another task")
    wanted = wait.get("fingerprints")
    if not isinstance(wanted, dict) or not wanted:
        raise FixcheckHold("the wait file has no fingerprints")
    if not all(isinstance(fp, str) and _FP16_RE.fullmatch(fp) for fp in wanted):
        raise FixcheckHold("the wait file has a malformed fingerprint")
    builds = wait.get("builds")
    if not isinstance(builds, list) or not builds:
        raise FixcheckHold("the wait file has no builds")
    registered = [_aware(b.get("at")) if isinstance(b, dict) else None for b in builds]
    if any(t is None for t in registered):
        raise FixcheckHold("a wait file build has no timezone-aware `at`")

    line_verdict, line_ref, line_digest = fixcheck_record_line(task)
    if line_verdict != "ready":
        raise FixcheckHold(f"the task's verdict line reads {line_verdict}")
    if line_ref != ref:
        raise FixcheckHold("the task's verdict line names another ref than the wait's")

    name = f"{repo}@{ref[:8]}.json"  # lib/fixcheck_wait.py result_name()
    result = _fixcheck_json(["results", name], FIXCHECK_RESULT_MAX, "result file")
    if not set(result) <= FIXCHECK_RESULT_KEYS:
        raise FixcheckHold("the result file has a field the ledger doesn't write")
    version = result.get("version")
    if type(version) is not int or version != FIXCHECK_RESULT_VERSION:
        raise FixcheckHold(f"the result file is not version {FIXCHECK_RESULT_VERSION}")
    for field in ("repo", "ref", "task_id"):
        if result.get(field) != wait.get(field):
            raise FixcheckHold(f"the result file's {field} is not the wait's")
    verdict = result.get("verdict")
    if verdict != "ready":
        shown = verdict if verdict in FIXCHECK_VERDICTS else "unknown"
        raise FixcheckHold(f"verdict {shown}")
    for field in ("gaps", "pending_units", "shrunk"):
        if result.get(field) != []:
            raise FixcheckHold(f"the result file's {field} is not empty")
    entries = result.get("fingerprints")
    if not isinstance(entries, list) or not entries:
        raise FixcheckHold("the result file lists no fingerprints")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("fingerprint"), str):
            raise FixcheckHold("the result file has a malformed fingerprint entry")
        if not set(entry) <= FIXCHECK_ENTRY_KEYS:
            raise FixcheckHold("a fingerprint entry has a field the ledger doesn't write")
        if entry.get("status") != "absent":
            raise FixcheckHold("a fingerprint in the result file is not absent")
        seen.add(entry["fingerprint"])
    missing = set(wanted) - seen
    if missing:
        raise FixcheckHold(f"{len(missing)} fingerprint(s) of the wait are not in the result file")
    if fingerprints_digest(seen) != line_digest:
        raise FixcheckHold("the result's fingerprints are not the verdict line's set")
    evaluated = _aware(result.get("evaluated_at"))
    if evaluated is None:
        raise FixcheckHold("the result file has no timezone-aware evaluated_at")
    if evaluated <= max(registered):
        raise FixcheckHold("the result file is older than the wait's newest registration")
    return f"fixcheck READY at {ref[:12]}, result {name}"


def note_fixcheck_hold(path: Path, task_id: str, reason: str, state: str = "submitted") -> None:
    """Log a hold at info when its reason differs from the last tick's, else at debug."""
    holds = fixcheck_holds_dir()
    hold_file = holds / f"{task_id}.txt"  # task_id is a checked UUID
    previous = None
    try:
        fd = os.open(hold_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            previous = os.read(fd, 4096).decode("utf-8", "replace")
        finally:
            _close(fd)
    except OSError:
        pass
    # `state` is the task's status: the retry path holds a routing-failed task (audit F-11)
    line = f"{path.name}: fixcheck held — {reason}. Staying {state}."
    if previous == reason:
        log.debug(line)
        return
    log.info(line)
    try:
        holds.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = holds / f".{task_id}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(reason)
        os.replace(tmp, hold_file)
    except OSError as e:
        # The record only quiets the log. Losing it costs a repeated info line, nothing else.
        log.debug(f"fixcheck hold record for {task_id[:8]} not written ({type(e).__name__})")


def clear_fixcheck_hold(task_id: str) -> None:
    with contextlib.suppress(OSError):
        (fixcheck_holds_dir() / f"{task_id}.txt").unlink()


def fixcheck_decision(path: Path, task: dict) -> str | None:
    """The approval note if this fixcheck should launch now, else None.

    None covers two cases, both handled here: a task that fails check_fixcheck_task goes to
    handle_routing_failure, and a task that is not READY is held (left as it is, nothing
    written to the queue). Read before the slot gate: a held fixcheck waits for its verdict,
    not for a slot, and must not log as one.
    """
    try:
        task_id, repo = check_fixcheck_task(task)
    except FixerRefused as e:
        handle_routing_failure(path, task, f"Fixcheck launch refused: {e}")
        return None
    state = "routing-failed" if task.get("status") == "routing-failed" else "submitted"
    try:
        return fixcheck_ready(task_id, repo, task)
    except FixcheckHold as e:
        note_fixcheck_hold(path, task_id, str(e), state)
    except Exception as e:
        # Malformed input reaching code that expected a shape is a hold too, never an
        # exception out of the tick (OV-33).
        note_fixcheck_hold(
            path, task_id, f"a check failed on malformed input ({type(e).__name__})", state
        )
    return None


def launch_fixcheck(path: Path, task: dict, approval_note: str) -> bool:
    """Approve a READY fixcheck and start developer headlessly. True if a session started.

    The caller has run fixcheck_decision and the slot and auth-outage gates. The launch is
    launch_agent_headless's, so the prompt is its fixed text and the run record is written
    the same way, with launched_by `dispatcher-fixcheck`.
    """
    approve_and_write(path, task, approval_note)
    clear_fixcheck_hold(task["id"])
    launched = launch_agent_headless(task, path, launched_by="dispatcher-fixcheck")
    if launched:
        log.info(f"{path.name}: fixcheck launched — {approval_note}")
    return launched


def quarantine_queue_file(path: Path, task: object, reason: str) -> None:
    """Move a queue file the dispatcher cannot route out of the queue, into dead-letters/.

    For an unparseable file, one that is not a mapping, or one that raised while being
    routed. Such a file is malformed, not transient, and may have raised before its
    approval decision ran, so it is never parked in routing-failed, whose generic branch
    approves without that decision (OV-24, OV-33). Left in the queue it would fail the
    same way every tick, logged and never seen (OV-33, OV-01).

    A mapping gets a failed_reason and history like any dead letter; anything else is
    linked across as-is. At most QUARANTINE_PER_TICK_MAX files move per tick; the rest stay
    for the next tick. flush_quarantine_alert() sends the one alert. `reason` must carry
    type names only, never a value from the file. Never raises.
    """
    q = _quarantine_tick
    if path.name in _quarantine_seen:
        return
    _quarantine_seen.add(path.name)
    if q["moved"] >= QUARANTINE_PER_TICK_MAX:
        q["held"] += 1
        log.warning(f"{path.name}: {reason}; quarantine cap reached this tick, left in place")
        return
    log.error(f"{path.name}: {reason}; moving to dead-letters")
    try:
        if isinstance(task, dict):
            try:
                if not isinstance(task.get("retry_policy"), dict):
                    task["retry_policy"] = {}
                task["retry_policy"]["last_failure_reason"] = reason
                if not isinstance(task.get("history"), list):
                    task["history"] = []
                from_status = task.get("status")
                append_history(task, "failed", "dispatcher", reason)
                task["status"] = "failed"
                bus_log(
                    "task.failed",
                    source="dispatcher",
                    summary=f"Task failed (dispatcher error, not retried): {reason}",
                    target=task.get("target_agent"),
                    artifact_path=str(path),
                    metadata=bus_metadata(task, from_status=from_status, to_status="failed"),
                )
                move_to_dead_letter(
                    path,
                    task,
                    reason,
                    outcome="failed: the dispatcher could not route it",
                    alert=False,
                )
                q["moved"] += 1
                return
            except Exception as e:
                log.error(f"{path.name}: structured dead-letter failed ({type(e).__name__})")
        DEAD_LETTER_DIR.mkdir(exist_ok=True)
        _link_into_dead_letters(path, path.name)
        path.unlink()
        q["moved"] += 1
    except Exception as e:
        q["failed"] += 1
        log.error(f"{path.name}: could not be moved to dead-letters ({type(e).__name__})")


def flush_quarantine_alert() -> None:
    """One #alerts message for the tick's quarantine, then reset the counts. Counts only:
    file names and reasons are agent-influenced, and they are in the dispatcher log.

    A failed send carries the moved count into the next tick's alert, and the debounce
    stamp is written only once a send is confirmed (F-03). Held and failed are recounted every
    tick, so they are not carried. A stamp dated in the future is treated as absent; it
    would otherwise silence the held/failed alert for as long as it stayed ahead (F-03).
    """
    q = dict(_quarantine_tick)
    q["moved"] += _quarantine_unsent["moved"]
    _quarantine_unsent["moved"] = 0
    _quarantine_tick.update(moved=0, held=0, failed=0)
    _quarantine_seen.clear()
    if not any(q.values()):
        return
    if not q["moved"]:
        # Only files that could not move, or were held: these repeat every tick.
        try:
            last = datetime.fromisoformat(QUARANTINE_ALERT_STAMP.read_text().strip())
            if last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - last).total_seconds()
            if 0 <= age < QUARANTINE_ALERT_DEBOUNCE_SEC:
                return
        except (OSError, ValueError, TypeError):
            pass
    sent = matrix_notify(
        "alerts",
        "[dead-letter] queue files the dispatcher could not route",
        f"Moved to dead-letters/: {q['moved']}. Left in place over the per-tick cap of "
        f"{QUARANTINE_PER_TICK_MAX}: {q['held']}. Could not be moved: {q['failed']}.\n"
        "Names and reasons are in the task-dispatcher log.",
    )
    if not sent:
        _quarantine_unsent["moved"] = q["moved"]
        return
    with contextlib.suppress(OSError):
        QUARANTINE_ALERT_STAMP.write_text(now_iso())


def process_submitted(manifests: dict) -> None:
    for path in sorted(TASK_QUEUE_DIR.glob("*.yml")):
        task = None
        try:
            if path.name.startswith("."):
                continue
            try:
                task = load_yaml(path)
            except Exception as e:
                quarantine_queue_file(path, None, f"unparseable ({type(e).__name__})")
                continue
            if not isinstance(task, dict):
                quarantine_queue_file(path, None, f"not a mapping ({type(task).__name__})")
                continue

            if task.get("status") != "submitted":
                continue

            if not is_eligible(task):
                log.debug(f"{path.name}: retry not yet eligible, skipping")
                continue

            # Fail loudly on a value neither side of the vocabulary recognises, rather than
            # falling through to a default branch (vikunja#324). A task_type nothing routes
            # used to reach find_agent() and dead-letter with "No agent found", which reads
            # as a missing manifest capability; an unknown workflow_mode was worse, because
            # every branch below tests equality against "auto" and anything else silently
            # became operator-pickup. Both now say what actually happened.
            task_type = task.get("task_type")
            if task_type not in VALID_TASK_TYPES | DISPATCHER_ONLY_TASK_TYPES:
                handle_routing_failure(
                    path,
                    task,
                    f"Unknown task_type {task_type!r} — not in task-queue-mcp's vocabulary "
                    f"({sorted(VALID_TASK_TYPES)}). Queue file written outside submit_task?",
                )
                continue
            submitted_mode = task.get("workflow_mode", "semi-auto")
            if submitted_mode not in VALID_WORKFLOW_MODES:
                handle_routing_failure(
                    path,
                    task,
                    f"Unknown workflow_mode {submitted_mode!r} — not in task-queue-mcp's "
                    f"vocabulary ({sorted(VALID_WORKFLOW_MODES)}). Refusing to guess: "
                    f"treating it as semi-auto would silently gate an auto chain, and as auto "
                    f"would silently launch an ungated session.",
                )
                continue

            # A self-terminal type has no session and no target work list. submit_task writes
            # it straight to `completed`, so reaching here in `submitted` means the queue file
            # came from somewhere else. Record and close it rather than launching an agent to
            # read a notification — which is the entire point of vikunja#507.
            if task_type in SELF_TERMINAL_TASK_TYPES:
                task["status"] = "completed"
                task.setdefault("result", {})
                task["result"]["output"] = task.get("payload", {}).get("description")
                task["result"]["completed_by"] = f"dispatcher ({task_type})"
                task["result"]["completed_at"] = now_iso()
                append_history(
                    task, "completed", "dispatcher", "Notification delivered — no session required"
                )
                atomic_write(path, task)
                log.info(f"{path.name}: → completed ({task_type}, no launch)")
                bus_log(
                    "task.completed",
                    source="dispatcher",
                    summary=f"Notification delivered: {task.get('summary', path.stem)}",
                    target=task.get("target_agent", ""),
                    artifact_path=str(path),
                    metadata=bus_metadata(task, from_status="submitted", to_status="completed"),
                )
                # The room name is the ONE value here that is not just rendered — it selects
                # a destination. This branch returns before the routing block, so unlike the
                # semi-auto notify below, `target_agent` has NOT been through find_agent() or
                # a manifest lookup. Constrain it to a room we know, rather than passing a
                # queue file's string straight into a send call.
                notify_room = task.get("target_agent", "")
                if notify_room not in AGENT_PROJECT_DIRS:
                    notify_room = "alerts"
                # SECURITY[accepted]: summary interpolated into a Matrix notification title —
                # Markdown injection possible but not HTML/JSON injection. Same disposition as
                # the semi-auto branch below; trust model is internal agents, not adversarial.
                # Audit: 2026-06-08/workflow-qol-2026-06 INFO-2. Recorded here rather than
                # inherited silently, so this instance is visible to the next audit.
                matrix_notify(
                    notify_room,
                    f"[notify] {task.get('summary', path.stem)}",
                    f"From: {task.get('source_agent', 'unknown')}\n"
                    f"No action required — this notification is already closed.",
                )
                continue

            # A held fixcheck passes here every tick, for days, so its per-tick lines go to
            # debug; note_fixcheck_hold or launch_fixcheck says at info what happened (plan 2.3).
            tick_log = log.debug if task.get("task_type") == "fixcheck" else log.info
            tick_log(f"Processing submitted task: {path.name}")
            target = task.get("target_agent", "auto")

            # Resolve auto-routing
            if target == "auto":
                resolved = find_agent(task, manifests)
                if resolved is None:
                    msg = f"No agent found for task_type={task.get('task_type')}"
                    log.warning(f"{path.name}: {msg}")
                    handle_routing_failure(path, task, msg)
                    continue
                task["target_agent"] = resolved
                log.info(f"{path.name}: auto-routed to {resolved}")

            target_agent = task["target_agent"]

            # Inherit workflow_mode from parent task if originating_task_id is set.
            # This ensures auto-mode pipelines stay in auto across agent handoff boundaries.
            #
            # PROPAGATION SITE 3 of 3, and the one that is easy to forget: it covers a task
            # submitted by an agent that never read FORGE_WORKFLOW_MODE at all — an agent
            # started by hand, or one whose skill omits the inheritance line. Same helper as
            # sites 1 and 2 by construction, so the two directions cannot disagree.
            # A payload that is not a mapping (null, a list, a string) reaches launch_fixer and
            # the other checks instead of raising out of the tick here (IV-52).
            payload = task.get("payload")
            originating_task_id = (
                payload.get("originating_task_id") if isinstance(payload, dict) else None
            )
            if originating_task_id:
                parent = find_task_by_id(originating_task_id)
                if parent:
                    parent_mode = parent.get("workflow_mode")
                    if parent_mode:
                        task["workflow_mode"] = child_workflow_mode(parent_mode)
                        log.info(
                            f"{path.name}: inherited workflow_mode={task['workflow_mode']} "
                            f"from parent {originating_task_id[:8]} (parent mode={parent_mode})"
                        )
                else:
                    log.warning(
                        f"{path.name}: originating_task_id={originating_task_id[:8]} not found; "
                        f"keeping workflow_mode={task.get('workflow_mode', 'semi-auto')}"
                    )

            needs_approval, approval_reason, risk, max_auto = approval_decision(
                path, task, target_agent, manifests
            )
            tick_log(f"{path.name}: approval={needs_approval} — {approval_reason}")

            if needs_approval:
                request_approval(path, task, risk, max_auto, approval_reason, target_agent)
            else:
                # BACKPRESSURE (Phase 4). Placed ahead of the approval write on purpose: a
                # task denied a launch cannot stay `submitted` once `approved` is on disk,
                # and staying `submitted` is exactly the contract — no new status is
                # invented here, because a status is a three-repo vocabulary and adding one
                # on a single side is the drift this build closes. The task is simply
                # re-read from scratch on the next tick.
                kind = launch_kind(task, target_agent)
                fixcheck_note = None
                if kind == "fixcheck":
                    fixcheck_note = fixcheck_decision(path, task)
                    if fixcheck_note is None:
                        continue
                if kind in LAUNCHING_KINDS:
                    if auth_outage_active():
                        log.info(
                            f"{path.name}: auth outage is live — holding at submitted "
                            f"rather than burning a launch attempt (retry next tick)"
                        )
                        continue
                    denial = slot_denial(target_agent)
                    if denial:
                        log.info(
                            f"{path.name}: no launch slot — {denial}. Staying submitted, "
                            f"retry next tick."
                        )
                        continue
                # A fixer is approved inside launch_fixer, after its checks and before its
                # Popen: a refused fixer must go straight to routing-failed, never sit
                # `approved` where the agent's next session would pick it up as work.
                # A fixcheck likewise, in launch_fixcheck, with the READY note.
                # The note says what this tick did with the task, for every kind: the history
                # is the one place a launched task and one waiting for pickup differ. A hold
                # keeps `held for Ted, not started:` after it; shared-build-review Step 0
                # matches that text.
                launch_md = None
                approve_note = f"Auto-approved: {approval_reason}; launch: {kind}"
                hold_reason = None
                if kind in ("return", "return-hold"):
                    # Read again rather than threaded through launch_kind(), which returns
                    # a kind only; the record has not changed since that read this tick.
                    _, hold_reason = return_verdict(task) or (kind, None)
                    launch_md = return_metadata(task, kind, hold_reason)
                    if kind == "return-hold":
                        approve_note += f"; held for Ted, not started: {hold_reason}"
                        mark_return_hold(task, hold_reason)
                elif kind in ("crossagent", "crossagent-hold"):
                    # Read again for the reason only; the kind stays the one the gate used.
                    _, hold_reason = crossagent_verdict(task, target_agent) or (kind, None)
                    launch_md = crossagent_metadata(kind)
                    if kind == "crossagent-hold":
                        hold_reason = hold_reason or crossagent_cap_reason(CROSSAGENT_BUILD_CAP)
                        approve_note += f"; held for Ted, not started: {hold_reason}"
                        mark_crossagent_hold(task)
                if kind not in ("fixer", "fixcheck"):
                    approve_and_write(path, task, approve_note, launch_md)
                if kind == "temporal":
                    if launch_temporal_workflow(path, task):
                        task["status"] = "in-progress"
                        append_history(
                            task, "in-progress", "dispatcher", "Temporal workflow submitted"
                        )
                        atomic_write(path, task)
                        # Hyphenated since v1.5.0 (vikunja#553), like every other task.* type.
                        # agent-bus declares both spellings for one release.
                        bus_log(
                            "task.workflow-started",
                            source="dispatcher",
                            summary=f"Temporal workflow started: {task.get('summary', path.stem)}",
                            target=target_agent,
                            artifact_path=str(path),
                            metadata=bus_metadata(
                                task, from_status="approved", to_status="in-progress"
                            ),
                        )
                        log.info(f"{path.name}: → in-progress (temporal workflow)")
                        matrix_notify(
                            "announcements",
                            f"[temporal] {task.get('summary', path.stem)}",
                            "Workflow: "
                            f"{task.get('payload', {}).get('workflow_type', 'BuildPipelineWorkflow')}"  # noqa: E501
                            f" | plan: {task.get('payload', {}).get('plan_name', '?')}",
                        )
                    continue
                # NOTE: this branch is evaluated BEFORE the workflow_mode check below, so an
                # audit task launches headlessly even in semi-auto. That is deliberate — an
                # audit is a fixed, bounded, read-only procedure the operator has already
                # implicitly approved by requesting it, and gating it behind a manual resume
                # would stall every build at the same point. Recorded here because it reads
                # like an oversight and has been questioned more than once.
                elif kind == "audit":
                    if not launch_security_audit(path, task):
                        continue
                # Also ahead of the workflow_mode check, for the reason given at launch_kind().
                elif kind == "fixer":
                    if not launch_fixer(
                        path, task, approval_note=f"Auto-approved: {approval_reason}; launch: fixer"
                    ):
                        continue
                # Also ahead of the workflow_mode check: a fixcheck never goes to pickup.
                elif kind == "fixcheck":
                    if not launch_fixcheck(path, task, f"{fixcheck_note}; launch: fixcheck"):
                        continue
                # A security return: ahead of the workflow_mode check, see launch_kind().
                # Fixed prompt, no task text, like every other headless launch.
                elif kind == "return":
                    log.info(f"{path.name}: security return — launching {target_agent}")
                    if not launch_agent_headless(task, path, launched_by="dispatcher-return"):
                        continue
                elif kind == "return-hold":
                    log.info(f"{path.name}: security return held for Ted — {hold_reason}")
                    post_return_hold(path, task, hold_reason or _MALFORMED)
                # A build agent's deploy or fix task for the other agent: ahead of the
                # workflow_mode check, see launch_kind(). Fixed prompt, no task text.
                elif kind == "crossagent":
                    log.info(
                        f"{path.name}: crossagent {task.get('task_type')} from "
                        f"{task.get('source_agent')} — launching {target_agent}"
                    )
                    if not launch_agent_headless(task, path, launched_by="dispatcher-crossagent"):
                        continue
                elif kind == "crossagent-hold":
                    log.info(f"{path.name}: crossagent task held for Ted — {hold_reason}")
                    post_crossagent_hold(path, task, hold_reason or "")
                else:
                    workflow_mode = task.get("workflow_mode", "semi-auto")
                    # The `workflow_mode == "auto"` equality test that used to be spelled
                    # here now lives in launch_kind(), with its warning, so the gate above
                    # and this branch cannot disagree about what a mode means. DO NOT
                    # reintroduce a mode test here.
                    if kind == "headless":
                        log.info(f"{path.name}: workflow_mode=auto — launching headless")
                        if not launch_agent_headless(task, path):
                            continue
                    else:
                        # semi-auto mode (default): queue for operator pickup, notify agent room
                        log.info(
                            f"{path.name}: workflow_mode={workflow_mode} — "
                            "queued for operator pickup"
                        )
                        task_id = task.get("id", path.stem)
                        # SECURITY[accepted]: summary interpolated into Matrix notification
                        # title — Markdown injection possible but not HTML/JSON injection.
                        # Trust model: internal agents not adversarial. Pre-existing pattern.
                        # Audit: 2026-06-08/workflow-qol-2026-06 INFO-1.
                        summary = task.get("summary", path.stem)
                        source = task.get("source_agent", "unknown")
                        matrix_notify(
                            target_agent,
                            f"[task ready] {summary}",
                            f"Task ID: {task_id}\nFrom: {source} | Risk: {risk}\n"
                            f"Resume: Check task queue (id={task_id}) and run shared-build-review.",
                        )
                log.info(f"{path.name}: → approved (auto)")
                matrix_notify(
                    "announcements",
                    f"[auto-approved] {task.get('summary', path.stem)}",
                    f"Agent: {target_agent} | Risk: {risk} | "
                    f"Mode: {task.get('workflow_mode', 'semi-auto')}",
                )
        except Exception as e:
            # One poison queue file must not abort the tick for every other task, every
            # tick (OV-33): an unhashable risk_level and the like used to raise out of
            # here. Dead-lettered, not parked for a retry (quarantine_queue_file).
            quarantine_queue_file(
                path, task, f"dispatcher error while routing ({type(e).__name__})"
            )


# --- Phase 3: Archive terminal tasks past TTL ---
def archive_expired() -> None:
    ARCHIVE_DIR.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    for path in sorted(TASK_QUEUE_DIR.glob("*.yml")):
        if path.name.startswith("."):
            continue
        try:
            task = load_yaml(path)
        except Exception:
            continue
        # Not a mapping: quarantine_queue_file's, earlier in the tick. Skipped here rather
        # than raised on, which aborted the tick before the run-complete line (OV-18).
        if not isinstance(task, dict):
            continue
        # Per item, as in both drain passes: one poison file raised out of main() every
        # tick, ahead of flush_quarantine_alert() and the run-complete line (F-01, OV-33).
        try:
            _archive_one(path, task, now)
        except Exception as e:
            quarantine_queue_file(
                path, task, f"dispatcher error while archiving ({type(e).__name__})"
            )


def _archive_one(path: Path, task: dict, now: datetime) -> None:
    status = task.get("status")
    if not isinstance(status, str):
        # The drain passes skip it (status != "submitted"), so this pass is the only one
        # that sees it; left alone it would sit in the queue for good (F-01).
        raise TypeError(f"status is {type(status).__name__}, not str")
    if status not in TERMINAL_STATES:
        return

    ttl_days = task.get("ttl_days", 30)
    if type(ttl_days) is not int:
        # Not quarantined: that would rewrite a completed task as failed and emit
        # task.failed for it. The default applies instead (F-01).
        log.warning(f"{path.name}: ttl_days is {type(ttl_days).__name__}, not int; using 30")
        ttl_days = 30
    created_str = task.get("created", "")
    try:
        created = datetime.fromisoformat(str(created_str))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return

    age_days = (now - created).days
    if age_days >= ttl_days:
        dest = ARCHIVE_DIR / path.name
        try:
            path.rename(dest)
        except OSError as e:
            # Transient (the file went, or the archive is unwritable): not the file's fault.
            log.warning(f"{path.name}: could not be archived ({type(e).__name__})")
            return
        log.info(f"Archived {path.name} (age={age_days}d, ttl={ttl_days}d, status={status})")


# --- Phase 1b: Retry routing-failed tasks (FIX: TQMCP-1/MDISP-1) ---
def process_routing_failed(manifests: dict) -> None:
    """Retry tasks that failed routing but haven't exhausted their retry budget.

    These tasks sit in "routing-failed" status between retries (not "submitted"), so
    they never re-enter `submitted` or re-emit its events. Most passed the approval decision
    before routing failed. Two kinds did not: a refused `pre_audit` fixer, which is never
    approved before launch_fixer's checks pass and is retried through launch_fixer again,
    and a submitted task find_agent could not route, which was parked before the approval
    decision ran. A task that raised while being routed is dead-lettered
    (quarantine_queue_file), not parked here. When the retry window passes, this function
    picks them up, resolves the target, runs approval_decision() (the same answer again for
    a task that already passed it) and dispatches.

    If routing succeeds the task transitions normally (in-progress, approved, etc.).
    If it fails again, handle_routing_failure() increments the counter and parks
    the task in "routing-failed" again until the next window or dead-letter.
    """
    for path in sorted(TASK_QUEUE_DIR.glob("*.yml")):
        if path.name.startswith("."):
            continue
        try:
            task = load_yaml(path)
        except Exception as e:
            quarantine_queue_file(path, None, f"unparseable ({type(e).__name__})")
            continue
        if not isinstance(task, dict):
            quarantine_queue_file(path, None, f"not a mapping ({type(task).__name__})")
            continue

        # Per item, as in process_submitted (OV-33): a poison file parked here before
        # that guard existed raised on every tick and stopped the drain, the dead-letter
        # alert, archive_expired and the run-complete line (OV-18).
        try:
            retry_routing_failed(path, task, manifests)
        except Exception as e:
            quarantine_queue_file(
                path, task, f"dispatcher error while retrying routing ({type(e).__name__})"
            )


def retry_routing_failed(path: Path, task: dict, manifests: dict) -> None:
    """One task of process_routing_failed. Raises are the caller's to dead-letter."""
    if task.get("status") != "routing-failed":
        return

    if not is_eligible(task):
        log.debug(f"{path.name}: routing-failed retry not yet eligible, skipping")
        return

    policy = task.get("retry_policy", {})
    retry_count = policy.get("retry_count", 0)
    max_retries = policy.get("max_retries", 3)
    log.info(
        f"{path.name}: retrying routing-failed task "
        f"(attempt {retry_count}/{max_retries}): "
        f"{policy.get('last_failure_reason', '?')}"
    )

    # The same vocabulary guards process_submitted applies. Without them the retry
    # pass is a way around them: an unknown workflow_mode dead-lettered on the first
    # tick would come back here five minutes later and fall through the `== "auto"`
    # test into operator-pickup, quietly reaching the state the guard exists to
    # refuse. A guard only on the first pass is not a guard.
    retry_type = task.get("task_type")
    if retry_type not in VALID_TASK_TYPES | DISPATCHER_ONLY_TASK_TYPES:
        handle_routing_failure(
            path,
            task,
            f"Unknown task_type {retry_type!r} (routing-failed retry) — not in "
            f"task-queue-mcp's vocabulary ({sorted(VALID_TASK_TYPES)})",
        )
        return
    retry_mode = task.get("workflow_mode", "semi-auto")
    if retry_mode not in VALID_WORKFLOW_MODES:
        handle_routing_failure(
            path,
            task,
            f"Unknown workflow_mode {retry_mode!r} (routing-failed retry) — not in "
            f"task-queue-mcp's vocabulary ({sorted(VALID_WORKFLOW_MODES)})",
        )
        return
    if retry_type in SELF_TERMINAL_TASK_TYPES:
        task["status"] = "completed"
        task.setdefault("result", {})
        task["result"]["output"] = task.get("payload", {}).get("description")
        task["result"]["completed_by"] = f"dispatcher ({retry_type})"
        task["result"]["completed_at"] = now_iso()
        append_history(
            task,
            "completed",
            "dispatcher",
            "Notification delivered — no session required (routing-failed retry)",
        )
        atomic_write(path, task)
        bus_log(
            "task.completed",
            source="dispatcher",
            summary=f"Notification delivered: {task.get('summary', path.stem)}",
            target=task.get("target_agent", ""),
            artifact_path=str(path),
            metadata=bus_metadata(task, from_status="routing-failed", to_status="completed"),
        )
        log.info(f"{path.name}: → completed ({retry_type}, no launch, routing-failed retry)")
        return

    # Re-attempt routing: resolve the target, run the approval decision, and dispatch
    # exactly as process_submitted would. The decision ran already for most tasks here, and
    # gives the same answer again. It had not run for one find_agent could not route on
    # submission (see the docstring above), and every branch below launches or approves,
    # so it runs ahead of all of them. pre_audit and fixcheck are exempt inside it.
    target_agent = task.get("target_agent", "")
    if not target_agent or target_agent == "auto":
        resolved = find_agent(task, manifests)
        if resolved is None:
            handle_routing_failure(
                path,
                task,
                f"No agent found for task_type={task.get('task_type')} (routing-failed retry)",
            )
            return
        task["target_agent"] = resolved
        target_agent = resolved

    needs_approval, approval_reason, risk, max_auto = approval_decision(
        path, task, target_agent, manifests
    )
    tick_log = log.debug if task.get("task_type") == "fixcheck" else log.info
    tick_log(f"{path.name}: approval={needs_approval} — {approval_reason} (routing-failed retry)")
    if needs_approval:
        request_approval(path, task, risk, max_auto, approval_reason, target_agent)
        return

    if task.get("task_type") == "workflow":
        if launch_temporal_workflow(path, task):
            task["status"] = "in-progress"
            append_history(
                task,
                "in-progress",
                "dispatcher",
                "Temporal workflow submitted (routing-failed retry)",
            )
            atomic_write(path, task)
            bus_log(
                "task.workflow-started",
                source="dispatcher",
                summary=f"Temporal workflow started: {task.get('summary', path.stem)}",
                target=target_agent,
                artifact_path=str(path),
                metadata=bus_metadata(task, from_status="routing-failed", to_status="in-progress"),
            )
            log.info(f"{path.name}: → in-progress (temporal, routing-failed retry)")
        return

    if task.get("task_type") == "audit" and target_agent == "security":
        # The same hold as process_submitted and the other launching retries: a retry
        # during an auth outage starts a session that can't authenticate, and a full cap
        # would be exceeded. A held task spends no retry and is tried again next tick.
        denial = slot_denial(target_agent)
        if denial or auth_outage_active():
            log.info(
                f"{path.name}: audit retry held — {denial or 'auth outage is live'}; "
                f"retry next tick"
            )
            return
        if not launch_security_audit(path, task, retry=True):
            return
        approve_and_write(path, task, "Routing retry succeeded; launch: audit")
        return

    # Never falls through to the generic branch below: a fixer that failed a check
    # must not end up queued for operator pickup as if it were ordinary work.
    if task.get("task_type") == "pre_audit":
        launch_fixer(path, task, approval_note="Routing retry succeeded; launch: fixer", retry=True)
        return

    # Nor a fixcheck: the retry runs the same task check and verdict check as the first
    # pass. A task still not READY stays routing-failed without spending a retry, and a slot
    # denial or auth outage holds it the same way.
    if task.get("task_type") == "fixcheck":
        note = fixcheck_decision(path, task)
        if note is None:
            return
        denial = slot_denial(FIXCHECK_TARGET)
        if denial or auth_outage_active():
            log.info(
                f"{path.name}: fixcheck retry held — {denial or 'auth outage is live'}; "
                f"retry next tick"
            )
            return
        launch_fixcheck(path, task, f"{note} (routing-failed retry); launch: fixcheck")
        return

    # A security return with an audit_outcome: the same decision as the first pass, and it
    # never falls through to the generic branch, where a held return in `auto` would launch.
    if task.get("task_type") == "build" and task.get("source_agent") == AUDIT_OUTCOME_SOURCE:
        verdict = return_verdict(task)
        if verdict is not None:
            kind, reason = verdict
            md = return_metadata(task, kind, reason)
            if kind == "return-hold":
                mark_return_hold(task, reason)
                approve_and_write(
                    path,
                    task,
                    f"Routing retry: launch: return-hold; held for Ted, not started: {reason}",
                    md,
                )
                post_return_hold(path, task, reason or _MALFORMED)
                return
            denial = slot_denial(target_agent)
            if denial or auth_outage_active():
                log.info(
                    f"{path.name}: return retry held — {denial or 'auth outage is live'}; "
                    f"retry next tick"
                )
                return
            if not launch_agent_headless(task, path, launched_by="dispatcher-return"):
                return
            approve_and_write(path, task, "Routing retry succeeded; launch: return", md)
            return

    # A crossagent task: the same decision as the first pass, and the same reason as the
    # return block above for never falling through (a held one in `auto` would launch).
    crossagent = crossagent_verdict(task, target_agent)
    if crossagent is not None:
        kind, reason = crossagent
        md = crossagent_metadata(kind)
        if kind == "crossagent-hold":
            reason = reason or crossagent_cap_reason(CROSSAGENT_BUILD_CAP)
            mark_crossagent_hold(task)
            approve_and_write(
                path,
                task,
                f"Routing retry: launch: crossagent-hold; held for Ted, not started: {reason}",
                md,
            )
            post_crossagent_hold(path, task, reason)
            return
        denial = slot_denial(target_agent)
        if denial or auth_outage_active():
            log.info(
                f"{path.name}: crossagent retry held — {denial or 'auth outage is live'}; "
                f"retry next tick"
            )
            return
        if not launch_agent_headless(task, path, launched_by="dispatcher-crossagent"):
            return
        approve_and_write(path, task, "Routing retry succeeded; launch: crossagent", md)
        return

    # Generic task: launch headless or queue for operator pickup.
    # Equality against "auto" is load-bearing here too — see the note on the matching
    # branch in process_submitted.
    workflow_mode = task.get("workflow_mode", "semi-auto")
    if workflow_mode == "auto":
        # The backpressure gate, in the form the return and crossagent retries use. A held
        # task spends no retry: it stays routing-failed with its past next_retry_at, which
        # is_eligible() still accepts, so the next tick tries it again.
        denial = slot_denial(target_agent)
        if denial or auth_outage_active():
            log.info(
                f"{path.name}: headless retry held — {denial or 'auth outage is live'}; "
                f"retry next tick"
            )
            return
        # A refusal is recorded on this file now, so approving after it would overwrite
        # `routing-failed` with `approved` and leave the task with no session.
        if not launch_agent_headless(task, path):
            return
    else:
        task_id = task.get("id", path.stem)
        summary = task.get("summary", path.stem)
        source = task.get("source_agent", "unknown")
        matrix_notify(
            target_agent,
            f"[task ready] {summary}",
            f"Task ID: {task_id}\nFrom: {source} | Risk: {risk}\n"
            f"Resume: Check task queue (id={task_id}) and run shared-build-review.",
        )
    retry_kind = "headless" if workflow_mode == "auto" else "operator-pickup"
    approve_and_write(path, task, f"Routing retry succeeded; launch: {retry_kind}")
    log.info(f"{path.name}: → approved (routing-failed retry, workflow_mode={workflow_mode})")


# --- Main ---
def print_slots() -> int:
    """`task-dispatcher --slots`: every live run and each roster agent's slot answer.

    Read-only: no record is written, closed or pruned, nothing launches, and no API or
    Matrix call is made. Safe beside a running tick.

    Every record field is same-uid-written, so each line goes through _term_safe before it
    reaches the terminal.
    """
    interactive, hold, skipped = interactive_state()
    runs = launched_runs() + (interactive or [])
    out = [f"live runs: {len(runs)} (global cap {MAX_CONCURRENT_RUNS})"]
    for r in sorted(runs, key=lambda r: (str(r.get("agent")), _slot_name(r))):
        if _is_interactive(r):
            out.append(
                f"  {interactive_label(r)}  {r.get('state')} since {r.get('state_since')}  "
                f"pid {r.get('pid')}"
            )
        else:
            out.append(
                f"  {r.get('launched_by')} {r.get('agent')} task "
                f"{str(r.get('task_id'))[:8]}  started {r.get('started')}  pid {r.get('pid')}"
            )
    if interactive is None:
        out.append(f"  interactive records: not read: {hold}")
    elif skipped:
        out.append(
            f"  interactive records: {skipped} file(s) skipped as invalid; they hold no slot"
        )
    out.append("slot_denial:")
    for agent in sorted(LAUNCH_POLICY):
        out.append(f"  {agent}: {slot_denial(agent) or 'free'}")
    for line in out:
        print(_term_safe(line))
    return 0


def _term_safe(text: str, limit: int = 400) -> str:
    """Printable ASCII only, each other character as `?`, at most `limit` characters."""
    safe = "".join(c if " " <= c <= "~" else "?" for c in text)
    return safe if len(safe) <= limit else safe[: limit - 3] + "..."


def main():
    # NOTE: --version is NOT handled here. It is answered in task_dispatcher._console
    # before this module is imported, because importing this module loads the roster and
    # raises when it cannot. See the docstring on _console() for why that ordering
    # matters. By the time main() runs, the roster has already loaded successfully.
    # DEBUG, not INFO. This runs every 2 minutes; these two lines were ~63% of a 20 MB
    # log that nothing rotated. The `run complete` line below stays at INFO on purpose —
    # see the comment there.
    if "--slots" in sys.argv[1:]:
        return print_slots()
    log.debug("=== task-dispatcher run start ===")
    round_gate._round_memo.clear()
    _interactive_warned.clear()
    manifests = load_manifests()
    # Sorted: dict order here is roster-file order, which is arbitrary and unstable across
    # edits. Unsorted it defeats `uniq` and would defeat log-based dedup in Loki too.
    log.debug(f"Loaded {len(manifests)} agent manifests: {sorted(manifests)}")

    # Before process_submitted: the reaper reports on the PREVIOUS tick's launches, and
    # dispatch decides this one's, so a tick reads top to bottom in the log.
    #
    # It is NOT a slot-accounting dependency, and it would be easy to write that here and
    # be wrong. live_runs() tests pid liveness, not the `ended` field, so a run stops
    # holding a slot the moment its process dies — reaping only records that it did. The
    # order is pinned by a test so the sequence stays stable, not because reversing it
    # would leak slots.
    sweep_dead_runs(reap_runs())
    prune_interactive_records()

    try:
        process_submitted(manifests)
        process_routing_failed(manifests)
        renotify_holds()
        archive_expired()
    finally:
        # In a finally so a pass that raises still sends the files it dead-lettered
        # (F-01). The run-complete line below stays outside it: it means the tick finished.
        flush_quarantine_alert()

    # KEEP THIS AT INFO AND KEEP THE WORDING. vikunja#479 (generic cron liveness for all
    # 39 forge cron jobs) may key a Loki `absent_over_time` alert on exactly this string.
    # Demoting it or rewording it silences that alert rather than firing it — the failure
    # mode is a liveness check that reports healthy forever.
    log.info("=== task-dispatcher run complete ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
