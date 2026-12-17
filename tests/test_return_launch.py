"""Security returns: `return` and `return-hold` (build-loop-autostart-2026-12 p1).

A security return with an `audit_outcome` starts its build agent without Ted, unless
security set an operator hold or the return is at the round ceiling with a Medium+ finding
(Ted, 2026-12-17). Three properties are tested that would each fail quietly in production:

- both directions at the ceiling, and every way a record can be malformed, hold and never
  launch;
- a return WITHOUT the field is decided exactly as before, so the dispatcher is inert until
  security sends it;
- the backpressure gate and the dispatch branch read one decision.
"""

from __future__ import annotations

import pytest

AUDIT_ID = "aaaaaaaa-1111-4222-8333-444444444444"


def _ret(**kw) -> dict:
    task = {
        "id": "bbbbbbbb-1111-4222-8333-444444444444",
        "task_type": "build",
        "source_agent": "security",
        "target_agent": "developer",
        "workflow_mode": "semi-auto",
        "build_name": "b-1",
        "audit_round": 1,
        "audit_outcome": {"finding_count": 2, "severity_max": "medium", "operator_hold": None},
        "payload": {"originating_task_id": AUDIT_ID},
    }
    task.update(kw)
    return task


def _outcome(**kw) -> dict:
    out = {"finding_count": 2, "severity_max": "medium", "operator_hold": None}
    out.update(kw)
    return out


def _write_audit(dispatcher, name="20261217-055704-aaaaaaaa.yml", **kw):
    audit = {
        "id": AUDIT_ID,
        "task_type": "audit",
        "source_agent": "obs-secret-scan",
        "target_agent": "security",
        "status": "completed",
    }
    audit.update(kw)
    dispatcher.atomic_write(dispatcher.TASK_QUEUE_DIR / name, audit)
    return audit


# --- return_verdict: both directions at the ceiling ---------------------------------------


@pytest.mark.parametrize(
    "rnd, severity, expected",
    [
        (1, "medium", "return"),
        (2, "medium", "return"),
        (3, "medium", "return-hold"),
        (3, "high", "return-hold"),
        (3, "critical", "return-hold"),
        (3, "low", "return"),
        (3, "info", "return"),
        (3, "none", "return"),
        (4, "medium", "return-hold"),
        (7, "low", "return"),
        (2, "critical", "return"),
    ],
)
def test_the_ceiling(dispatcher, rnd, severity, expected):
    kind, reason = dispatcher.return_verdict(
        _ret(audit_round=rnd, audit_outcome=_outcome(severity_max=severity))
    )
    assert kind == expected
    if expected == "return-hold":
        assert reason == f"round {rnd} at the ceiling with a {severity} finding"
    else:
        assert reason is None


def test_the_ceiling_is_configurable(dispatcher, monkeypatch):
    monkeypatch.setattr(dispatcher, "RETURN_ROUND_CEILING", 5)
    assert dispatcher.return_verdict(_ret(audit_round=4))[0] == "return"
    assert dispatcher.return_verdict(_ret(audit_round=5))[0] == "return-hold"


def test_an_operator_hold_holds_at_any_round_and_severity(dispatcher):
    outcome = _outcome(severity_max="none", operator_hold="rotate F-02")
    kind, reason = dispatcher.return_verdict(_ret(audit_round=1, audit_outcome=outcome))
    assert kind == "return-hold"
    assert reason == "security hold: `rotate F-02`"


def test_a_hold_reason_cannot_break_out_of_its_quoting(dispatcher):
    """A direct writer is not bound by submit's checks: cut, filtered and code-quoted."""
    hold = "`[click](http://x)`\n@room " + "y" * 400
    _, reason = dispatcher.return_verdict(_ret(audit_outcome=_outcome(operator_hold=hold)))
    inner = reason[len("security hold: `") : -1]
    assert "`" not in inner and "\n" not in inner
    assert len(inner) <= dispatcher.OPERATOR_HOLD_MAX


