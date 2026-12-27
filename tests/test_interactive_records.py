"""Interactive run records: sessions nobody launched hold a slot.

A managed hook (host-forge/scripts session-run-record-hook.py) writes one record per
interactive session under task-launches/interactive/. The dispatcher counts them toward
both caps and does nothing else with them: no sweep, no run.ended, no task touched.

CloudCLI runs one `claude` process per turn, so an idle record counts on time (the grace),
and a CloudCLI record also counts while its process is held after the turn.
"""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "interactive-record.json"
SESSION = "66b90f4d-fcb3-417c-96f8-599987b28c28"
OTHER_SESSION = "0e0e0e0e-1111-4222-8333-444444444444"


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def _write(dispatcher, *, name: str | None = None, **kw) -> Path:
    rec = json.loads(FIXTURE.read_text())
    rec["state_since"] = _ago(1)
    rec.update(kw)
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / (name or f"{rec['agent']}-{rec['session_id']}.json")
    path.write_text(json.dumps(rec))
    return path


def _launch_record(dispatcher, agent: str, pid: int, started: str | None = None) -> None:
    dispatcher.atomic_write_json(
        dispatcher.LAUNCH_DIR / f"{agent}-{pid:08d}.json",
        {
            "run_id": f"r{pid}",
            "task_id": f"{pid:08d}",
            "agent": agent,
            "launched_by": "dispatcher",
            "started": started or dispatcher.now_iso(),
            "pid": pid,
            "ended": None,
        },
    )


# --- The schema --------------------------------------------------------------


def test_the_fixture_is_a_valid_record(dispatcher):
    """The fixture is the schema's one example; the hook's tests load a vendored copy."""
    rec = json.loads(FIXTURE.read_text())
    assert rec["schema"] == dispatcher.INTERACTIVE_SCHEMA
    assert dispatcher._valid_interactive(rec, f"developer-{SESSION}.json")


@pytest.mark.parametrize(
    "change",
    [
        {"schema": 2},
        {"launched_by": "dispatcher"},
        {"agent": "writer"},  # the filename says developer
        {"session_id": OTHER_SESSION},
        {"state": "thinking"},
        {"pid": "1"},
        {"pid": True},
        {"pid": 0},
    ],
)
def test_a_record_that_disagrees_with_the_schema_is_ignored(dispatcher, live_pids, change):
    live_pids.add(1625385)
    _write(dispatcher, name=f"developer-{SESSION}.json", **change)
    assert dispatcher.interactive_runs() == []


@pytest.mark.parametrize(
    "name",
    [
        "developer.json",
        f"Developer-{SESSION}.json",
        f"developer-{SESSION}.json.tmp",
    ],
)
def test_a_badly_named_file_is_ignored(dispatcher, live_pids, name):
    live_pids.add(1625385)
    _write(dispatcher, name=name)
    assert dispatcher.interactive_runs() == []


@pytest.mark.parametrize(
    ("agent", "session", "name"),
    [
        # Each record agrees with its name, so only the name gate can refuse it.
        ("a" * 33, SESSION, None),  # agent part over 32 characters
        ("developer", "not-a-uuid", None),
        ("developer", SESSION.upper(), None),
        # A valid name followed by more text: fullmatch refuses it, match would not.
        ("developer", SESSION, f"developer-{SESSION}.jsonx.json"),
    ],
)
def test_the_name_gate_refuses_a_record_that_agrees_with_a_bad_name(
    dispatcher, live_pids, agent, session, name
):
    live_pids.add(1625385)
    _write(dispatcher, agent=agent, session_id=session, name=name)
    assert dispatcher.interactive_runs() == []


def test_a_32_character_agent_name_is_accepted(dispatcher, live_pids):
    live_pids.add(1625385)
    _write(dispatcher, agent="a" * 32)
    assert len(dispatcher.interactive_runs()) == 1


def test_an_agent_name_with_a_dash_parses(dispatcher, live_pids):
    live_pids.add(1625385)
    _write(dispatcher, agent="claudebox-dev")
    assert [r["agent"] for r in dispatcher.interactive_runs()] == ["claudebox-dev"]


# --- Counting ------------------------------------------------------------------


def test_busy_with_a_live_pid_counts(dispatcher, live_pids):
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    assert len(dispatcher.interactive_runs()) == 1


