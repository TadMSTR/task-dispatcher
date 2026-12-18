"""Crossagent tasks: `crossagent` and `crossagent-hold` (build-loop-autostart-2026-12 p4).

A deploy or fix task that developer or sysadmin queues for the other during a build starts
the target agent without Ted. At most CROSSAGENT_BUILD_CAP of those launches per build_name
in the window; the next is held with an [INPUT NEEDED] notice (Ted, 2026-12-17). The
properties tested here would each fail quietly in production:

- every eligibility rule, in both directions, so nothing outside developer <-> sysadmin
  deploy/fix with a build_name ever starts a session;
- the cap counts only `dispatcher-crossagent` records for this build_name inside the window,
  so a security loop never eats a build's crossagent starts;
- FORGE_LAUNCH_KIND is `crossagent` for this launch and is never inherited by another;
- the backpressure gate and the dispatch branch read one decision;
- the hold reuses the return-hold notify path, and a failing notice reaches #alerts even when
  the queue can't be written (#1738 R3-02(a)).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

BUILD = "b-p4-crossagent"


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


def _xa(**kw) -> dict:
    task = {
        "task_type": "deploy",
        "source_agent": "developer",
        "target_agent": "sysadmin",
        "workflow_mode": "semi-auto",
        "build_name": BUILD,
        "status": "submitted",
        "requires_approval": False,
        "risk_level": "low",
    }
    task.update(kw)
    return task


def _launch_record(dispatcher, n, *, build=BUILD, by="dispatcher-crossagent", age_h=1.0, **kw):
    """A closed launch record, `age_h` hours old. The cap reads these from LAUNCH_DIR."""
    started = (datetime.now(UTC) - timedelta(hours=age_h)).isoformat()
    rec = {
        "run_id": f"run-{n}",
        "task_id": f"{n:08d}-9999-4999-8999-999999999999",
        "agent": "sysadmin",
        "launched_by": by,
        "workflow_mode": "semi-auto",
        "build_name": build,
        "started": started,
        "pid": 90000 + n,
        "ended": started,
        "exit_code": 0,
        "log_path": "/tmp/x.log",
    }
    rec.update(kw)
    dispatcher.LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
    dispatcher.atomic_write_json(dispatcher.LAUNCH_DIR / f"rec-{n}.json", rec)
    return rec


def _holds(notifications):
    return [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]


# --- eligibility, both directions ----------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"task_type": "fix"},
        {"source_agent": "sysadmin", "target_agent": "developer"},
        {"workflow_mode": "auto"},
    ],
)
def test_eligible_tasks_launch(dispatcher, kw):
    task = _xa(**kw)
    assert dispatcher.crossagent_verdict(task, task["target_agent"]) == ("crossagent", None)
    assert dispatcher.launch_kind(task, task["target_agent"]) == "crossagent"


@pytest.mark.parametrize(
    "kw, expected",
    [
        ({"task_type": "review"}, "operator-pickup"),  # Ted: review stays pickup
        ({"task_type": "build"}, "operator-pickup"),
        ({"task_type": "docs"}, "operator-pickup"),
        ({"target_agent": "developer"}, "operator-pickup"),  # same agent
        ({"target_agent": "writer"}, "operator-pickup"),
        ({"target_agent": "security"}, "operator-pickup"),
        ({"target_agent": "fleet"}, "operator-pickup"),
        ({"source_agent": "research"}, "operator-pickup"),
        ({"source_agent": "fleet"}, "operator-pickup"),
        ({"source_agent": None}, "operator-pickup"),
        ({"build_name": None}, "operator-pickup"),
        ({"build_name": ""}, "operator-pickup"),
        ({"build_name": "a/b"}, "operator-pickup"),
        ({"build_name": "x.y"}, "operator-pickup"),
        ({"build_name": "x" * 129}, "operator-pickup"),
        ({"build_name": f"{BUILD}\n"}, "operator-pickup"),
        ({"build_name": ["b"]}, "operator-pickup"),
        ({"workflow_mode": "manual-then-auto"}, "operator-pickup"),
        ({"workflow_mode": "bogus"}, "operator-pickup"),
        ({"task_type": "review", "workflow_mode": "auto"}, "headless"),  # as before
    ],
)
def test_ineligible_tasks_are_decided_as_before(dispatcher, kw, expected):
    task = _xa(**kw)
    target = task["target_agent"]
    assert dispatcher.crossagent_verdict(task, target) is None
    assert dispatcher.launch_kind(task, target) == expected


def test_no_build_name_key_at_all(dispatcher):
    task = _xa()
    del task["build_name"]
    assert dispatcher.launch_kind(task, "sysadmin") == "operator-pickup"


def test_a_missing_mode_is_semi_auto(dispatcher):
    task = _xa()
    del task["workflow_mode"]
    assert dispatcher.launch_kind(task, "sysadmin") == "crossagent"


def test_the_target_argument_is_what_counts(dispatcher):
    """launch_kind() is given the resolved target; a stale field must not decide it."""
    task = _xa(target_agent="writer")
    assert dispatcher.launch_kind(task, "sysadmin") == "crossagent"
    assert dispatcher.launch_kind(_xa(), "writer") == "operator-pickup"


# --- the cap ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "n, expected",
    [(0, "crossagent"), (3, "crossagent"), (4, "crossagent-hold"), (5, "crossagent-hold")],
)
def test_the_cap_boundary(dispatcher, n, expected):
    for i in range(n):
        _launch_record(dispatcher, i)
    kind, reason = dispatcher.crossagent_verdict(_xa(), "sysadmin")
    assert kind == expected
    if expected == "crossagent-hold":
        assert reason == f"launch cap: {n} cross-agent starts for this build in 24 h"
    else:
        assert reason is None


def test_records_outside_the_window_do_not_count(dispatcher):
    for i in range(6):
        _launch_record(dispatcher, i, age_h=24.5)
    for i in range(6, 9):
        _launch_record(dispatcher, i, age_h=23.5)
    assert dispatcher.crossagent_launches(BUILD) == 3
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent"


@pytest.mark.parametrize(
    "kw",
    [
        {"build_name": None},  # a record from before 1.11.0
        {"build_name": "another-build"},
        {"by": "dispatcher-return"},
        {"by": "dispatcher-audit"},
        {"by": "dispatcher-fixer"},
        {"by": "dispatcher-fixcheck"},
        {"by": "dispatcher"},
        {"by": "plugin"},  # Ted's Start in CloudCLI
    ],
)
def test_only_this_builds_crossagent_records_count(dispatcher, kw):
    """Ted, 2026-12-17: the security loop has its own limit; it never uses up this one."""
    for i in range(6):
        _launch_record(dispatcher, i, **kw)
    assert dispatcher.crossagent_launches(BUILD) == 0
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent"


def test_four_return_launches_do_not_hold_a_crossagent_task(dispatcher):
    """The plan's named case: a build at security round 4 still gets its deploy started."""
    for i in range(4):
        _launch_record(dispatcher, i, by="dispatcher-return", agent="developer")
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent"