@pytest.mark.parametrize("text", ["@room look", "ping @ted:example.org", "x@room"])
def test_a_hold_reason_cannot_mention(dispatcher, text):
    """OE-15: Matrix matches @room and user ids on the plain body, inside a code span too."""
    _, reason = dispatcher.return_verdict(_ret(audit_outcome=_outcome(operator_hold=text)))
    assert "@" not in reason


def test_an_empty_hold_reason_still_holds(dispatcher):
    kind, reason = dispatcher.return_verdict(_ret(audit_outcome=_outcome(operator_hold="\x07 ")))
    assert kind == "return-hold" and "(no reason given)" in reason


# --- malformed holds, never launches -------------------------------------------------------


@pytest.mark.parametrize(
    "outcome",
    [
        "medium",
        ["medium"],
        None,
        {},
        _outcome(extra=1),
        _outcome(finding_count=-1),
        _outcome(finding_count=10001),
        _outcome(finding_count=True),
        _outcome(finding_count="2"),
        _outcome(finding_count=2.0),
        _outcome(severity_max="Medium"),
        _outcome(severity_max="moderate"),
        _outcome(severity_max=None),
        _outcome(operator_hold=1),
        _outcome(operator_hold=["x"]),
    ],
)
def test_a_malformed_outcome_holds(dispatcher, outcome):
    assert dispatcher.return_verdict(_ret(audit_outcome=outcome)) == (
        "return-hold",
        dispatcher._MALFORMED,
    )


@pytest.mark.parametrize("rnd", [0, 21, True, "3", 2.0, -1])
def test_a_malformed_round_holds(dispatcher, rnd):
    task = _ret(audit_round=rnd, audit_outcome=_outcome(severity_max="none"))
    assert dispatcher.return_verdict(task)[0] == "return-hold"


# --- a return with no round (Ted, 2026-12-17) ----------------------------------------------


def test_no_round_and_a_one_shot_audit_launches(dispatcher):
    """obs-secret-scan: the audit has no round, so there is no loop to be at the limit of."""
    _write_audit(dispatcher)
    task = _ret(audit_outcome=_outcome(severity_max="high"))
    del task["audit_round"]
    assert dispatcher.return_verdict(task) == ("return", None)


def test_no_round_finds_an_archived_or_oddly_named_audit(dispatcher):
    dispatcher.ARCHIVE_DIR.mkdir()
    _write_audit(dispatcher, name="archive/legacy-name.yml")
    task = _ret()
    del task["audit_round"]
    assert dispatcher.return_verdict(task) == ("return", None)


def test_no_round_and_a_posture_snapshot_audit_launches(dispatcher):
    _write_audit(dispatcher, source_agent="posture-snapshot")
    task = _ret()
    del task["audit_round"]
    assert dispatcher.return_verdict(task) == ("return", None)


@pytest.mark.parametrize("source", ["developer", "sysadmin", "fleet", "security", None])
def test_no_round_and_a_build_agent_audit_holds(dispatcher, source):
    """The build agent writes its own audit request's round (audit F-05): a re-check filed
    without one must not skip the ceiling. Only a scan's token-bound source is one-shot."""
    _write_audit(dispatcher, source_agent=source)
    task = _ret(audit_outcome=_outcome(severity_max="high"))
    del task["audit_round"]
    assert dispatcher.return_verdict(task) == ("return-hold", dispatcher._MALFORMED)


def test_no_round_when_the_audit_had_one_holds(dispatcher):
    """The return lost its round: malformed, whatever the severity."""
    _write_audit(dispatcher, audit_round=2)
    task = _ret(audit_outcome=_outcome(severity_max="none"))
    del task["audit_round"]
    assert dispatcher.return_verdict(task) == ("return-hold", dispatcher._MALFORMED)