def test_busy_with_a_dead_pid_does_not_count(dispatcher, live_pids):
    """A turn that crashed with no Stop hook: its process is gone."""
    _write(dispatcher, state="busy", state_since=_ago(1))
    assert dispatcher.interactive_runs() == []


def test_idle_inside_the_grace_counts_with_its_process_gone(dispatcher, live_pids):
    """CloudCLI's process exits when the turn ends: the grace is counted on time alone."""
    _write(dispatcher, state="idle", state_since=_ago(60))
    assert len(dispatcher.interactive_runs()) == 1


def test_idle_past_the_grace_does_not_count(dispatcher, live_pids):
    _write(dispatcher, state="idle", state_since=_ago(601))
    assert dispatcher.interactive_runs() == []


def test_a_held_cloudcli_process_counts_past_the_grace(dispatcher, live_pids):
    """Background work outstanding: CloudCLI holds the process, the session isn't done."""
    live_pids.add(1625385)
    _write(dispatcher, state="idle", state_since=_ago(1800), entrypoint="claudecodeui")
    assert len(dispatcher.interactive_runs()) == 1


def test_an_idle_terminal_session_stops_counting_after_the_grace(dispatcher, live_pids):
    """A terminal `claude` left open idle would otherwise hold its agent forever."""
    live_pids.add(1625385)
    _write(dispatcher, state="idle", state_since=_ago(601), entrypoint="cli")
    assert dispatcher.interactive_runs() == []


@pytest.mark.parametrize("grace", [0, -1])
def test_a_non_positive_grace_never_counts_idle(dispatcher, live_pids, monkeypatch, grace):
    monkeypatch.setattr(dispatcher, "INTERACTIVE_IDLE_GRACE_SECONDS", grace)
    live_pids.add(1625385)
    _write(dispatcher, state="idle", state_since=_ago(1), entrypoint="claudecodeui")
    assert dispatcher.interactive_runs() == []
    _write(dispatcher, state="busy")
    assert len(dispatcher.interactive_runs()) == 1


def test_ended_never_counts(dispatcher, live_pids):
    live_pids.add(1625385)
    _write(dispatcher, state="ended", state_since=_ago(1))
    assert dispatcher.interactive_runs() == []


@pytest.mark.parametrize("since", ["yesterday", None, 5])
def test_an_unreadable_state_since_is_not_inside_the_grace(dispatcher, live_pids, since):
    _write(dispatcher, state="idle", state_since=since)
    assert dispatcher.interactive_runs() == []


def test_a_naive_state_since_is_read_as_utc(dispatcher, live_pids):
    naive = (datetime.now(UTC) - timedelta(seconds=30)).replace(tzinfo=None).isoformat()
    _write(dispatcher, state="idle", state_since=naive)
    assert len(dispatcher.interactive_runs()) == 1


def test_a_reused_pid_does_not_count(dispatcher, real_pid_alive):
    """This process is alive, but not with these start ticks: someone else's pid now."""
    ticks = dispatcher.pid_start_ticks(os.getpid())
    _write(dispatcher, state="busy", pid=os.getpid(), pid_start_ticks=ticks + 1)
    assert dispatcher.interactive_runs() == []
    _write(dispatcher, state="busy", pid=os.getpid(), pid_start_ticks=ticks)
    assert len(dispatcher.interactive_runs()) == 1


# --- The read is bounded -------------------------------------------------------


def test_a_symlinked_record_is_not_followed(dispatcher, live_pids, tmp_path):
    live_pids.add(1625385)
    real = tmp_path / "elsewhere.json"
    rec = json.loads(FIXTURE.read_text())
    rec["state_since"] = _ago(1)
    real.write_text(json.dumps(rec))
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    (d / f"developer-{SESSION}.json").symlink_to(real)
    assert dispatcher.interactive_runs() == []


def test_a_fifo_is_skipped_without_blocking(dispatcher, live_pids):
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    os.mkfifo(d / f"developer-{SESSION}.json")
    assert dispatcher.interactive_runs() == []