def test_an_unreadable_start_time_counts(dispatcher):
    """A loop guard errs on the side of a hold."""
    for i in range(4):
        _launch_record(dispatcher, i, started="not a time")
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent-hold"


def test_a_planted_symlink_record_is_not_read(dispatcher, tmp_path):
    for i in range(3):
        _launch_record(dispatcher, i)
    real = _launch_record(dispatcher, 99)
    target = tmp_path / "elsewhere.json"
    (dispatcher.LAUNCH_DIR / "rec-99.json").rename(target)
    (dispatcher.LAUNCH_DIR / "rec-99.json").symlink_to(target)
    assert real["build_name"] == BUILD
    assert dispatcher.crossagent_launches(BUILD) == 3


@pytest.mark.parametrize("cap", [0, -1])
def test_a_non_positive_cap_holds_every_one(dispatcher, monkeypatch, cap):
    """The off switch."""
    monkeypatch.setattr(dispatcher, "CROSSAGENT_BUILD_CAP", cap)
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent-hold"


def test_the_cap_and_window_are_configurable(dispatcher, monkeypatch):
    monkeypatch.setattr(dispatcher, "CROSSAGENT_BUILD_CAP", 2)
    monkeypatch.setattr(dispatcher, "CROSSAGENT_WINDOW_HOURS", 2)
    _launch_record(dispatcher, 1, age_h=1)
    _launch_record(dispatcher, 2, age_h=3)
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent"
    _launch_record(dispatcher, 3, age_h=1.5)
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent-hold"


def test_defaults(dispatcher):
    assert dispatcher.CROSSAGENT_BUILD_CAP == 4
    assert dispatcher.CROSSAGENT_WINDOW_HOURS == 24
    assert dispatcher.CROSSAGENT_TYPES == {"deploy", "fix"}
    assert dispatcher.CROSSAGENT_AGENTS == {"developer", "sysadmin"}


# --- through a tick ------------------------------------------------------------------------