@pytest.mark.parametrize(
    "payload",
    [{}, {"originating_task_id": "not-a-uuid"}, {"originating_task_id": AUDIT_ID}, "x"],
)
def test_no_round_and_no_readable_audit_holds(dispatcher, payload):
    task = _ret(payload=payload)
    del task["audit_round"]
    assert dispatcher.return_verdict(task)[0] == "return-hold"


def test_no_round_and_a_non_audit_parent_holds(dispatcher):
    _write_audit(dispatcher, task_type="build")
    task = _ret()
    del task["audit_round"]
    assert dispatcher.return_verdict(task)[0] == "return-hold"


def test_a_prefix_collision_is_not_the_parent(dispatcher):
    """The file name matches the id's first 8 characters, but the id is another task's."""
    _write_audit(dispatcher, id="aaaaaaaa-9999-4999-8999-999999999999")
    task = _ret()
    del task["audit_round"]
    assert dispatcher.return_verdict(task)[0] == "return-hold"


# --- launch_kind: inert without the field, and outranks workflow_mode with it --------------


def test_no_outcome_is_decided_as_before(dispatcher):
    task = _ret()
    del task["audit_outcome"]
    assert dispatcher.return_verdict(task) is None
    assert dispatcher.launch_kind(task, "developer") == "operator-pickup"
    task["workflow_mode"] = "auto"
    assert dispatcher.launch_kind(task, "developer") == "headless"


def test_a_hold_outranks_auto(dispatcher):
    task = _ret(workflow_mode="auto", audit_round=3)
    assert dispatcher.launch_kind(task, "developer") == "return-hold"


def test_a_return_launches_in_semi_auto(dispatcher):
    assert dispatcher.launch_kind(_ret(), "developer") == "return"
    assert "return" in dispatcher.LAUNCHING_KINDS
    assert "return-hold" not in dispatcher.LAUNCHING_KINDS


@pytest.mark.parametrize("source", ["research", "developer", "obs-secret-scan", None])
def test_a_non_security_build_task_is_unaffected(dispatcher, source):
    """Even one carrying the field: only security's returns are read."""
    task = _ret(source_agent=source)
    assert dispatcher.launch_kind(task, "developer") == "operator-pickup"


@pytest.mark.parametrize("task_type", ["deploy", "fix", "review"])
def test_a_security_task_of_another_type_is_unaffected(dispatcher, task_type):
    assert dispatcher.launch_kind(_ret(task_type=task_type), "developer") == "operator-pickup"


# --- through a tick ------------------------------------------------------------------------


def test_a_return_launches_with_the_fixed_prompt(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    path, task = write_task(**_ret(status="submitted", requires_approval=False, risk_level="low"))
    dispatcher.process_submitted({})

    assert dispatcher.load_yaml(path)["status"] == "approved"
    [launch] = launches
    assert launch["argv"][-1] == (
        f"You have a pending task (id={task['id']}). Check your task queue and proceed."
    )
    record = dispatcher.read_run_record(dispatcher.LAUNCH_DIR / f"developer-{task['id'][:8]}.json")
    assert record["launched_by"] == "dispatcher-return"
    assert "dispatcher-return" in dispatcher.DISPATCHER_LAUNCHED_BY
    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    md = approved["metadata"]
    assert (md["launch"], md["severity_max"], md["finding_count"]) == ("return", "medium", 2)
    assert "hold_rule" not in md
    assert not [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]


def test_a_held_return_approves_launches_nothing_and_notifies(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})

    assert launches == []
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "approved"
    assert "held for Ted, not started: round 3 at the ceiling" in stored["history"][-1]["note"]
    [hold] = [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]
    room, title, body = hold
    assert room == dispatcher.HOLD_NOTIFY_ROOM == "approvals"
    assert title == "[INPUT NEEDED] b-1"
    assert "Agent: developer | Task: bbbbbbbb | Round: 3 | Severity max: medium" in body
    assert "Held: round 3 at the ceiling with a medium finding" in body
    assert "CloudCLI" in body and "bbbbbbbb" in body
    # no `[task ready]` to the agent room: the hold notice replaces it
    assert not [n for n in notifications if n[1].startswith("[task ready]")]
    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    assert (approved["metadata"]["launch"], approved["metadata"]["hold_rule"]) == (
        "return-hold",
        "round_ceiling",
    )
    assert not [ev for ev, _ in bus if ev not in ("task.approved",)]