def test_a_symlinked_directory_is_not_read(dispatcher, live_pids, tmp_path):
    """Not followed, and not read as "no sessions" either: it holds, like any directory
    that exists and can't be read."""
    live_pids.add(1625385)
    real = tmp_path / "real-interactive"
    real.mkdir()
    rec = json.loads(FIXTURE.read_text())
    rec["state_since"] = _ago(1)
    (real / f"developer-{SESSION}.json").write_text(json.dumps(rec))
    dispatcher.interactive_dir().symlink_to(real)
    assert dispatcher.interactive_runs() is None
    assert "unreadable" in dispatcher.slot_denial("writer")


def test_an_oversized_record_is_skipped(dispatcher, live_pids):
    live_pids.add(1625385)
    _write(dispatcher, padding="x" * dispatcher.INTERACTIVE_RECORD_MAX_BYTES)
    assert dispatcher.interactive_runs() == []


def test_a_corrupt_record_is_skipped(dispatcher, live_pids):
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    (d / f"developer-{SESSION}.json").write_text("{not json")
    assert dispatcher.interactive_runs() == []


def test_a_missing_directory_is_no_sessions(dispatcher, live_pids):
    assert dispatcher.interactive_runs() == []
    assert dispatcher.slot_denial("developer") is None


def test_over_the_file_cap_every_launch_holds(dispatcher, live_pids, monkeypatch, caplog):
    """Fails closed: skipping files would let a flood hide a real session."""
    monkeypatch.setattr(dispatcher, "INTERACTIVE_MAX_FILES", 3)
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    for i in range(4):
        (d / f"x{i}.json").write_text("{}")
    assert dispatcher.interactive_runs() is None
    denial = dispatcher.slot_denial("writer")
    assert denial is not None and "holding every launch" in denial
    assert "not read" in caplog.text
    assert dispatcher.prune_interactive_records() == 0
    assert len(list(d.iterdir())) == 4


# --- The caps ----------------------------------------------------------------


def test_a_busy_session_holds_its_agents_slot_and_names_itself(dispatcher, live_pids, monkeypatch):
    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    denial = dispatcher.slot_denial("developer")
    assert denial is not None and "per-agent cap" in denial
    assert "interactive developer 66b90f4d" in denial
    assert dispatcher.slot_denial("writer") is None


def test_interactive_sessions_count_toward_the_global_cap(dispatcher, live_pids, monkeypatch):
    monkeypatch.setattr(dispatcher, "MAX_CONCURRENT_RUNS", 2)
    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 0)
    live_pids.update({1625385, 11})
    _write(dispatcher, state="busy")
    _launch_record(dispatcher, "writer", 11)
    denial = dispatcher.slot_denial("sysadmin")
    assert denial is not None and "global cap" in denial
    assert "interactive developer 66b90f4d" in denial and "writer" in denial


def test_one_session_counts_once(dispatcher, live_pids, monkeypatch):
    """Every hook event rewrites the same file: a session is one record, one slot."""
    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 2)
    live_pids.add(1625385)
    for state in ("idle", "busy", "idle", "busy"):
        _write(dispatcher, state=state)
    assert len(dispatcher.live_runs()) == 1
    assert dispatcher.slot_denial("developer") is None


def test_two_sessions_of_one_agent_count_twice(dispatcher, live_pids, monkeypatch):
    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 2)
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    _write(dispatcher, state="idle", session_id=OTHER_SESSION)
    assert "2/2" in dispatcher.slot_denial("developer")


def test_a_held_launch_stays_submitted(
    dispatcher, live_pids, monkeypatch, launchable, write_task, launches
):
    """The whole point: a fixer for developer waits while Ted's developer session works."""
    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    path, _ = write_task(target_agent="developer", workflow_mode="auto", requires_approval=False)
    dispatcher.process_submitted(dispatcher.load_manifests())
    assert launches == []
    assert "status: submitted" in path.read_text()


# --- They never touch a task --------------------------------------------------


def test_interactive_records_are_never_reaped_or_announced(dispatcher, live_pids, monkeypatch):
    events = []
    monkeypatch.setattr(dispatcher, "bus_log", lambda *a, **k: events.append(a))
    swept = []
    monkeypatch.setattr(dispatcher, "control_api_update", lambda *a: swept.append(a) or True)
    _write(dispatcher, state="busy")  # pid dead
    before = {p.name: p.read_bytes() for p in dispatcher.interactive_dir().iterdir()}
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert events == [] and swept == []
    after = {p.name: p.read_bytes() for p in dispatcher.interactive_dir().iterdir()}
    assert before == after
    assert [n for n, _ in dispatcher.iter_run_records()] == []


