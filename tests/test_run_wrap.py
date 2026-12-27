"""task_dispatcher.run_wrap — real exit codes for dispatcher-launched runs (1.8.0).

fixcheck-lane-2026-12 p3, #559 (id 642). Until 1.8.0 a cron tick Popened the session and
exited, so 634 of 639 run records on forge ended `exit_code: null`, `reaped: pid-gone`. The
wrapper is the parent that stays: it waits on the session and writes the outcome into the
record.

Most tests here run the wrapper as a REAL process (`python -I -m task_dispatcher.run_wrap`)
with HOME pointed at the test's tmp dir, because what is under test is process behaviour:
exit codes, signals, a killed parent. They take `real_popen`, since conftest stubs
subprocess.Popen process-wide. The few that need a shorter record wait call main() in
process, with the forwarded-signal list emptied so pytest's own handlers are left alone.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from conftest import unwrap_launch

from task_dispatcher import cli as td
from task_dispatcher import run_wrap

# The production value, read before conftest's autouse `isolate` repoints it per test.
_PRODUCTION_LAUNCH_DIR = td.LAUNCH_DIR

WAIT = 10.0  # seconds; a generous bound for anything a real process does here


def wait_for(predicate, what: str, timeout: float = WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class Run:
    """One real wrapper process, with the record the dispatcher would write for it."""

    def __init__(self, home: Path, argv: list[str], *, agent: str = "developer") -> None:
        self.home = home
        self.dir = home / ".claude" / "comms" / "artifacts" / "task-launches"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.run_id = str(uuid.uuid4())
        self.path = self.dir / f"{agent}-aaaaaaaa.json"
        self.log = self.dir / f"{agent}-aaaaaaaa.log"
        self.agent = agent
        env = {**os.environ, "HOME": str(home)}
        with open(self.log, "a") as lf:
            self.proc = subprocess.Popen(
                td.wrap_argv(self.path, self.run_id, argv), stdout=lf, stderr=lf, env=env
            )

    def write_record(self, **kw) -> dict:
        """What write_run_record writes after Popen: the WRAPPER's pid."""
        record = {
            "run_id": self.run_id,
            "task_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "agent": self.agent,
            "launched_by": "dispatcher",
            "run_as_user": None,
            "launcher": None,
            "workflow_mode": "auto",
            "started": td.now_iso(),
            "pid": self.proc.pid,
            "pid_start_ticks": td.pid_start_ticks(self.proc.pid),
            "ended": None,
            "exit_code": None,
            "log_path": str(self.log),
        }
        record.update(kw)
        td.atomic_write_json(self.path, record)
        return record

    def record(self) -> dict:
        return json.loads(self.path.read_text())

    def wait_child_recorded(self) -> int:
        return wait_for(lambda: self.record().get("child_pid"), "child_pid in the record")

    def finish(self) -> int:
        return self.proc.wait(timeout=WAIT)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


@pytest.fixture
def runs(real_popen, tmp_path):
    started: list[Run] = []

    def _start(argv: list[str], **kw) -> Run:
        run = Run(tmp_path / "home", argv, **kw)
        started.append(run)
        return run

    yield _start
    for run in started:
        run.stop()


@pytest.fixture
def api(dispatcher, monkeypatch):
    """Capture control-API posts, with a secret in place so the sweep's guard passes."""
    calls: list[dict] = []

    class _Resp:
        status_code = 200
        text = "{}"

    def _post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "body": json})
        return _Resp()

    monkeypatch.setattr(dispatcher, "task_queue_api_secret", lambda: "s3cret")
    monkeypatch.setattr(dispatcher.httpx, "post", _post)
    return calls


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# --- outcomes -----------------------------------------------------------------


@pytest.mark.parametrize("code", [0, 3])
def test_an_exit_code_is_recorded_and_returned(runs, code):
    run = runs(py(f"import time, sys; time.sleep(0.3); sys.exit({code})"))
    run.write_record()
    assert run.finish() == code
    rec = run.record()
    assert rec["exit_code"] == code
    assert rec["reaped"] == "exited"
    assert rec["ended"]
    assert isinstance(rec["child_pid"], int) and rec["child_pid"] != rec["pid"]
    assert isinstance(rec["child_pid_start_ticks"], int)


def test_a_signal_killed_session_records_the_signal_and_no_code(runs):
    run = runs(["sh", "-c", "sleep 0.3; kill -KILL $$"])
    run.write_record()
    assert run.finish() == 128 + signal.SIGKILL
    rec = run.record()
    assert rec["exit_code"] is None
    assert rec["reaped"] == "signal:SIGKILL"