def test_a_security_hold_reason_is_not_in_the_bus_event(
    dispatcher, notifications, bus, launchable, write_task
):
    reason = "rotation list non-empty (F-02)"
    write_task(**_ret(status="submitted", audit_outcome=_outcome(operator_hold=reason)))
    dispatcher.process_submitted({})

    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    assert approved["metadata"]["hold_rule"] == "operator_hold"
    assert reason not in repr(approved)
    [hold] = [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]
    assert f"`{reason}`" in hold[2]


def test_a_malformed_return_holds_with_a_fixed_reason(
    dispatcher, launches, notifications, bus, launchable, write_task
):
    write_task(**_ret(status="submitted", audit_outcome={"severity_max": "<b>x</b>"}))
    dispatcher.process_submitted({})

    assert launches == []
    [hold] = [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]
    assert dispatcher._MALFORMED in hold[2] and "<b>" not in hold[2]
    assert "Severity max: unknown" in hold[2]
    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    assert approved["metadata"]["hold_rule"] == "malformed"


def test_a_hostile_build_name_is_not_echoed(dispatcher, notifications, launchable, write_task):
    write_task(**_ret(status="submitted", audit_round=3, build_name="x](http://evil) @room"))
    dispatcher.process_submitted({})
    [hold] = [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]
    assert hold[1] == "[INPUT NEEDED] (no build name)"


def test_an_old_template_return_goes_to_pickup_as_before(
    dispatcher, launches, notifications, launchable, write_task
):
    task = _ret(status="submitted")
    del task["audit_outcome"]
    path, _ = write_task(**task)
    dispatcher.process_submitted({})

    assert launches == []
    assert dispatcher.load_yaml(path)["status"] == "approved"
    assert [n for n in notifications if n[1].startswith("[task ready]")]
    assert not [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]


# --- the gate and the dispatch branch agree ------------------------------------------------


def test_a_return_waits_for_a_slot_at_submitted(
    dispatcher, launches, live_pids, launchable, monkeypatch, write_task
):
    from test_backpressure import _record

    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(11)
    _record(dispatcher, "developer", 11)
    path, _ = write_task(**_ret(status="submitted"))
    before = path.read_bytes()

    dispatcher.process_submitted({})

    assert launches == []
    assert path.read_bytes() == before


def test_a_held_return_takes_no_slot(
    dispatcher, launches, live_pids, launchable, monkeypatch, write_task
):
    """A hold launches nothing, so it must not queue behind a live session."""
    from test_backpressure import _record

    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(11)
    _record(dispatcher, "developer", 11)
    path, _ = write_task(**_ret(status="submitted", audit_round=3))

    dispatcher.process_submitted({})

    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_an_auth_outage_holds_a_return_at_submitted(
    dispatcher, launches, launchable, monkeypatch, write_task
):
    monkeypatch.setattr(dispatcher, "auth_outage_active", lambda: True)
    path, _ = write_task(**_ret(status="submitted"))
    dispatcher.process_submitted({})
    assert launches == [] and dispatcher.load_yaml(path)["status"] == "submitted"


# --- the routing-failed retry takes the same decision --------------------------------------


def _routing_failed(**kw) -> dict:
    return _ret(
        status="routing-failed",
        retry_policy={"retry_count": 1, "max_retries": 3, "next_retry_at": None},
        **kw,
    )