# --- Pruning ------------------------------------------------------------------


def test_a_dead_record_that_no_longer_counts_is_pruned(dispatcher, live_pids):
    path = _write(dispatcher, state="idle", state_since=_ago(700))
    assert dispatcher.prune_interactive_records() == 1
    assert not path.exists()


def test_a_record_inside_its_grace_is_kept_though_its_pid_is_dead(dispatcher, live_pids):
    path = _write(dispatcher, state="idle", state_since=_ago(60))
    assert dispatcher.prune_interactive_records() == 0
    assert path.exists()


def test_an_ended_record_with_a_live_pid_is_kept_for_a_day(dispatcher, live_pids):
    live_pids.add(1625385)
    recent = _write(dispatcher, state="ended", state_since=_ago(3600))
    old = _write(dispatcher, state="ended", state_since=_ago(25 * 3600), session_id=OTHER_SESSION)
    assert dispatcher.prune_interactive_records() == 1
    assert recent.exists() and not old.exists()


def test_pruning_is_bounded_per_tick(dispatcher, live_pids, monkeypatch):
    monkeypatch.setattr(dispatcher, "INTERACTIVE_PRUNE_PER_TICK", 2)
    for i in range(5):
        _write(
            dispatcher,
            state="idle",
            state_since=_ago(700),
            session_id=f"0e0e0e0e-1111-4222-8333-44444444444{i}",
        )
    assert dispatcher.prune_interactive_records() == 2
    assert len(list(dispatcher.interactive_dir().iterdir())) == 3


def test_a_record_replaced_since_it_was_read_is_kept(dispatcher, live_pids, monkeypatch):
    """The hook writes by rename: a new inode is a new record, not the one judged dead."""
    path = _write(dispatcher, state="idle", state_since=_ago(700))
    real_read = dispatcher._read_interactive_dir

    def read_then_replace():
        out = real_read()
        _write(dispatcher, state="busy", name=path.name + ".new")
        os.rename(path.with_name(path.name + ".new"), path)
        return out

    monkeypatch.setattr(dispatcher, "_read_interactive_dir", read_then_replace)
    assert dispatcher.prune_interactive_records() == 0
    assert json.loads(path.read_text())["state"] == "busy"


def test_a_record_the_hook_replaces_during_the_prune_is_kept(dispatcher, live_pids, monkeypatch):
    """The hook's rename can land after prune has checked the inode. Prune moves the name
    aside before it checks, so the unlink can only hit the inode it judged."""
    path = _write(dispatcher, state="idle", state_since=_ago(700))
    real_read = dispatcher._read_interactive_dir
    real_stat = dispatcher.os.stat
    armed = []

    def read():
        out = real_read()
        armed.append(True)
        return out

    def stat_then_hook(name, *a, **kw):
        st = real_stat(name, *a, **kw)
        if armed:
            armed.clear()
            _write(dispatcher, state="busy", name=path.name + ".new")
            os.rename(path.with_name(path.name + ".new"), path)
        return st

    monkeypatch.setattr(dispatcher, "_read_interactive_dir", read)
    monkeypatch.setattr(dispatcher.os, "stat", stat_then_hook)
    assert dispatcher.prune_interactive_records() == 1  # the judged inode, moved aside
    assert json.loads(path.read_text())["state"] == "busy"
    assert sorted(p.name for p in dispatcher.interactive_dir().iterdir()) == [path.name]


def test_a_put_back_record_is_not_overwritten_by_an_older_one(dispatcher, live_pids, monkeypatch):
    """When the moved inode is not the one judged it goes back, but never over a newer record."""
    path = _write(dispatcher, state="idle", state_since=_ago(700))
    real_read = dispatcher._read_interactive_dir
    real_rename = dispatcher.os.rename

    def read_then_replace():
        out = real_read()
        _write(dispatcher, state="busy", name=path.name + ".new")
        real_rename(path.with_name(path.name + ".new"), path)
        return out

    def rename_then_newer(src, dst, *a, **kw):
        real_rename(src, dst, *a, **kw)
        if str(dst).startswith(".prune-"):
            _write(dispatcher, state="busy", pid=1625386, name=path.name + ".newer")
            real_rename(path.with_name(path.name + ".newer"), path)

    monkeypatch.setattr(dispatcher, "_read_interactive_dir", read_then_replace)
    monkeypatch.setattr(dispatcher.os, "rename", rename_then_newer)
    assert dispatcher.prune_interactive_records() == 0
    assert json.loads(path.read_text())["pid"] == 1625386
    assert sorted(p.name for p in dispatcher.interactive_dir().iterdir()) == [path.name]