def test_a_session_that_exits_before_the_record_exists_still_lands(runs):
    run = runs(py("import sys; sys.exit(5)"))
    time.sleep(0.6)  # the session is long gone; the dispatcher's write is "late"
    assert not run.path.exists()
    run.write_record()
    assert run.finish() == 5
    rec = run.record()
    assert (rec["exit_code"], rec["reaped"]) == (5, "exited")


def test_a_session_that_cannot_start_records_127(runs):
    run = runs(["/nonexistent/claude", "-p", "x"])
    run.write_record()
    assert run.finish() == run_wrap.EXIT_NOT_STARTED
    rec = run.record()
    assert (rec["exit_code"], rec["reaped"]) == (127, "exited")
    assert "session failed to start" in run.log.read_text()


def test_the_session_argv_reaches_the_child_byte_for_byte(runs, tmp_path):
    out = tmp_path / "argv.json"
    awkward = ["a b", "'q'", '"dq"', "$HOME", "--record", "--", "x;y", "", "ünï"]
    run = runs(
        py(f"import json, sys; open({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))") + awkward
    )
    run.write_record()
    assert run.finish() == 0
    assert json.loads(out.read_text()) == awkward


# --- the record is only this run's, and only a regular file -------------------


@pytest.fixture
def in_process(real_popen, monkeypatch, tmp_path):
    """Run main() in this process with a short record wait and no signal handlers."""
    home = tmp_path / "home"
    launch_dir = home / ".claude" / "comms" / "artifacts" / "task-launches"
    launch_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(run_wrap, "RECORD_WAIT_SECONDS", 0.4)
    monkeypatch.setattr(run_wrap, "FORWARDED_SIGNALS", ())

    def _main(argv, *, name="developer-aaaaaaaa.json", run_id=None):
        run_id = run_id or str(uuid.uuid4())
        path = launch_dir / name
        return run_wrap.main(td.wrap_argv(path, run_id, argv)[4:]), path, run_id

    _main.dir = launch_dir
    return _main


def test_a_record_that_never_appears_is_not_created(in_process, capsys):
    code, path, _ = in_process(py("import sys; sys.exit(4)"))
    assert code == 4
    assert not path.exists()
    assert list(in_process.dir.iterdir()) == []
    err = capsys.readouterr().err
    assert "was not available (missing)" in err
    assert "could not be updated (missing)" in err


def test_a_record_with_another_run_id_is_not_written(in_process):
    path = in_process.dir / "developer-aaaaaaaa.json"
    other = {"run_id": str(uuid.uuid4()), "ended": None, "exit_code": None}
    td.atomic_write_json(path, other)
    code, _, _ = in_process(py("import sys; sys.exit(2)"))
    assert code == 2
    assert json.loads(path.read_text()) == other


def test_a_stale_record_from_an_earlier_run_does_not_end_the_record_wait(runs):
    """A relaunch finds the previous run's record until the dispatcher's write lands (F-01)."""
    run = runs(py("import time; time.sleep(3)"))
    stale = {"run_id": str(uuid.uuid4()), "ended": "2026-12-01T00:00:00+00:00", "exit_code": 0}
    td.atomic_write_json(run.path, stale)
    time.sleep(0.5)  # the wrapper has read the stale record at least once
    run.write_record()
    child = run.wait_child_recorded()
    assert child != run.proc.pid
    assert run.record()["ended"] is None
    assert run.finish() == 0
    assert run.record()["child_pid"] == child


