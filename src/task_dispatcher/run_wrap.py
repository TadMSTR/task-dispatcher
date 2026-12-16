"""The run wrapper: the process the dispatcher launches in place of an agent session.

    python -I -m task_dispatcher.run_wrap --record <LAUNCH_DIR/agent-task8.json>
        --run-id <uuid> -- <session argv...>

WHY IT EXISTS (fixcheck-lane-2026-12 p3, #559 (id 642)). A cron tick Popens a session and
exits, so the session is reparented to init and nothing is left to waitpid() on it. Until
1.8.0 every dispatcher-launched run record therefore ended `exit_code: null`, `reaped:
pid-gone`: 634 of 639 records on forge on 2026-12-16, every audit and every fixer. This
module is that missing parent. It starts the session as its own child, waits for it and
writes the real outcome into the record the dispatcher already writes.

WHAT THE RECORD CARRIES. `pid` is this wrapper's, written by the dispatcher after Popen as
before. The wrapper lives exactly as long as the session, so backpressure, `max-runtime`
and the reaper keep reading the pid they always read. The wrapper adds `child_pid` and
`child_pid_start_ticks` once the record appears, and the dispatcher counts a run live while
EITHER pid is alive (cli.run_alive). That is the invariant to protect: if only the wrapper
is killed (SIGKILL, OOM) while the session keeps working, the reaper must not close the
record and the sweep must not fail a task whose agent is still running.

On exit the wrapper sets `ended`, `exit_code` (null when a signal killed the session) and
`reaped`: `exited` or `signal:<NAME>`, the CloudCLI plugin's vocabulary. If `max-runtime`
already released the slot (`ended` set, `reaped: max-runtime`), both are kept, `exit_code`
is filled in, and the real end goes into `exited` (a timestamp) and `outcome` (`exited` or
`signal:<NAME>`). The record then says both things that happened: the slot was released
at `ended`, and the session ended at `exited`.

WHO WRITES THE RECORD. The dispatcher writes it once after Popen. The wrapper writes it
only while its own pid is alive: `child_pid` once, the outcome once. The reaper writes it
only after both pids are gone (`pid-gone`) or for `max-runtime`, and to mark `run.ended`
as emitted. The `max-runtime` close and the wrapper's outcome can race, so every
read-modify-write of an existing record, here and in cli.py, holds record_lock().

`run.ended` is not emitted here. The bus emitter is optional and lives in the tick; the
next tick finds a record this wrapper closed with no `run_ended_emitted` marker, emits it
once with `exit_code` and `reaped`, and sets the marker.

THIS MODULE MUST NOT IMPORT task_dispatcher.cli. cli loads the agent roster at import and
raises when it cannot, and the wrapper must outlive a roster or venv change made during a
six-hour session. Everything it needs is imported at start, so a redeploy of the venv
while it waits cannot break the write at exit. Run with -I, so a planted module in the
session's cwd (the agent's project directory) is never imported.

The session argv is passed through unchanged: no shell, no re-quoting. stdin, stdout,
stderr, cwd and env are inherited exactly as the dispatcher set them for the wrapper, so
the session's view is what it was before 1.8.0. Anything the wrapper itself has to say
goes to stderr, which is the launch log.
"""

import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

# How long to wait for the dispatcher to write the record after Popen. It writes it
# immediately, so this only bounds the failure case (write_run_record failed).
RECORD_WAIT_SECONDS = 60.0
POLL_SECONDS = 0.2
# record_lock's bound. Every holder writes one small file, so a wait this long means the
# lock is held by something that isn't one of the writers.
LOCK_TIMEOUT_SECONDS = 5.0
LOCK_POLL_SECONDS = 0.05
# How long the wrapper keeps retrying its outcome write after the session ends.
OUTCOME_RETRY_SECONDS = 60.0
RECORD_MAX = 64 * 1024
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# The exit code a shell gives a command it cannot run. Used when the session's Popen raises,
# so the record says "did not start" with a code an operator already knows.
EXIT_NOT_STARTED = 127