def test_the_tick_prunes(dispatcher, live_pids, monkeypatch):
    path = _write(dispatcher, state="idle", state_since=_ago(700))
    monkeypatch.setattr(dispatcher, "process_submitted", lambda m: None)
    monkeypatch.setattr(dispatcher, "process_routing_failed", lambda m: None)
    monkeypatch.setattr(dispatcher, "renotify_holds", lambda: None)
    monkeypatch.setattr(dispatcher, "archive_expired", lambda: None)
    monkeypatch.setattr(dispatcher.sys, "argv", ["task-dispatcher"])
    assert dispatcher.main() == 0
    assert not path.exists()


# --- --slots --------------------------------------------------------------------


def _tree(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
    }


def test_slots_writes_nothing_and_launches_nothing(
    dispatcher, live_pids, monkeypatch, tmp_path, write_task, launches
):
    sent = []
    monkeypatch.setattr(dispatcher, "matrix_notify", lambda *a: sent.append(a))
    monkeypatch.setattr(dispatcher, "bus_log", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(dispatcher, "control_api_update", lambda *a: sent.append(a))
    monkeypatch.setattr(dispatcher, "MAX_RUN_SECONDS", 1)
    live_pids.update({1625385, 11})
    _write(dispatcher, state="busy")
    _write(dispatcher, state="idle", state_since=_ago(700), session_id=OTHER_SESSION)  # prunable
    _launch_record(dispatcher, "writer", 11, started="2020-01-01T00:00:00+00:00")  # overrun
    write_task(target_agent="developer", workflow_mode="auto", requires_approval=False)
    before = _tree(tmp_path)
    monkeypatch.setattr(dispatcher.sys, "argv", ["task-dispatcher", "--slots"])
    out = io.StringIO()
    with redirect_stdout(out):
        assert dispatcher.main() == 0
    assert _tree(tmp_path) == before
    assert sent == [] and launches == []
    text = out.getvalue()
    assert "interactive developer 66b90f4d  busy" in text
    assert "dispatcher writer task 00000011" in text
    assert "per-agent cap reached for developer" in text


def test_slots_reports_an_over_cap_directory(dispatcher, live_pids, monkeypatch):
    monkeypatch.setattr(dispatcher, "INTERACTIVE_MAX_FILES", 0)
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    (d / "x.json").write_text("{}")
    out = io.StringIO()
    with redirect_stdout(out):
        dispatcher.print_slots()
    assert "not read: interactive run records over 0 files" in out.getvalue()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-0 directory")
def test_an_unreadable_directory_holds_every_launch(dispatcher, live_pids, caplog):
    """Only a missing directory is "no sessions". An unreadable one can't be told from a
    working session, so it holds, as an overflow does, and says why."""
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    d = dispatcher.interactive_dir()
    d.chmod(0)
    try:
        assert dispatcher.interactive_runs() is None
        denial = dispatcher.slot_denial("writer")
        assert denial is not None and "unreadable" in denial and "holding every launch" in denial
        assert "every launch holds until it can be read" in caplog.text
        assert dispatcher.prune_interactive_records() == 0
    finally:
        d.chmod(0o700)


def test_a_directory_open_error_holds_every_launch(dispatcher, live_pids, monkeypatch):
    """The reader calls os.open on the directory: patch that, not a function it never calls."""
    _write(dispatcher, state="busy")
    real_open = dispatcher.os.open

    def open_(path, flags, *a, **kw):
        if Path(path) == dispatcher.interactive_dir():
            raise OSError(24, "Too many open files")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(dispatcher.os, "open", open_)
    assert dispatcher.interactive_runs() is None
    assert "Too many open files" in dispatcher.slot_denial("developer")


def test_a_listing_error_holds_every_launch(dispatcher, live_pids, monkeypatch):
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    _write(dispatcher, state="busy", session_id=OTHER_SESSION)

    class Failing:
        def __init__(self, fd):
            self.it = iter([1])

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(dispatcher.os, "scandir", Failing)
    assert dispatcher.interactive_runs() is None
    assert "Input/output error" in dispatcher.slot_denial("writer")


def test_a_missing_directory_is_still_no_sessions(dispatcher, live_pids):
    assert not dispatcher.interactive_dir().exists()
    assert dispatcher.interactive_state() == ([], None, 0)


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({**json.loads(FIXTURE.read_text()), "schema": 2}),
        "{not json",
        json.dumps([1, 2]),
    ],
)
def test_a_skipped_record_is_counted_and_logged(dispatcher, live_pids, caplog, body):
    """A schema bump on the hook side reads as no session: it must not be silent."""
    live_pids.add(1625385)
    path = _write(dispatcher, state="busy")
    path.write_text(body)
    runs, hold, skipped = dispatcher.interactive_state()
    assert (runs, hold, skipped) == ([], None, 1)
    assert "1 file(s) skipped as not a valid interactive record" in caplog.text
    out = io.StringIO()
    with redirect_stdout(out):
        dispatcher.print_slots()
    assert "interactive records: 1 file(s) skipped as invalid" in out.getvalue()