def test_a_symlinked_record_is_not_followed(in_process, tmp_path):
    run_id = str(uuid.uuid4())
    target = tmp_path / "elsewhere.json"
    original = json.dumps({"run_id": run_id, "ended": None})
    target.write_text(original)
    (in_process.dir / "developer-aaaaaaaa.json").symlink_to(target)
    code, path, _ = in_process(py("pass"), run_id=run_id)
    assert code == 0
    assert target.read_text() == original
    assert path.is_symlink()


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--record", "x", "--run-id", "y"],
        ["--run-id", "{uuid}", "--record", "{good}", "--", "true"],
        ["--record", "relative/developer-aaaaaaaa.json", "--run-id", "{uuid}", "--", "true"],
        ["--record", "/tmp/developer-aaaaaaaa.json", "--run-id", "{uuid}", "--", "true"],
        ["--record", "{dir}/../developer-aaaaaaaa.json", "--run-id", "{uuid}", "--", "true"],
        ["--record", "{dir}/Developer-aaaaaaaa.json", "--run-id", "{uuid}", "--", "true"],
        ["--record", "{dir}/developer-aaaaaaaa.log", "--run-id", "{uuid}", "--", "true"],
        ["--record", "{good}", "--run-id", "not-a-uuid", "--", "true"],
        ["--record", "{good}", "--run-id", "{uuid}", "true"],
    ],
)
def test_malformed_wrapper_args_start_nothing(in_process, tmp_path, args):
    marker = tmp_path / "started"
    fill = {
        "{uuid}": str(uuid.uuid4()),
        "{good}": str(in_process.dir / "developer-aaaaaaaa.json"),
        "{dir}": str(in_process.dir),
    }
    argv = []
    for a in args:
        for k, v in fill.items():
            a = a.replace(k, v)
        argv.append(a)
    if argv and argv[-1] == "true":
        argv[-1:] = py(f"open({str(marker)!r}, 'w')")
    assert run_wrap.main(argv) == 2
    assert not marker.exists()


def test_wrap_argv_is_accepted_by_the_wrapper_at_the_production_launch_dir():
    """The builder and the parser agree, at the path a real tick uses.

    If they didn't, every launch would exit 2 before starting its session. conftest
    redirects HOME for the whole suite, so both sides resolve the same tmp home here.
    """
    assert _PRODUCTION_LAUNCH_DIR == run_wrap.launch_dir()
    argv = ["claude", "-p", "--dangerously-skip-permissions", "You have a pending task."]
    run_id = str(uuid.uuid4())
    for name in ("developer-0123abcd.json", "security-invalid-.json", "steward-ffffffff.json"):
        wrapped = td.wrap_argv(_PRODUCTION_LAUNCH_DIR / name, run_id, argv)
        assert run_wrap.parse_args(wrapped[4:]) == (_PRODUCTION_LAUNCH_DIR / name, run_id, argv)