def test_retry_launches_a_return(dispatcher, launches, launchable, write_task):
    path, _ = write_task(**_routing_failed())
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    assert len(launches) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_retry_holds_a_held_return_even_in_auto(
    dispatcher, launches, notifications, launchable, write_task
):
    path, _ = write_task(**_routing_failed(audit_round=3, workflow_mode="auto"))
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    assert launches == []
    assert dispatcher.load_yaml(path)["status"] == "approved"
    assert [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]


def test_retry_waits_for_a_slot(
    dispatcher, launches, live_pids, launchable, monkeypatch, write_task
):
    from test_backpressure import _record

    monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
    live_pids.add(11)
    _record(dispatcher, "developer", 11)
    path, _ = write_task(**_routing_failed())
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    assert launches == [] and dispatcher.load_yaml(path)["status"] == "routing-failed"


# --- config --------------------------------------------------------------------------------


def test_defaults(dispatcher):
    assert dispatcher.RETURN_ROUND_CEILING == 3
    assert dispatcher.HOLD_NOTIFY_ROOM == "approvals"


@pytest.mark.parametrize(
    "raw, room",
    [
        (None, "approvals"),
        ("", "approvals"),
        ("  ops-holds ", "ops-holds"),
        ("@room", "approvals"),
        ("Approvals", "approvals"),
        ("a b", "approvals"),
        ("x" * 65, "approvals"),
        ("../alerts", "approvals"),
    ],
)
def test_a_bad_hold_room_falls_back_to_approvals(dispatcher, raw, room):
    assert dispatcher._hold_notify_room(raw) == room


def test_extra_metadata_never_replaces_a_correlation_field(dispatcher):
    md = dispatcher.bus_metadata(
        {"id": "real", "build_name": "b"},
        to_status="approved",
        extra={"task_id": "forged", "launch": "return"},
    )
    assert (md["task_id"], md["launch"], md["to_status"]) == ("real", "return", "approved")


# --- the hold is on the record, and its notice is retried until it goes out (F-01, F-02) ---


def test_a_held_return_records_the_hold_and_its_notice(
    dispatcher, notifications, launchable, write_task
):
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    stored = dispatcher.load_yaml(path)
    assert stored["return_hold"] == {"rule": "round_ceiling", "notified": True}


@pytest.mark.parametrize(
    "outcome, rule",
    [
        (_outcome(operator_hold="rotate key"), "operator_hold"),
        ({"severity_max": "x"}, "malformed"),
    ],
)
def test_the_hold_rule_is_fixed_vocabulary(
    dispatcher, notifications, launchable, write_task, outcome, rule
):
    path, _ = write_task(**_ret(status="submitted", audit_outcome=outcome))
    dispatcher.process_submitted({})
    assert dispatcher.load_yaml(path)["return_hold"]["rule"] == rule


def test_a_launched_return_has_no_hold_marker(dispatcher, launches, launchable, write_task):
    path, _ = write_task(**_ret(status="submitted", requires_approval=False))
    dispatcher.process_submitted({})
    assert len(launches) == 1
    assert "return_hold" not in dispatcher.load_yaml(path)


def _failing_then(monkeypatch, dispatcher, results):
    """matrix_notify answering each hold notice from `results` in turn; returns the call log."""
    calls: list[tuple[str, str, str]] = []
    holds = iter(results)

    def fake(room, title, body):
        calls.append((room, title, body))
        return next(holds, True) if title.startswith("[INPUT NEEDED]") else True

    monkeypatch.setattr(dispatcher, "matrix_notify", fake)
    return calls


def test_a_lost_notice_is_reposted_next_tick(dispatcher, monkeypatch, launchable, write_task):
    calls = _failing_then(monkeypatch, dispatcher, [False, False, True])
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    holds = [c for c in calls if c[1].startswith("[INPUT NEEDED]")]
    assert len(holds) == 1
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is False

    dispatcher.renotify_held_returns()  # fails again: still false
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is False
    dispatcher.renotify_held_returns()  # goes out
    stored = dispatcher.load_yaml(path)
    assert stored["return_hold"]["notified"] is True
    assert stored["status"] == "approved"
    repost = [c for c in calls if c[1].startswith("[INPUT NEEDED]")][-1]
    assert "Held: round 3 at the ceiling with a medium finding" in repost[2]

    n = len(calls)
    dispatcher.renotify_held_returns()  # delivered: never posted twice
    assert len(calls) == n