def test_a_skipped_record_is_logged_once_per_tick(dispatcher, live_pids, caplog):
    """slot_denial() runs per candidate task: one junk file must not log once per task."""
    path = _write(dispatcher, state="busy")
    path.write_text("{not json")
    for _ in range(5):
        dispatcher.slot_denial("developer")
    assert caplog.text.count("skipped as not a valid interactive record") == 1
    dispatcher._interactive_warned.clear()  # what main() does at the start of a tick
    dispatcher.slot_denial("developer")
    assert caplog.text.count("skipped as not a valid interactive record") == 2


def test_a_valid_record_is_not_counted_as_skipped(dispatcher, live_pids, caplog):
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    assert dispatcher.interactive_state()[2] == 0
    assert "skipped" not in caplog.text


def test_a_record_that_recurses_the_parser_is_skipped_not_fatal(dispatcher, live_pids, monkeypatch):
    """Deep nesting raises RecursionError, not ValueError, on Python 3.11. One such file
    used to stop every tick; it is a skipped record like any other unparseable one."""
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    _write(dispatcher, state="busy", session_id=OTHER_SESSION)
    real_loads = dispatcher.json.loads

    def loads(raw, *a, **kw):
        if OTHER_SESSION.encode() in raw:
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(raw, *a, **kw)

    monkeypatch.setattr(dispatcher.json, "loads", loads)
    runs, hold, skipped = dispatcher.interactive_state()
    assert [r["session_id"] for r in runs] == [SESSION] and hold is None and skipped == 1
    assert dispatcher.prune_interactive_records() == 0


def test_a_deeply_nested_record_is_skipped(dispatcher, live_pids):
    path = _write(dispatcher, state="busy")
    path.write_text("[" * 1500 + "]" * 1500)
    assert dispatcher.interactive_state() == ([], None, 1)


def test_a_failed_unlink_is_skipped_not_fatal(dispatcher, live_pids, monkeypatch):
    path = _write(dispatcher, state="idle", state_since=_ago(700))

    def boom(*a, **kw):
        raise OSError("nope")

    monkeypatch.setattr(dispatcher.os, "unlink", boom)
    assert dispatcher.prune_interactive_records() == 0
    # The doomed record stays aside under a name no reader lists; nothing raised.
    assert not path.exists()
    (left,) = dispatcher.interactive_dir().iterdir()
    assert left.name.startswith(".prune-") and not left.name.endswith(".json")
    # The reader doesn't list it: not read, not skipped, not counted toward the cap.
    assert dispatcher.interactive_state() == ([], None, 0)


@pytest.mark.parametrize("state", [["busy"], {"a": 1}])
def test_an_unhashable_state_is_skipped_not_fatal(dispatcher, live_pids, state):
    """A list or object `state` raised TypeError from the membership test, which stopped
    every tick. It is a skipped record like any other invalid one."""
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    _write(dispatcher, state=state, session_id=OTHER_SESSION)
    runs, hold, skipped = dispatcher.interactive_state()
    assert [r["session_id"] for r in runs] == [SESSION] and hold is None and skipped == 1
    assert dispatcher.prune_interactive_records() == 0
    assert dispatcher.slot_denial("developer") is not None