def test_the_wrapper_does_not_import_cli(real_popen):
    """cli loads the roster at import and raises without one; the wrapper must not.

    Checked in a fresh interpreter, so any spelling of the import, or a transitive one,
    fails it (audit F-07).
    """
    out = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, task_dispatcher.run_wrap; print('task_dispatcher.cli' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "False"


# --- the invariant: a killed wrapper must not get a working agent swept -------


def test_a_killed_wrapper_keeps_its_live_session_counted(
    runs, dispatcher, monkeypatch, real_pid_alive, api, write_task
):
    run = runs(["sleep", "30"])
    monkeypatch.setattr(dispatcher, "LAUNCH_DIR", run.dir)
    _, task = write_task(target_agent="developer", status="in-progress")
    run.write_record(task_id=task["id"])
    child = run.wait_child_recorded()

    run.proc.kill()
    run.proc.wait()  # reap it, so its pid is really gone and not a zombie of this test
    assert not dispatcher.pid_alive(run.proc.pid)
    assert dispatcher.pid_alive(child)

    assert [r["run_id"] for r in dispatcher.live_runs()] == [run.run_id]
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert api == []
    assert run.record()["ended"] is None

    os.kill(child, signal.SIGKILL)
    wait_for(lambda: not dispatcher.pid_alive(child), "the orphaned session to be reaped")
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    rec = run.record()
    assert (rec["reaped"], rec["exit_code"]) == ("pid-gone", None)
    assert len(api) == 1
    assert "exit code unknown (its wrapper was killed" in api[0]["body"]["note"]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_to_the_wrapper_reaches_the_session(runs, tmp_path, signum):
    ready = tmp_path / "ready"
    run = runs(
        py(
            "import signal, sys, time\n"
            f"signal.signal({int(signum)}, lambda *a: sys.exit(7))\n"
            f"open({str(ready)!r}, 'w').close()\n"
            "time.sleep(30)\n"
        )
    )
    run.write_record()
    wait_for(ready.exists, "the session to install its handler")
    run.wait_child_recorded()
    run.proc.send_signal(signum)
    assert run.finish() == 7
    assert (run.record()["exit_code"], run.record()["reaped"]) == (7, "exited")


def test_an_overrun_keeps_its_slot_and_the_real_exit_closes_it(
    runs, dispatcher, monkeypatch, tmp_path, bus, real_pid_alive
):
    """1.15.0: past MAX_RUN_SECONDS the run is alerted, not closed; the wrapper closes it."""
    go = tmp_path / "go"
    run = runs(
        py(
            "import os, sys, time\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
            "sys.exit(9)\n"
        )
    )
    monkeypatch.setattr(dispatcher, "LAUNCH_DIR", run.dir)
    monkeypatch.setattr(dispatcher, "MAX_RUN_SECONDS", 1)
    sent = []
    monkeypatch.setattr(dispatcher, "matrix_notify", lambda room, t, b: sent.append(room) or True)
    run.write_record(started="2026-01-01T00:00:00+00:00")
    run.wait_child_recorded()

    assert dispatcher.reap_runs() == []
    held = run.record()
    assert held["ended"] is None and held["overrun_alerted"]
    assert len(dispatcher.launched_runs()) == 1
    assert sent == ["alerts"]

    go.touch()
    assert run.finish() == 9
    rec = run.record()
    assert rec["reaped"] == "exited" and rec["exit_code"] == 9
    assert rec["overrun_alerted"] == held["overrun_alerted"]  # the wrapper kept the marker

    # run.ended goes out once, for the wrapper's close.
    assert len(dispatcher.reap_runs()) == 1
    assert dispatcher.reap_runs() == []
    assert [e for e, _ in bus] == ["run.ended"]
    assert sent == ["alerts"]


def test_a_record_an_older_dispatcher_closed_max_runtime_still_takes_the_code(
    runs, dispatcher, monkeypatch, tmp_path, bus, real_pid_alive
):
    """A run released by a pre-1.15.0 tick is still alive at the upgrade: run_wrap keeps
    the old `ended`/`reaped` and records the session's end beside them."""
    go = tmp_path / "go"
    run = runs(
        py(
            "import os, sys, time\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
            "sys.exit(9)\n"
        )
    )
    monkeypatch.setattr(dispatcher, "LAUNCH_DIR", run.dir)
    run.write_record(
        started="2026-01-01T00:00:00+00:00",
        ended="2026-01-01T06:00:01+00:00",
        reaped="max-runtime",
        run_ended_emitted=True,
    )
    run.wait_child_recorded()
    assert dispatcher.launched_runs() == []

    go.touch()
    assert run.finish() == 9
    rec = run.record()
    assert rec["reaped"] == "max-runtime" and rec["ended"] == "2026-01-01T06:00:01+00:00"
    assert rec["exit_code"] == 9
    assert rec["outcome"] == "exited" and rec["exited"]
    assert dispatcher.reap_runs() == []
    assert bus == []


# --- run.ended for a wrapper-closed record, and the sweep note ----------------


def _closed(dispatcher, name="developer-aaaaaaaa.json", **kw) -> Path:
    rec = {
        "run_id": "r-" + name,
        "task_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "agent": "developer",
        "launched_by": "dispatcher",
        "started": td.now_iso(),
        "pid": 1,
        "pid_start_ticks": 1,
        "ended": td.now_iso(),
        "exit_code": 3,
        "reaped": "exited",
        "log_path": "/tmp/x.log",
    }
    rec.update(kw)
    path = dispatcher.LAUNCH_DIR / name
    dispatcher.atomic_write_json(path, rec)
    return path


def test_run_ended_is_emitted_once_for_a_wrapper_closed_record(dispatcher, bus):
    path = _closed(dispatcher)
    dead = dispatcher.reap_runs()
    assert [r["run_id"] for r in dead] == ["r-developer-aaaaaaaa.json"]
    assert [e for e, _ in bus] == ["run.ended"]
    assert bus[0][1]["metadata"]["exit_code"] == 3
    assert bus[0][1]["metadata"]["reaped"] == "exited"
    assert json.loads(path.read_text())["run_ended_emitted"] is True

    assert dispatcher.reap_runs() == []
    assert len(bus) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"launched_by": "plugin"},  # the plugin's own Starts: not this dispatcher's to announce
        {"reaped": "pid-gone", "exit_code": None},  # closed by a pre-1.8.0 reaper
        {"reaped": "max-runtime", "exit_code": None},
        {"run_ended_emitted": True},
    ],
)
def test_records_the_wrapper_did_not_close_are_not_announced(dispatcher, bus, fields):
    _closed(dispatcher, **fields)
    assert dispatcher.reap_runs() == []
    assert bus == []


def test_a_wrapper_closed_run_sweeps_a_task_left_in_progress(dispatcher, bus, api, write_task):
    _, task = write_task(target_agent="developer", status="in-progress")
    _closed(dispatcher, task_id=task["id"])
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1
    assert "in-progress: exit 3 (agent developer" in api[0]["body"]["note"]