def test_a_crossagent_task_launches_with_the_fixed_prompt(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    path, task = write_task(**_xa())
    dispatcher.process_submitted({})

    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "approved"
    assert "crossagent_hold" not in stored
    assert stored["history"][-1]["note"].endswith("; launch: crossagent")
    [launch] = launches
    assert launch["argv"][-1] == (
        f"You have a pending task (id={task['id']}). Check your task queue and proceed."
    )
    assert launch["cwd"].endswith("/.claude/projects/sysadmin")
    assert launch["env"]["FORGE_LAUNCH_KIND"] == "crossagent"
    assert launch["env"]["FORGE_TASK_ID"] == task["id"]
    record = dispatcher.read_run_record(dispatcher.LAUNCH_DIR / f"sysadmin-{task['id'][:8]}.json")
    assert record["launched_by"] == "dispatcher-crossagent"
    assert record["build_name"] == BUILD
    assert "dispatcher-crossagent" in dispatcher.DISPATCHER_LAUNCHED_BY
    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    assert approved["metadata"]["launch"] == "crossagent"
    assert "hold_rule" not in approved["metadata"]
    assert not [ev for ev, _ in bus if ev == "task.held"]
    assert not _holds(notifications)
    assert not [n for n in notifications if n[1].startswith("[task ready]")]


def test_the_launch_kind_is_never_inherited(
    dispatcher, launches, launchable, write_task, monkeypatch
):
    """A crossagent value in the dispatcher's env must not reach a generic launch."""
    monkeypatch.setenv("FORGE_LAUNCH_KIND", "crossagent")
    write_task(source_agent="research", task_type="build", workflow_mode="auto")
    write_task(**_xa(task_type="review", workflow_mode="auto"))
    dispatcher.process_submitted({})
    assert len(launches) == 2
    assert all("FORGE_LAUNCH_KIND" not in launch["env"] for launch in launches)


def test_a_crossagent_launch_overrides_an_inherited_return(
    dispatcher, launches, launchable, write_task, monkeypatch
):
    monkeypatch.setenv("FORGE_LAUNCH_KIND", "return")
    write_task(**_xa())
    dispatcher.process_submitted({})
    [launch] = launches
    assert launch["env"]["FORGE_LAUNCH_KIND"] == "crossagent"


def test_the_fifth_task_in_one_tick_is_held(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    """The cap reads records the same tick wrote: a burst can't slip past it."""
    paths = [write_task(**_xa())[0] for _ in range(5)]
    dispatcher.process_submitted({})

    assert len(launches) == 4
    held = dispatcher.load_yaml(paths[-1])
    assert held["status"] == "approved"
    assert held["crossagent_hold"] == {"rule": "launch_cap", "notified": True}
    assert len(_holds(notifications)) == 1


def test_a_held_task_approves_launches_nothing_and_notifies(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    for i in range(4):
        _launch_record(dispatcher, i)
    path, task = write_task(**_xa(task_type="fix"))
    dispatcher.process_submitted({})

    assert launches == []
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "approved"
    assert stored["crossagent_hold"] == {"rule": "launch_cap", "notified": True}
    note = stored["history"][-1]["note"]
    assert "; launch: crossagent-hold; held for Ted, not started: launch cap: 4" in note
    [(room, title, body)] = _holds(notifications)
    assert room == dispatcher.HOLD_NOTIFY_ROOM == "approvals"
    assert title == f"[INPUT NEEDED] {BUILD}"
    assert f"Agent: sysadmin | Task: {task['id'][:8]} | From: developer | Type: fix" in body
    assert "Held: launch cap: 4 cross-agent starts for this build in 24 h" in body
    assert "CloudCLI" in body
    assert not [n for n in notifications if n[1].startswith("[task ready]")]
    assert [ev for ev, _ in bus] == ["task.approved", "task.held"]
    [held] = [kw for ev, kw in bus if ev == "task.held"]
    assert (held["metadata"]["launch"], held["metadata"]["hold_rule"]) == (
        "crossagent-hold",
        "launch_cap",
    )
    assert "from_status" not in held["metadata"]


def test_a_held_task_outranks_auto(dispatcher, launches, launchable, write_task):
    for i in range(4):
        _launch_record(dispatcher, i)
    write_task(**_xa(workflow_mode="auto"))
    dispatcher.process_submitted({})
    assert launches == []


def test_a_hostile_build_name_never_reaches_a_notice(dispatcher, notifications, write_task):
    """Not eligible at all, so it goes to pickup and is never named in #approvals."""
    write_task(**_xa(build_name="x](http://evil) @room"))
    dispatcher.process_submitted({})
    assert not _holds(notifications)


# --- the approval note says what happened, for every kind ----------------------------------


@pytest.mark.parametrize(
    "kw, kind",
    [
        ({"source_agent": "research", "task_type": "build"}, "operator-pickup"),
        ({"source_agent": "research", "task_type": "build", "workflow_mode": "auto"}, "headless"),
        (_xa(), "crossagent"),
        (
            {
                "source_agent": "security",
                "task_type": "build",
                "target_agent": "developer",
                "audit_round": 1,
                "audit_outcome": {
                    "finding_count": 0,
                    "severity_max": "none",
                    "operator_hold": None,
                },
            },
            "return",
        ),
        (
            {
                "source_agent": "security",
                "task_type": "build",
                "target_agent": "developer",
                "audit_round": 3,
                "audit_outcome": {
                    "finding_count": 1,
                    "severity_max": "high",
                    "operator_hold": None,
                },
            },
            "return-hold",
        ),
    ],
)
def test_the_approval_note_names_the_launch(
    dispatcher, launches, notifications, launchable, write_task, round_script, kw, kind
):
    if kind == "return-hold":
        round_script.answer(20, {"action": "halt", "reason": "high finding past the soft ceiling"})
    path, _ = write_task(**kw)
    dispatcher.process_submitted({})
    note = dispatcher.load_yaml(path)["history"][-1]["note"]
    assert note.startswith("Auto-approved: ")
    if kind.endswith("-hold"):
        assert f"; launch: {kind}; held for Ted, not started: " in note
    else:
        assert note.endswith(f"; launch: {kind}")


# --- the gate and the dispatch branch agree ------------------------------------------------


def test_the_kinds_are_in_the_right_sets(dispatcher):
    assert "crossagent" in dispatcher.LAUNCHING_KINDS
    assert "crossagent-hold" not in dispatcher.LAUNCHING_KINDS
    assert "crossagent-hold" in dispatcher.HELD_LAUNCHES


def test_a_crossagent_task_waits_for_a_slot_at_submitted(
    dispatcher, launches, live_pids, launchable, monkeypatch, write_task
):
    from test_backpressure import _record

    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(11)
    _record(dispatcher, "sysadmin", 11)
    path, _ = write_task(**_xa())
    before = path.read_bytes()

    dispatcher.process_submitted({})

    assert launches == []
    assert path.read_bytes() == before


def test_a_held_task_takes_no_slot(
    dispatcher, launches, live_pids, notifications, launchable, monkeypatch, write_task
):
    from test_backpressure import _record

    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(11)
    _record(dispatcher, "sysadmin", 11)
    for i in range(4):
        _launch_record(dispatcher, i)
    path, _ = write_task(**_xa())

    dispatcher.process_submitted({})

    assert dispatcher.load_yaml(path)["status"] == "approved"
    assert len(_holds(notifications)) == 1


def test_an_auth_outage_holds_a_crossagent_task_at_submitted(
    dispatcher, launches, launchable, monkeypatch, write_task
):
    monkeypatch.setattr(dispatcher, "auth_outage_active", lambda: True)
    path, _ = write_task(**_xa())
    dispatcher.process_submitted({})
    assert launches == [] and dispatcher.load_yaml(path)["status"] == "submitted"


# --- the routing-failed retry takes the same decision --------------------------------------


def _routing_failed(**kw) -> dict:
    return _xa(
        status="routing-failed",
        retry_policy={"retry_count": 1, "max_retries": 3, "next_retry_at": None},
        **kw,
    )


def test_retry_launches_a_crossagent_task(dispatcher, launches, launchable, write_task):
    path, _ = write_task(**_routing_failed())
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    [launch] = launches
    assert launch["env"]["FORGE_LAUNCH_KIND"] == "crossagent"
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "approved"
    assert stored["history"][-1]["note"] == "Routing retry succeeded; launch: crossagent"


def test_retry_holds_at_the_cap_even_in_auto(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    for i in range(4):
        _launch_record(dispatcher, i)
    path, _ = write_task(**_routing_failed(workflow_mode="auto"))
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    assert launches == []
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "approved"
    assert stored["crossagent_hold"] == {"rule": "launch_cap", "notified": True}
    assert "held for Ted, not started: launch cap" in stored["history"][-1]["note"]
    assert len(_holds(notifications)) == 1
    assert [ev for ev, _ in bus] == ["task.approved", "task.held"]


def test_retry_waits_for_a_slot(
    dispatcher, launches, live_pids, launchable, monkeypatch, write_task
):
    from test_backpressure import _record

    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(11)
    _record(dispatcher, "sysadmin", 11)
    path, _ = write_task(**_routing_failed())
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    assert launches == [] and dispatcher.load_yaml(path)["status"] == "routing-failed"


# --- the shared hold path: re-notify and escalate ------------------------------------------


def _held(**kw) -> dict:
    fields = {"status": "approved", "crossagent_hold": {"rule": "launch_cap", "notified": False}}
    fields.update(kw)
    return _xa(**fields)


def test_a_lost_notice_is_reposted(dispatcher, notifications, write_task):
    path, _ = write_task(**_held())
    dispatcher.renotify_holds()
    [(_, title, body)] = _holds(notifications)
    assert title == f"[INPUT NEEDED] {BUILD}"
    assert "Held: launch cap: 4 cross-agent starts for this build in 24 h" in body
    assert dispatcher.load_yaml(path)["crossagent_hold"]["notified"] is True
    dispatcher.renotify_holds()
    assert len(_holds(notifications)) == 1


@pytest.mark.parametrize(
    "kw",
    [
        {"status": "in-progress"},
        {"crossagent_hold": {"rule": "launch_cap", "notified": True}},
        {"crossagent_hold": "yes"},
        {"task_type": "review"},
        {"source_agent": "research"},
        {"id": "../x"},
    ],
)
def test_renotify_reads_only_held_crossagent_tasks(dispatcher, notifications, write_task, kw):
    write_task(**_held(**kw))
    dispatcher.renotify_holds()
    assert not _holds(notifications)


def test_a_return_hold_field_on_a_crossagent_task_is_not_posted(
    dispatcher, notifications, write_task
):
    """Each kind reads its own field, and only on its own tasks."""
    task = _xa(status="approved", return_hold={"rule": "malformed", "notified": False})
    write_task(**task)
    dispatcher.renotify_holds()
    assert not _holds(notifications)


def test_repeated_failures_alert_once_for_a_crossagent_hold(dispatcher, monkeypatch, write_task):
    n = dispatcher.HOLD_NOTIFY_ESCALATE_AFTER
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        dispatcher,
        "matrix_notify",
        lambda room, title, body: calls.append((room, title, body)) or room == "alerts",
    )
    path, _ = write_task(**_held())
    for _ in range(n + 2):
        dispatcher.renotify_holds()
    alerts = [c for c in calls if c[0] == "alerts"]
    assert len(alerts) == 1
    assert "a held cross-agent task for sysadmin" in alerts[0][2]
    assert f"{n} failed attempts since it was last delivered" in alerts[0][2]
    assert dispatcher.load_yaml(path)["crossagent_hold"]["escalated"] is True


# --- #1738 R3-02(a): an uncounted failure is escalated by the hold's age -------------------


def _approved_ago(seconds: float) -> list[dict]:
    at = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    return [
        {"timestamp": at, "status": "submitted", "actor": "developer"},
        {"timestamp": at, "status": "approved", "actor": "dispatcher", "note": "x"},
    ]


def _queue_unwritable(dispatcher, monkeypatch):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        dispatcher,
        "matrix_notify",
        lambda room, title, body: calls.append((room, title, body)) or room == "alerts",
    )

    def disk_full(p, data):
        raise OSError("read-only file system")

    monkeypatch.setattr(dispatcher, "atomic_write", disk_full)
    return calls


@pytest.mark.parametrize(
    "factory, field, what",
    [
        (lambda: _held(), "crossagent_hold", "a held cross-agent task for sysadmin"),
        (
            lambda: {
                "source_agent": "security",
                "task_type": "build",
                "target_agent": "developer",
                "status": "approved",
                "audit_round": 3,
                "audit_outcome": {
                    "finding_count": 1,
                    "severity_max": "high",
                    "operator_hold": None,
                },
                "return_hold": {"rule": "round_ceiling", "notified": False},
            },
            "return_hold",
            "a held security return for developer",
        ),
    ],
)
def test_an_uncounted_failure_past_the_threshold_alerts(
    dispatcher, monkeypatch, write_task, caplog, factory, field, what
):
    task = factory()
    task["history"] = _approved_ago(dispatcher.HOLD_UNCOUNTED_ESCALATE_SEC + 30)
    write_task(**task)
    calls = _queue_unwritable(dispatcher, monkeypatch)
    with caplog.at_level("WARNING"):
        dispatcher.renotify_holds()
    assert "failure not counted" in caplog.text
    [alert] = [c for c in calls if c[0] == "alerts"]
    assert alert[1].startswith("[hold notice failing] task ")
    assert what in alert[2]
    assert "can't be written" in alert[2]
    assert "about once an hour" in alert[2]


@pytest.mark.parametrize(
    "age",
    [
        0,
        600 - 30,  # not yet past the threshold
        600 + 200,  # past it, outside the slot
        600 + 3000,
    ],
)
def test_an_uncounted_failure_outside_its_slot_does_not_alert(
    dispatcher, monkeypatch, write_task, age
):
    assert dispatcher.HOLD_UNCOUNTED_ESCALATE_SEC == 600
    write_task(**_held(history=_approved_ago(age)))
    calls = _queue_unwritable(dispatcher, monkeypatch)
    dispatcher.renotify_holds()
    assert [c for c in calls if c[0] == "alerts"] == []


def test_the_uncounted_alert_repeats_hourly(dispatcher, monkeypatch, write_task):
    write_task(**_held(history=_approved_ago(600 + 3600 + 60)))
    calls = _queue_unwritable(dispatcher, monkeypatch)
    dispatcher.renotify_holds()
    assert len([c for c in calls if c[0] == "alerts"]) == 1


def test_every_tick_of_an_hour_alerts_at_least_once_and_at_most_twice(dispatcher):
    """The slot is 1.5 ticks wide, so jitter can't skip a period or triple-post one."""
    slot = dispatcher.HOLD_UNCOUNTED_ALERT_SLOT
    for offset in range(0, 120):
        ages = [offset + 120 * k for k in range(30)]  # an hour of 2-minute ticks
        hits = [a for a in ages if a % dispatcher.HOLD_UNCOUNTED_REALERT_SEC < slot]
        assert 1 <= len(hits) <= 2


@pytest.mark.parametrize(
    "history",
    [
        None,
        [],
        "x",
        [{"status": "approved", "actor": "developer", "timestamp": "2026-01-01T00:00:00+00:00"}],
        [{"status": "approved", "actor": "dispatcher", "timestamp": "garbage"}],
    ],
)
def test_no_readable_approval_does_not_alert(dispatcher, monkeypatch, write_task, history):
    write_task(**_held(history=history))
    calls = _queue_unwritable(dispatcher, monkeypatch)
    dispatcher.renotify_holds()
    assert [c for c in calls if c[0] == "alerts"] == []


def test_the_uncounted_alert_checks_the_target(dispatcher, monkeypatch, write_task):
    path, task = write_task(**_held(history=_approved_ago(630)))
    calls = _queue_unwritable(dispatcher, monkeypatch)
    dispatcher._note_failed_hold_post(
        path, {**task, "target_agent": "@room <b>"}, task["id"], dispatcher.CROSSAGENT_HOLD
    )
    [alert] = [c for c in calls if c[0] == "alerts"]
    assert "@room" not in alert[2] and "for ? (task" in alert[2]


# --- audit F-04: the cap holds when it can't count -----------------------------


def test_an_unlistable_launch_dir_holds(dispatcher, monkeypatch):
    """iter_run_records() reads a listing error as "no records"; the loop guard must not."""
    dispatcher.LAUNCH_DIR.mkdir(parents=True, exist_ok=True)

    def refuse(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(dispatcher.os, "scandir", refuse)
    assert dispatcher.crossagent_launches(BUILD) is None
    kind, reason = dispatcher.crossagent_verdict(_xa(), "sysadmin")
    assert kind == "crossagent-hold"
    assert reason == "launch cap: the launch records can't be read"


def test_a_missing_launch_dir_counts_zero(dispatcher):
    """No directory yet is a fresh host, not an unreadable one."""
    assert not dispatcher.LAUNCH_DIR.exists() or not any(dispatcher.LAUNCH_DIR.iterdir())
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent"


def test_a_fresh_unparseable_record_holds(dispatcher):
    dispatcher.LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
    (dispatcher.LAUNCH_DIR / "sysadmin-0badbad0.json").write_text("{not json")
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent-hold"


def test_an_old_unparseable_record_does_not_hold(dispatcher):
    import os
    import time

    dispatcher.LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
    bad = dispatcher.LAUNCH_DIR / "sysadmin-0badbad0.json"
    bad.write_text("{not json")
    old = time.time() - 25 * 3600
    os.utime(bad, (old, old))
    assert dispatcher.launch_kind(_xa(), "sysadmin") == "crossagent"


# --- audit F-01: a session that halts for Ted keeps its task -------------------

HALT = (
    "Finalize is halted until you approve the merge.\n\n"
    "## Halted for Ted — 2026-12-17T17:42:15Z\n\n**What needs deciding:** the merge.\n"
)


def _ended_run(dispatcher, task_id, log_text, *, by="dispatcher-crossagent", log_name=None):
    dispatcher.LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
    log_path = dispatcher.LAUNCH_DIR / (log_name or f"sysadmin-{task_id[:8]}.log")
    log_path.write_text(log_text)
    now = datetime.now(UTC).isoformat()
    dispatcher.atomic_write_json(
        dispatcher.LAUNCH_DIR / f"sysadmin-{task_id[:8]}.json",
        {
            "run_id": "run-halt",
            "task_id": task_id,
            "agent": "sysadmin",
            "launched_by": by,
            "build_name": BUILD,
            "started": now,
            "pid": 1,
            "pid_start_ticks": 1,
            "ended": now,
            "exit_code": 0,
            "reaped": "exited",
            "log_path": str(log_path),
        },
    )
    return log_path


@pytest.mark.parametrize("by", ["dispatcher-crossagent", "dispatcher-return"])
def test_a_halted_run_survives_reap_and_sweep(dispatcher, api, write_task, by):
    _, task = write_task(target_agent="sysadmin", status="in-progress")
    _ended_run(dispatcher, task["id"], HALT, by=by)
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert api == []


def test_the_control_a_run_that_did_not_halt_is_still_swept(dispatcher, api, write_task):
    _, task = write_task(target_agent="sysadmin", status="in-progress")
    _ended_run(dispatcher, task["id"], "Done, but I forgot to close the task.\n")
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1
    assert api[0]["body"]["status"] == "failed"


@pytest.mark.parametrize(
    "text",
    [
        "I would write ## Halted for Ted — 2026-12-17T17:42:15Z here\n",  # not at line start
        "## Halted for Ted\n",  # no timestamp
        "### Halted for Ted — 2026-12-17T17:42:15Z\n",
    ],
)
def test_only_the_section_heading_counts_as_a_halt(dispatcher, api, write_task, text):
    _, task = write_task(target_agent="sysadmin", status="in-progress")
    _ended_run(dispatcher, task["id"], text)
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def test_a_halt_log_outside_the_launch_dir_is_not_read(dispatcher, api, write_task, tmp_path):
    _, task = write_task(target_agent="sysadmin", status="in-progress")
    log_path = _ended_run(dispatcher, task["id"], "no halt here\n")
    elsewhere = tmp_path / "planted.log"
    elsewhere.write_text(HALT)
    log_path.unlink()
    log_path.symlink_to(elsewhere)
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def _point_log_at(dispatcher, task_id, path):
    rec_path = dispatcher.LAUNCH_DIR / f"sysadmin-{task_id[:8]}.json"
    rec = json.loads(rec_path.read_text())
    rec["log_path"] = str(path)
    dispatcher.atomic_write_json(rec_path, rec)


@pytest.mark.parametrize("where", ["other_dir", "prefix_sibling"])
def test_a_regular_halt_log_outside_the_launch_dir_is_swept(
    dispatcher, api, write_task, tmp_path, where
):
    """The containment check alone keeps these out: O_NOFOLLOW has nothing to refuse (R2-03)."""
    _, task = write_task(target_agent="sysadmin", status="in-progress")
    _ended_run(dispatcher, task["id"], "no halt here\n")
    if where == "other_dir":
        outside = tmp_path / "elsewhere" / "planted.log"
    else:
        launch = dispatcher.LAUNCH_DIR
        outside = launch.parent / (launch.name + "-x") / "planted.log"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text(HALT)
    _point_log_at(dispatcher, task["id"], outside)
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def _fixer_task(write_task, **kw):
    """A launched fixer's `pre_audit` task, as check_fixer_task() accepts it."""
    fields = {
        "task_type": "pre_audit",
        "source_agent": "sysadmin",
        "target_agent": "sysadmin",
        "build_name": BUILD,
        "audit_round": 2,
        "handoff_seq": 1,
        "status": "in-progress",
    }
    fields.update(kw)
    return write_task(**fields)


def _fixer_log(dispatcher, monkeypatch, tmp_path, text, name=None):
    monkeypatch.setenv("HOME", str(tmp_path))
    logs = tmp_path / ".pm2" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / (name or f"fixer-sysadmin-{BUILD}-r2-h1.log")
    path.write_text(text)
    return path


def test_a_fixer_that_halted_keeps_its_task(dispatcher, api, write_task, monkeypatch, tmp_path):
    """vikunja#1748: a fixer logs to ~/.pm2/logs, and its halt now counts. Red on 1.11.0."""
    _, task = _fixer_task(write_task)
    _ended_run(dispatcher, task["id"], "no halt here\n", by="dispatcher-fixer")
    _point_log_at(dispatcher, task["id"], _fixer_log(dispatcher, monkeypatch, tmp_path, HALT))
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert api == []


def test_the_control_a_fixer_that_did_not_halt_is_swept(
    dispatcher, api, write_task, monkeypatch, tmp_path
):
    _, task = _fixer_task(write_task)
    _ended_run(dispatcher, task["id"], HALT, by="dispatcher-fixer")
    _point_log_at(dispatcher, task["id"], _fixer_log(dispatcher, monkeypatch, tmp_path, "done\n"))
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1 and api[0]["body"]["status"] == "failed"


@pytest.mark.parametrize(
    "name",
    [
        f"fixer-sysadmin-{BUILD}-r1-h1.log",  # another round's log
        f"fixer-sysadmin-{BUILD}-r2-h0.log",  # another hop's
        f"fixer-developer-{BUILD}-r2-h1.log",  # another agent's
        "planted.log",
    ],
)
def test_a_fixer_record_cannot_pick_another_log(
    dispatcher, api, write_task, monkeypatch, tmp_path, name
):
    """The path is rebuilt from the task; a record naming any other file is not read."""
    _, task = _fixer_task(write_task)
    _ended_run(dispatcher, task["id"], "no halt here\n", by="dispatcher-fixer")
    _point_log_at(dispatcher, task["id"], _fixer_log(dispatcher, monkeypatch, tmp_path, HALT, name))
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


@pytest.mark.parametrize(
    "kw",
    [
        {"handoff_seq": None},
        {"audit_round": "2"},
        {"task_type": "build"},
        {"source_agent": "developer"},
        {"build_name": "../x"},
    ],
)
def test_a_fixer_task_that_fails_its_checks_is_swept(
    dispatcher, api, write_task, monkeypatch, tmp_path, kw
):
    _, task = _fixer_task(write_task, **kw)
    _ended_run(dispatcher, task["id"], "no halt here\n", by="dispatcher-fixer")
    _point_log_at(dispatcher, task["id"], _fixer_log(dispatcher, monkeypatch, tmp_path, HALT))
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def test_only_a_fixer_run_reads_the_fixer_log(dispatcher, api, write_task, monkeypatch, tmp_path):
    """A crossagent or return run never logs there; its record can't point the sweep at it."""
    _, task = _fixer_task(write_task)
    _ended_run(dispatcher, task["id"], "no halt here\n", by="dispatcher-crossagent")
    _point_log_at(dispatcher, task["id"], _fixer_log(dispatcher, monkeypatch, tmp_path, HALT))
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def test_a_symlinked_fixer_log_is_not_followed(dispatcher, api, write_task, monkeypatch, tmp_path):
    _, task = _fixer_task(write_task)
    _ended_run(dispatcher, task["id"], "no halt here\n", by="dispatcher-fixer")
    real = tmp_path / "elsewhere.log"
    real.write_text(HALT)
    link = _fixer_log(dispatcher, monkeypatch, tmp_path, "")
    link.unlink()
    link.symlink_to(real)
    _point_log_at(dispatcher, task["id"], link)
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def test_the_fixer_launcher_and_the_sweep_spell_one_path(dispatcher):
    path = dispatcher.fixer_log_path("developer", "b-1", 3, 0)
    assert path == Path.home() / ".pm2" / "logs" / "fixer-developer-b-1-r3-h0.log"


def test_a_halt_early_in_a_long_log_is_not_the_last_turn(dispatcher, api, write_task):
    """Only the tail is read: a halt followed by 64 KB of later output isn't the ending."""
    _, task = write_task(target_agent="sysadmin", status="in-progress")
    _ended_run(dispatcher, task["id"], HALT + "x" * (dispatcher._HALT_TAIL_BYTES + 10) + "\n")
    dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    assert len(api) == 1


def test_a_fifo_swapped_in_after_a_path_check_does_not_block(
    dispatcher, api, write_task, monkeypatch
):
    """A FIFO swapped in for the log must not block the tick; it reads as no halt.

    Path.is_file() is forced True to stand for a check made before the swap. An alarm turns
    a blocking open into a failure instead of a hung suite.
    """
    import os
    import pathlib
    import signal

    _, task = write_task(target_agent="sysadmin", status="in-progress")
    log_path = _ended_run(dispatcher, task["id"], "")
    log_path.unlink()
    os.mkfifo(log_path)
    monkeypatch.setattr(pathlib.Path, "is_file", lambda self: True)

    def _hung(*_):
        raise RuntimeError("the halt check blocked on a FIFO")  # not an OSError: never caught

    old = signal.signal(signal.SIGALRM, _hung)
    signal.alarm(5)
    try:
        dispatcher.sweep_dead_runs(dispatcher.reap_runs())
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert len(api) == 1


def test_a_null_byte_log_path_reads_as_no_halt(dispatcher):
    rec = {"log_path": str(dispatcher.LAUNCH_DIR / "a\x00b.log")}
    assert dispatcher.run_ended_on_halt(rec) is False