def test_a_failed_aside_stat_is_logged(dispatcher, live_pids, monkeypatch, caplog):
    path = _write(dispatcher, state="idle", state_since=_ago(700))
    real_stat = dispatcher.os.stat

    def stat(name, *a, **kw):
        if str(name).startswith(".prune-"):
            raise OSError("nope")
        return real_stat(name, *a, **kw)

    monkeypatch.setattr(dispatcher.os, "stat", stat)
    assert dispatcher.prune_interactive_records() == 0
    assert not path.exists()
    assert "Could not check" in caplog.text


def test_a_fifo_holding_a_valid_record_is_not_counted(dispatcher, live_pids):
    """Only a regular file is a record, whatever a pipe planted at the name would say."""
    live_pids.add(1625385)
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    fifo = d / f"developer-{SESSION}.json"
    os.mkfifo(fifo)
    rec = json.loads(FIXTURE.read_text())
    rec["state_since"] = _ago(1)
    keep_open = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(keep_open, json.dumps(rec).encode())
        assert dispatcher.interactive_runs() == []
    finally:
        os.close(keep_open)


def test_a_device_node_is_never_opened(dispatcher, live_pids, monkeypatch):
    """The type is checked by lstat before any open, so a device's open never runs."""
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    name = f"developer-{SESSION}.json"
    (d / name).write_text("{}")
    real_stat = dispatcher.os.stat
    fake_mode = 0o020644  # a character device

    def stat_as_device(path, *a, **kw):
        st = real_stat(path, *a, **kw)
        if path == name:
            return os.stat_result((fake_mode, *tuple(st)[1:]))
        return st

    opened = []
    real_open = dispatcher.os.open
    monkeypatch.setattr(dispatcher.os, "stat", stat_as_device)
    monkeypatch.setattr(
        dispatcher.os, "open", lambda p, *a, **kw: opened.append(p) or real_open(p, *a, **kw)
    )
    assert dispatcher.interactive_runs() == []
    assert name not in opened


def test_a_record_swapped_after_the_lstat_is_skipped(dispatcher, live_pids, monkeypatch):
    live_pids.add(1625385)
    path = _write(dispatcher, state="busy")
    real_open = dispatcher.os.open

    def swap_then_open(p, *a, **kw):
        if p == path.name:
            tmp = path.with_name("x.tmp")
            tmp.write_text(path.read_text())
            os.rename(tmp, path)
        return real_open(p, *a, **kw)

    monkeypatch.setattr(dispatcher.os, "open", swap_then_open)
    assert dispatcher.interactive_runs() == []


def test_the_listing_stops_at_the_cap(dispatcher, live_pids, monkeypatch):
    """A flood is not listed in full before the cap applies."""
    monkeypatch.setattr(dispatcher, "INTERACTIVE_MAX_FILES", 2)
    d = dispatcher.interactive_dir()
    d.mkdir(parents=True)
    for i in range(50):
        (d / f"x{i:02d}.json").write_text("{}")
    seen = []
    real_scandir = dispatcher.os.scandir

    class Counting:
        def __init__(self, fd):
            self.it = real_scandir(fd)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.it.close()

        def __iter__(self):
            for e in self.it:
                seen.append(e.name)
                yield e

    monkeypatch.setattr(dispatcher.os, "scandir", Counting)
    assert dispatcher.interactive_runs() is None
    assert len(seen) == 3


def test_slots_output_is_terminal_safe(dispatcher, live_pids, monkeypatch):
    """A record field with control characters is printed as `?`, never raw."""
    live_pids.add(1625385)
    _write(dispatcher, state="busy")
    _launch_record(dispatcher, "writer", 11, started="\x1b]0;owned\x07\x1b[2J")
    live_pids.add(11)
    out = io.StringIO()
    with redirect_stdout(out):
        dispatcher.print_slots()
    text = out.getvalue()
    assert "\x1b" not in text and "\x07" not in text
    assert "started ?]0;owned??[2J" in text


def test_term_safe_bounds_its_length_and_marks_the_cut(dispatcher):
    assert dispatcher._term_safe("x" * 400) == "x" * 400
    cut = dispatcher._term_safe("y" * 401)
    assert len(cut) == 400 and cut.endswith("...") and cut.startswith("y" * 397)
    assert dispatcher._term_safe("ab", limit=2) == "ab"