@pytest.mark.parametrize(
    ("record", "text"),
    [
        ({"exit_code": 0, "reaped": "exited"}, "exited 0 without closing its task"),
        ({"exit_code": 3, "reaped": "exited"}, "exit 3"),
        ({"exit_code": None, "reaped": "signal:SIGKILL"}, "killed by SIGKILL"),
        ({"exit_code": None, "reaped": "pid-gone"}, "exit code unknown (its wrapper was killed"),
        ({"exit_code": True, "reaped": "exited"}, "exit code unknown"),
        ({"exit_code": None, "reaped": "signal:$(boom)"}, "exit code unknown"),
        ({"exit_code": None, "reaped": "signal:SIGKILL\n$(boom)"}, "exit code unknown"),
        ({"exit_code": None, "reaped": "signal:SIGKILL$(boom)"}, "exit code unknown"),
    ],
)
def test_the_sweep_note_says_what_is_known(dispatcher, api, write_task, record, text):
    _, task = write_task(target_agent="developer", status="in-progress")
    dispatcher.sweep_dead_runs([{"task_id": task["id"], "run_id": "r", **record}])
    assert text in api[0]["body"]["note"]
    assert "$(boom)" not in api[0]["body"]["note"]


# --- every launcher is wrapped, and the wrapper points at its own record ------


def _assert_bound(launch: dict, record_path: Path) -> None:
    """The wrapper's --record is the record written, and its --run-id is that record's."""
    session, wrap = unwrap_launch(launch["wrapped"])
    assert session == launch["argv"]
    assert wrap["record"] == str(record_path)
    assert wrap["run_id"] == json.loads(record_path.read_text())["run_id"]


def test_a_headless_launch_is_wrapped_and_bound(dispatcher, launches, launchable, write_task):
    _, t = write_task(target_agent="developer", workflow_mode="auto")
    assert dispatcher.launch_agent_headless(t)
    assert launches[0]["argv"][:2] == ["claude", "-p"]
    _assert_bound(launches[0], dispatcher.LAUNCH_DIR / "developer-00000001.json")


def test_a_run_as_launch_wraps_the_whole_sudo_argv(
    dispatcher, launches, launchable, monkeypatch, tmp_path
):
    launcher = tmp_path / "run-steward.sh"
    launcher.write_text("#!/bin/bash\n--run-id\n")
    launcher.chmod(0o755)
    monkeypatch.setitem(dispatcher.AGENT_RUN_AS, "steward", ("agent-steward", str(launcher)))
    task = {"id": "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff", "target_agent": "steward"}
    assert dispatcher.launch_agent_headless({**task, "workflow_mode": "auto"})
    assert launches[0]["argv"][:5] == ["sudo", "-n", "-u", "agent-steward", str(launcher)]
    _assert_bound(launches[0], dispatcher.LAUNCH_DIR / "steward-bbbbbbbb.json")


def test_an_audit_launch_is_wrapped_and_bound(
    dispatcher, launches, monkeypatch, audit_root, write_task
):
    monkeypatch.setattr(dispatcher, "anthropic_creds_usable", lambda env: True)
    monkeypatch.setattr(dispatcher, "load_agent_env", lambda a: {"SCOPED_MCP_BEARER_TOKEN": "x"})
    (audit_root / "some-build").mkdir()
    (audit_root / "some-build" / "request.md").write_text("audit me")
    path, t = write_task(
        target_agent="security",
        task_type="audit",
        payload={"request": str(audit_root / "some-build" / "request.md")},
    )
    assert dispatcher.launch_security_audit(path, t) is True
    assert launches[0]["argv"][:3] == ["claude", "-p", "--dangerously-skip-permissions"]
    assert launches[0]["argv"][-1].startswith("Run security audit for build: some-build.")
    _assert_bound(launches[0], dispatcher.LAUNCH_DIR / f"security-{t['id'][:8]}.json")


# --- the refusals and error paths, in process ---------------------------------


def test_read_record_refuses_what_is_not_a_small_json_object(tmp_path):
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    assert run_wrap.read_record(fifo) is None  # opened non-blocking, refused by fstat
    assert run_wrap.read_record(tmp_path / "absent.json") is None
    big = tmp_path / "big.json"
    big.write_text('{"x": "' + "a" * run_wrap.RECORD_MAX + '"}')
    assert run_wrap.read_record(big) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert run_wrap.read_record(bad) is None
    arr = tmp_path / "arr.json"
    arr.write_text("[1, 2]")
    assert run_wrap.read_record(arr) is None