# cli.run_record_name: `<agent>-<task8>.json`, where an agent name is cli._AGENT_NAME_RE and
# task8 is a task id's first 8 hex digits, or "invalid-" for the dispatcher's "invalid-id".
RECORD_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}-(?:[0-9a-f]{8}|invalid-)\.json")
RUN_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The two `reaped` values this wrapper writes. cli.py reads them back to find records the
# wrapper closed; the plugin's run-record.ts renders the same two.
SIGNAL_OUTCOME_RE = re.compile(r"signal:[A-Z0-9+]{1,16}")
WRAPPER_OUTCOME_RE = re.compile(r"exited|signal:[A-Z0-9+]{1,16}")


class UsageError(Exception):
    """The wrapper's own argv is not what the dispatcher builds."""


def launch_dir() -> Path:
    """cli.LAUNCH_DIR, computed the same way. The record must be directly inside it."""
    return Path.home() / ".claude" / "comms" / "artifacts" / "task-launches"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def pid_start_ticks(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat — the process's start time, in clock ticks since boot.

    Recorded alongside the pid so a RECYCLED pid cannot keep a finished run counted as
    live forever. Pids wrap; a long-lived record holding a slot against an unrelated
    process is a cap that silently stops issuing launches, which looks exactly like a
    quiet queue.

    Reading /proc rather than os.kill(pid, 0) is also what makes this work across users:
    steward's session runs as agent-steward, and signalling it from ted raises
    PermissionError — which a liveness check would have to treat as "alive", making a
    dead steward run unreapable. /proc/<pid>/stat is world-readable.

    Lives here, not in cli.py, because the wrapper needs it and must not import cli. cli
    imports it from here.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    # Field 2 (comm) is parenthesised and may itself contain spaces and ')'. Splitting
    # after the LAST ')' is the documented way to parse this file; splitting on
    # whitespace from the left is the classic wrong way and misparses `claude (real)`.
    try:
        rest = data[data.rindex(b")") + 1 :].split()
        return int(rest[19])  # field 22 overall; the split drops fields 1 and 2
    except (ValueError, IndexError):
        return None


@contextlib.contextmanager
def record_lock(directory: Path, timeout: float | None = None) -> Iterator[None]:
    """An exclusive flock on the launch directory, for one record read-modify-write.

    On the directory, not the record: a record is replaced by rename, so a lock on its
    inode would be a lock on a file that is about to stop being the record. Held only for
    one read and one write.

    BOUNDED. A blocking flock would let any process that holds this lock (every agent runs
    as the same uid) hang every dispatcher tick, and cron starts a new one every two
    minutes. So it polls, and raises TimeoutError (an OSError, which every caller already
    treats as a failed write) after `timeout` seconds. Raises OSError if the directory can't
    be opened.
    """
    if timeout is None:
        timeout = LOCK_TIMEOUT_SECONDS
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"launch directory lock held for over {timeout}s") from None
                time.sleep(LOCK_POLL_SECONDS)
        yield
    finally:
        os.close(fd)


def read_record(path: Path) -> dict | None:
    """The record at `path`, or None. A regular file only: a symlink is never followed.

    O_NOFOLLOW for the same reason cli.iter_run_records skips symlinks: a record's fields
    reach a task's history note through the sweep. O_NONBLOCK so a FIFO planted at the
    name can't hang the wrapper; the fstat check then refuses it.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, RECORD_MAX + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > RECORD_MAX:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def write_record(path: Path, data: dict) -> None:
    """cli.atomic_write_json's pattern: a pid-suffixed tmp file, then rename into place."""
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def update_record(path: Path, run_id: str, change: Callable[[dict], None]) -> str:
    """Apply `change` to the record if it is this run's. Returns what happened.

    "ok", "missing" (no readable regular file yet), "other-run" (a record with another
    run_id: never written) or "error" (the lock or the write failed).
    """
    try:
        with record_lock(path.parent):
            record = read_record(path)
            if record is None:
                return "missing"
            if record.get("run_id") != run_id:
                return "other-run"
            change(record)
            write_record(path, record)
    except OSError:
        return "error"
    return "ok"


def parse_args(args: list[str]) -> tuple[Path, str, list[str]]:
    """`--record <path> --run-id <uuid> -- <argv...>`, in that order, and nothing else.

    Positional on purpose rather than argparse: everything after `--` is the session's argv
    and must reach it byte for byte, and a parser that knows options is one more thing that
    could read one out of it.
    """
    if len(args) < 6 or args[0] != "--record" or args[2] != "--run-id" or args[4] != "--":
        raise UsageError("usage: run_wrap --record <path> --run-id <uuid> -- <argv...>")
    record, run_id, argv = Path(args[1]), args[3], args[5:]
    if not record.is_absolute() or record.parent != launch_dir():
        raise UsageError(f"--record must be directly inside {launch_dir()}")
    if not RECORD_NAME_RE.fullmatch(record.name):
        raise UsageError("--record is not named <agent>-<task8>.json")
    if not RUN_ID_RE.fullmatch(run_id):
        raise UsageError("--run-id is not a UUID")
    return record, run_id, argv


def signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return str(signum)


def say(message: str) -> None:
    """One line to stderr, which is the run's launch log."""
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(f"[run_wrap {now_iso()}] {message}\n")
        sys.stderr.flush()


def main(args: list[str]) -> int:
    try:
        record_path, run_id, argv = parse_args(args)
    except UsageError as e:
        say(f"refused: {e}. Nothing was started.")
        return 2

    child: subprocess.Popen | None = None
    pending: list[int] = []

    def forward(signum: int, _frame: object) -> None:
        if child is None:
            pending.append(signum)
            return
        with contextlib.suppress(OSError):
            child.send_signal(signum)

    for signum in FORWARDED_SIGNALS:
        signal.signal(signum, forward)

    child_ticks: int | None = None
    try:
        child = subprocess.Popen(argv)
    except (OSError, ValueError) as e:
        say(f"session failed to start: {type(e).__name__}: {e}")
        returncode = EXIT_NOT_STARTED
    else:
        # Read before anything else: the child is ours and unreaped, so its /proc entry
        # exists until wait() even if it has already exited.
        child_ticks = pid_start_ticks(child.pid)
        for signum in pending:
            with contextlib.suppress(OSError):
                child.send_signal(signum)
        returncode = None

    def add_child(record: dict) -> None:
        if child is not None:
            record["child_pid"] = child.pid
            record["child_pid_start_ticks"] = child_ticks

    # Wait (bounded) for the dispatcher's record, so a killed wrapper leaves the session
    # countable by child_pid. Keep reaping the child meanwhile: a fast exit is still waited
    # on, and its outcome still lands once the record appears. A session that failed to
    # start waits too: the dispatcher writes the record after the wrapper's Popen returns.
    # "other-run" is not final here: a relaunch of the same task finds the previous run's
    # record at this name until the dispatcher's write replaces it (audit F-01).
    deadline = time.monotonic() + RECORD_WAIT_SECONDS
    while True:
        status = update_record(record_path, run_id, add_child)
        if status == "ok" or time.monotonic() >= deadline:
            break
        if returncode is None:
            assert child is not None
            with contextlib.suppress(subprocess.TimeoutExpired):
                returncode = child.wait(timeout=POLL_SECONDS)
        else:
            time.sleep(POLL_SECONDS)
    if status != "ok":
        say(
            f"run record {record_path.name} for run {run_id} was not available ({status}) "
            f"within {RECORD_WAIT_SECONDS:.0f}s; the session is not recorded as its child"
        )

    if returncode is None:
        assert child is not None
        returncode = child.wait()

    ended = now_iso()
    if returncode >= 0:
        exit_code: int | None = returncode
        outcome = "exited"
    else:
        exit_code = None
        outcome = f"signal:{signal_name(-returncode)}"

    def finish(record: dict) -> None:
        add_child(record)
        record["exit_code"] = exit_code
        if record.get("ended"):
            # max-runtime released the slot first. Its `ended` and `reaped` stay: they say
            # when the slot went. The session's own end is recorded beside them.
            record["exited"] = ended
            record["outcome"] = outcome
        else:
            record["ended"] = ended
            record["reaped"] = outcome

    # Retried while the error is transient (the lock or a write): the outcome is the one
    # thing only this process knows. "missing" and "other-run" are final.
    retry_until = time.monotonic() + OUTCOME_RETRY_SECONDS
    status = update_record(record_path, run_id, finish)
    while status == "error" and time.monotonic() < retry_until:
        time.sleep(POLL_SECONDS)
        status = update_record(record_path, run_id, finish)
    if status != "ok":
        say(
            f"run record {record_path.name} for run {run_id} could not be updated "
            f"({status}); the outcome ({outcome}, exit_code {exit_code}) is recorded only here"
        )

    if returncode >= 0:
        return returncode
    return 128 - returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