def test_a_claimed_held_return_is_not_reposted(dispatcher, monkeypatch, launchable, write_task):
    calls = _failing_then(monkeypatch, dispatcher, [False])
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    task = dispatcher.load_yaml(path)
    task["status"] = "in-progress"
    dispatcher.atomic_write(path, task)
    n = len(calls)
    dispatcher.renotify_held_returns()
    assert len(calls) == n


@pytest.mark.parametrize(
    "kw",
    [
        {"source_agent": "research"},
        {"task_type": "review"},
        {"return_hold": "yes"},
        {"return_hold": {"rule": "round_ceiling"}},
    ],
)
def test_renotify_reads_only_held_security_returns(dispatcher, notifications, write_task, kw):
    unannounced = {"rule": "malformed", "notified": False}
    write_task(**_ret(status="approved", return_hold=dict(unannounced)))
    notifications.clear()
    write_task(**_ret(status="approved", **{"return_hold": dict(unannounced), **kw}))
    # only the first (genuinely held, unannounced) task is posted
    dispatcher.renotify_held_returns()
    assert len([n for n in notifications if n[1].startswith("[INPUT NEEDED]")]) == 1


def test_a_poison_file_does_not_stop_renotify(dispatcher, notifications, monkeypatch, write_task):
    write_task(**_ret(status="approved", return_hold={"rule": "malformed", "notified": False}))
    write_task(**_ret(status="approved", return_hold={"rule": "malformed", "notified": False}))
    real = dispatcher.return_verdict
    seen = []

    def boom(task):
        seen.append(task["id"])
        if len(seen) == 1:
            raise RuntimeError("x")
        return real(task)

    monkeypatch.setattr(dispatcher, "return_verdict", boom)
    dispatcher.renotify_held_returns()
    assert len(seen) == 2
    assert len([n for n in notifications if n[1].startswith("[INPUT NEEDED]")]) == 1


def test_the_retry_path_records_the_hold(dispatcher, notifications, launchable, write_task):
    path, _ = write_task(**_routing_failed(audit_round=3))
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})
    assert dispatcher.load_yaml(path)["return_hold"] == {
        "rule": "round_ceiling",
        "notified": True,
    }


def test_the_tick_renotifies(dispatcher, monkeypatch):
    order = []
    monkeypatch.setattr(dispatcher, "reap_runs", lambda: [])
    monkeypatch.setattr(dispatcher, "sweep_dead_runs", lambda dead: None)
    monkeypatch.setattr(dispatcher, "process_submitted", lambda m: order.append("submitted"))
    monkeypatch.setattr(dispatcher, "process_routing_failed", lambda m: order.append("retry"))
    monkeypatch.setattr(dispatcher, "renotify_held_returns", lambda: order.append("renotify"))
    monkeypatch.setattr(dispatcher, "archive_expired", lambda: order.append("archive"))
    assert dispatcher.main() == 0
    assert order == ["submitted", "retry", "renotify", "archive"]


def test_a_claim_during_the_post_is_not_overwritten(
    dispatcher, monkeypatch, launchable, write_task
):
    """The notice is a network call. A claim landing while it runs must survive (FW-37)."""
    path, _ = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )

    def claim_then_deliver(room, title, body):
        task = dispatcher.load_yaml(path)
        task["status"] = "in-progress"
        dispatcher.atomic_write(path, task)
        return True

    monkeypatch.setattr(dispatcher, "matrix_notify", claim_then_deliver)
    dispatcher.renotify_held_returns()
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "in-progress"
    assert stored["return_hold"]["notified"] is False