def test_a_failed_record_write_leaves_no_tmp_file(tmp_path, monkeypatch):
    d = tmp_path / "launches"
    d.mkdir()
    path = d / "developer-aaaaaaaa.json"

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(run_wrap.json, "dump", boom)
    with pytest.raises(OSError):
        run_wrap.write_record(path, {"run_id": "r"})
    assert list(d.iterdir()) == []


def test_update_record_reports_a_missing_directory_as_an_error(tmp_path):
    path = tmp_path / "gone" / "developer-aaaaaaaa.json"
    assert run_wrap.update_record(path, "r", lambda rec: None) == "error"


def test_an_unknown_signal_number_is_named_by_its_number():
    assert run_wrap.signal_name(signal.SIGKILL) == "SIGKILL"
    assert run_wrap.signal_name(200) == "200"


def test_the_reaper_does_not_overwrite_a_record_the_wrapper_just_closed(
    dispatcher, bus, live_pids, monkeypatch
):
    """iter_run_records read it open; by the time the reaper holds the lock it is ended."""
    path = _closed(dispatcher)
    stale = {**json.loads(path.read_text()), "ended": None, "reaped": None, "exit_code": None}
    monkeypatch.setattr(dispatcher, "iter_run_records", lambda: [(path, stale)])
    assert dispatcher.reap_runs() == []
    on_disk = json.loads(path.read_text())
    assert (on_disk["reaped"], on_disk["exit_code"]) == ("exited", 3)
    assert bus == []


def test_close_and_announce_degrade_when_the_launch_dir_is_gone(dispatcher, bus, tmp_path):
    path = tmp_path / "gone" / "developer-aaaaaaaa.json"
    rec = {"run_id": "r", "launched_by": "dispatcher", "ended": "x", "reaped": "exited"}
    assert dispatcher._close_record(path, rec, "pid-gone") is None
    assert dispatcher._announce_wrapper_close(path, rec) is None
    assert bus == []


def test_an_announced_record_is_not_announced_again_even_from_a_stale_read(
    dispatcher, bus, monkeypatch
):
    path = _closed(dispatcher, run_ended_emitted=True)
    stale = {**json.loads(path.read_text())}
    stale.pop("run_ended_emitted")
    monkeypatch.setattr(dispatcher, "iter_run_records", lambda: [(path, stale)])
    assert dispatcher.reap_runs() == []
    assert bus == []


def test_atomic_write_json_does_not_write_through_a_planted_tmp_link(dispatcher, tmp_path):
    """FW-25: the launch dir is shared, so the tmp name must not follow a link."""
    d = tmp_path / "launches"
    d.mkdir()
    target = tmp_path / "victim.txt"
    target.write_text("untouched")
    path = d / "developer-aaaaaaaa.json"
    (d / f"developer-aaaaaaaa.{os.getpid()}.tmp").symlink_to(target)
    with pytest.raises(OSError):
        dispatcher.atomic_write_json(path, {"run_id": "r"})
    assert target.read_text() == "untouched"
    assert not path.exists()


def test_the_sweep_note_prints_child_pid_only_as_an_int(dispatcher, api, write_task):
    """OE-16: a record is a same-uid file; its child_pid reaches task history only as an int."""
    _, task = write_task(target_agent="developer", status="in-progress")
    rec = {"task_id": task["id"], "run_id": "r", "exit_code": 1, "child_pid": "1\nInjected"}
    dispatcher.sweep_dead_runs([rec])
    note = api[0]["body"]["note"]
    assert "Injected" not in note and "child pid None" in note


def test_a_held_launch_dir_lock_times_out_instead_of_hanging_the_tick(
    dispatcher, bus, live_pids, monkeypatch
):
    """Any same-uid process can flock the launch dir. The tick must not wait on it forever."""
    import fcntl

    monkeypatch.setattr(run_wrap, "LOCK_TIMEOUT_SECONDS", 0.3)
    path = _closed(dispatcher, reaped=None, ended=None, exit_code=None)
    fd = os.open(dispatcher.LAUNCH_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = time.monotonic()
        assert dispatcher.reap_runs() == []  # pid-gone close could not take the lock
        assert time.monotonic() - start < 5
        assert run_wrap.update_record(path, "r-developer-aaaaaaaa.json", lambda r: None) == "error"
    finally:
        os.close(fd)
    assert json.loads(path.read_text())["ended"] is None
    # Released: the next tick closes it.
    assert [r["reaped"] for r in dispatcher.reap_runs()] == ["pid-gone"]
