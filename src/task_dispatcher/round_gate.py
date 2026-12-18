"""The round gate: what a security return's audit_outcome and round decide.

Moved out of cli.py in 1.12.1 (build-loop-autostart-followups-2026-12, vikunja#1743) so it can
be listed on its own. Ted, 2026-12-18: the dispatcher's round code is on the boundary tier of
host-forge/scripts `config/security-recheck-always.yml`, so every change to this file gets a
security re-check before it merges. Listing cli.py would have made every dispatcher edit
boundary. Behaviour is unchanged from 1.12.0.

Everything that decides a return's verdict lives here: the audit_outcome vocabulary and bounds,
the record checks, the call to round-continuation.py and the reading of its answer. It imports
nothing from cli.py. cli.py passes in the two things that read the queue (the task lookup and
the queue directory), and keeps the launch, the hold notice and the halt sweep.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

# IV-02: the exact 8-4-4-4-12 UUID form, not a loose 36-character hex/dash run. The loose
# spelling accepted things no generator produces — 36 dashes, for one — and this value
# reaches a `claude -p` prompt and a Temporal workflow id. Neither is a traversal or shell
# sink (Popen takes a list, and the charset excludes `/` and `.`), so this is tightening a
# validator rather than closing a hole. One constant, because it was spelled three times.
# It is here, not in cli.py, because round_decision() puts the id in the script's argv; cli.py
# imports it.
TASK_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# The highest audit_round a pre_audit task or a return may carry. Kept in step with
# task-queue-mcp's AUDIT_ROUND_MAX; tests/test_task_queue_vocabulary.py asserts they are equal.
# The fixer launcher in cli.py bounds a pre_audit task's round with it too.
FIXER_AUDIT_ROUND_MAX = 20

# A security return (build-loop-autostart-2026-12 p1, vikunja#1736). security sends
# `audit_outcome` on it; return_verdict() reads that to start the build agent (`return`) or
# hold the task for Ted (`return-hold`). Ted, 2026-12-17: every return starts unless it is
# held. Part 3 (Ted, 2026-12-18) moved the round rule out of this repo: a return with an
# `audit_round` is held when host-forge/scripts `round-continuation.py --return` says so
# (a diverging count, or a Medium+ finding whose next round the matrix would halt), the same
# decision shared-build-finalize *Loop limits* reads. One copy, two readers.
ROUND_CONTINUATION_SCRIPT = Path.home() / "scripts" / "round-continuation.py"
# The system interpreter, not this venv's: the script is stdlib plus the system PyYAML, and
# `-I` keeps the dispatcher's environment and the script's directory off its sys.path.
ROUND_CONTINUATION_PYTHON = "/usr/bin/python3"
ROUND_CONTINUATION_TIMEOUT = 15
ROUND_CONTINUATION_OUTPUT_MAX = 4096
# The script's exit codes: 0 continue, 10 continue-notify (finalize's FYI), 20 halt.
_ROUND_EXIT_ACTIONS = {0: "continue", 10: "continue-notify", 20: "halt"}
# Anything the script can't answer holds: a launch never comes from a failed read.
_ROUND_UNAVAILABLE = "round decision unavailable"
# One answer per return per tick. launch_kind() is read by the backpressure gate and again by
# the dispatch branch, and the hold path reads the reason a third time; all three must see the
# same answer, and the script must run once. Cleared at the start of every tick by cli.main().
_round_memo: dict[str, tuple[str, str | None]] = {}

# task-queue-mcp holds the upstream copy of each of these five and refuses a malformed
# audit_outcome at submit; tests/test_task_queue_vocabulary.py compares them with its main.
# They are checked again here because a queue file can be written without going through
# submit_task, and anything that does not parse holds, never launches.
AUDIT_OUTCOME_SOURCE = "security"
AUDIT_OUTCOME_SEVERITIES = frozenset({"critical", "high", "medium", "low", "info", "none"})
OPERATOR_HOLD_MAX = 200
FINDING_COUNT_MAX = 10000
_AUDIT_OUTCOME_KEYS = frozenset({"finding_count", "severity_max", "operator_hold"})
# The audits that are one-shot by design, named by their source_agent, which task-queue-mcp
# binds to the submitter's token. A build agent writes its own audit request's audit_round,
# so "the audit has no round" alone would let a re-check filed without one skip the ceiling
# (audit F-05): a no-round return launches only when its audit came from one of these.
ONE_SHOT_AUDIT_SOURCES = frozenset({"obs-secret-scan", "posture-snapshot"})
# The hold reason when the field does not parse. A malformed record's own text is not
# repeated anywhere.
_MALFORMED = "the return's audit_outcome or round is malformed"


def return_verdict(
    task: dict, find_task: Callable[[object], dict | None], queue_dir: Path
) -> tuple[str, str | None] | None:
    """What a security return's `audit_outcome` decides: (kind, hold reason), or None.

    None when the task carries no `audit_outcome`: a return from the old template, or any
    security `build` task that is not a return. launch_kind() then decides it as before,
    so the dispatcher changes nothing until security sends the field.

    ("return", None) launches the build agent. ("return-hold", reason) approves the task,
    launches nothing and posts the reason. Anything that does not parse holds: a launch is
    the one outcome that must never come from a record nobody can read.

    A return with no `audit_round` (Ted, 2026-12-17): when the audit it answers has none
    either and was submitted by a scheduled scan (ONE_SHOT_AUDIT_SOURCES), the audit was
    one-shot, so there is no loop to be at the limit of. Any other no-round return holds as
    malformed: the audit had a round and the return lost it, or a build agent's audit
    request went in without one. `find_task` looks that audit up by id.

    A return with a round is decided by round_decision() (build-loop-autostart-2026-12 p3),
    after the record checks and the operator hold above it, which stay here.
    """
    if "audit_outcome" not in task:
        return None
    outcome = task.get("audit_outcome")
    if not isinstance(outcome, dict) or set(outcome) - _AUDIT_OUTCOME_KEYS:
        return "return-hold", _MALFORMED
    count = outcome.get("finding_count")
    severity = outcome.get("severity_max")
    hold = outcome.get("operator_hold")
    if (
        type(count) is not int
        or not 0 <= count <= FINDING_COUNT_MAX
        or not isinstance(severity, str)
        or severity not in AUDIT_OUTCOME_SEVERITIES
        or (hold is not None and not isinstance(hold, str))
    ):
        return "return-hold", _MALFORMED
    if hold is not None:
        # Bounded and printable at submit; cut and filtered again here (_shown), because the
        # text reaches a Matrix message and a direct writer is not bound by submit's checks.
        # It goes out as inline code, so Matrix renders no link or formatting from it.
        return "return-hold", f"security hold: `{_shown(hold) or '(no reason given)'}`"
    rnd = task.get("audit_round")
    if rnd is None:
        payload = task.get("payload")
        parent_id = payload.get("originating_task_id") if isinstance(payload, dict) else None
        parent = find_task(parent_id)
        if not isinstance(parent, dict) or parent.get("task_type") != "audit":
            return "return-hold", _MALFORMED
        if parent.get("audit_round") is not None:
            return "return-hold", _MALFORMED
        if parent.get("source_agent") not in ONE_SHOT_AUDIT_SOURCES:
            return "return-hold", _MALFORMED
        return "return", None
    if type(rnd) is not int or not 1 <= rnd <= FIXER_AUDIT_ROUND_MAX:
        return "return-hold", _MALFORMED
    task_id = task.get("id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        return "return-hold", _MALFORMED
    return round_decision(task_id, queue_dir)


def _shown(text: str) -> str:
    """Text bound for a Matrix notice, made inert: printable only, no backtick (it goes out
    as inline code), no `@` (Matrix matches `@room` and user ids on the plain body, code span
    or not, OE-15), cut to OPERATOR_HOLD_MAX."""
    shown = "".join(c for c in text if c.isprintable()).replace("`", "'")
    return shown.replace("@", "(at)")[:OPERATOR_HOLD_MAX].strip()


def _run_round_script(argv: list[str]) -> subprocess.CompletedProcess:
    """One run of round-continuation.py. Separate so the suite can stand in for the process."""
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=ROUND_CONTINUATION_TIMEOUT,
        check=False,
    )


def _round_stderr(stderr: object) -> str:
    """The first line of the script's stderr, for the hold's log line (audit F-01): it names
    the cause (an unreadable queue file, a missing module), which the exit code doesn't.
    Bounded and filtered like any text bound for an operator; empty when there is none."""
    if not isinstance(stderr, bytes) or not stderr:
        return ""
    first = stderr[:ROUND_CONTINUATION_OUTPUT_MAX].decode("utf-8", "replace").splitlines()
    shown = _shown(first[0]) if first else ""
    return f": {shown}" if shown else ""


def round_decision(task_id: str, queue_dir: Path) -> tuple[str, str | None]:
    """round-continuation.py's answer for one return: ("return", None) or ("return-hold", reason).

    Argument list, no shell; the id has matched TASK_ID_RE. Exit 0 or 10 starts the build agent,
    20 holds with the script's reason. Any other exit, a timeout, a missing script or output
    that isn't the expected JSON holds with _ROUND_UNAVAILABLE. The reason is built by the
    script from integers, the severity enum and fixed text; it is filtered again here, as
    operator_hold text is, because the script is a same-uid file (vikunja#1193).
    """
    if task_id in _round_memo:
        return _round_memo[task_id]
    verdict: tuple[str, str | None] = ("return-hold", _ROUND_UNAVAILABLE)
    argv = [
        ROUND_CONTINUATION_PYTHON,
        "-I",
        str(ROUND_CONTINUATION_SCRIPT),
        "--return",
        task_id,
        "--queue",
        str(queue_dir),
    ]
    try:
        proc = _run_round_script(argv)
    except Exception as e:  # whatever stopped it, the answer is a hold
        log.warning(f"round-continuation for {task_id[:8]} did not run ({type(e).__name__})")
    else:
        cause = _round_stderr(proc.stderr)
        action = _ROUND_EXIT_ACTIONS.get(proc.returncode)
        record = None
        if action is not None and len(proc.stdout) <= ROUND_CONTINUATION_OUTPUT_MAX:
            try:
                record = json.loads(proc.stdout.decode("utf-8"))
            except ValueError:
                record = None
        reason = record.get("reason") if isinstance(record, dict) else None
        if (
            not isinstance(record, dict)
            or record.get("action") != action
            or not isinstance(reason, str)
        ):
            log.warning(
                f"round-continuation for {task_id[:8]}: exit {proc.returncode}, "
                f"no usable answer; holding{cause}"
            )
        elif action == "halt":
            # Inline code, as security's operator_hold text goes out (audit F-04): the reason
            # is fixed text today, but the script is a same-uid file.
            verdict = ("return-hold", f"round decision: `{_shown(reason) or 'halt'}`")
        else:
            verdict = ("return", None)
    _round_memo[task_id] = verdict
    return verdict
