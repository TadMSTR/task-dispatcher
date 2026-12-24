"""Security returns: `return` and `return-hold` (build-loop-autostart-2026-12 p1, p3).

A security return with an `audit_outcome` starts its build agent without Ted, unless
security set an operator hold, the record is malformed, or host-forge/scripts
`round-continuation.py --return` says halt or can't answer (p3, Ted 2026-12-18). Three
properties are tested that would each fail quietly in production:

- both of the script's answers, everything it can't answer, and every way a record can be
  malformed: each hold holds and never launches;
- a return WITHOUT the field is decided exactly as before, so the dispatcher is inert until
  security sends it;
- the backpressure gate and the dispatch branch read one decision.
"""

from __future__ import annotations

import pytest

AUDIT_ID = "aaaaaaaa-1111-4222-8333-444444444444"
# What round-continuation.py says for a round-3 Medium (recorded from host-forge/scripts
# round-continuation 0.1.0, 2026-12-18).
HALT = {"action": "halt", "reason": "medium finding past the soft ceiling"}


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


# --- return_verdict: the round decision is round-continuation.py's (p3) -------------------


def test_a_return_with_a_round_asks_the_script(dispatcher, round_script):
    task = _ret(audit_round=3)
    assert dispatcher.return_verdict(task) == ("return", None)
    assert round_script.calls == [
        [
            dispatcher.round_gate.ROUND_CONTINUATION_PYTHON,
            "-I",
            str(dispatcher.round_gate.ROUND_CONTINUATION_SCRIPT),
            "--return",
            task["id"],
            "--queue",
            str(dispatcher.TASK_QUEUE_DIR),
        ]
    ]


def test_the_script_is_the_system_python_under_scripts(dispatcher):
    assert dispatcher.round_gate.ROUND_CONTINUATION_PYTHON == "/usr/bin/python3"
    assert dispatcher.round_gate.ROUND_CONTINUATION_SCRIPT.parts[-2:] == (
        "scripts",
        "round-continuation.py",
    )


@pytest.mark.parametrize(
    "code, action", [(0, "continue"), (10, "continue-notify")], ids=["continue", "notify"]
)
def test_continue_starts_the_build_agent(dispatcher, round_script, code, action):
    round_script.answer(code, {"action": action, "reason": "round 3 1 Low/Info"})
    assert dispatcher.return_verdict(_ret(audit_round=4)) == ("return", None)


def test_halt_holds_with_the_scripts_reason(dispatcher, round_script):
    round_script.answer(20, HALT)
    assert dispatcher.return_verdict(_ret(audit_round=3)) == (
        "return-hold",
        "round decision: `medium finding past the soft ceiling`",
    )


def test_the_scripts_reason_is_filtered_like_security_text(dispatcher, round_script):
    round_script.answer(20, {"action": "halt", "reason": "`x` @room\n[a](http://e)" + "y" * 400})
    _, reason = dispatcher.return_verdict(_ret(audit_round=3))
    assert reason.startswith("round decision: `") and reason.endswith("`")
    inner = reason.removeprefix("round decision: `").removesuffix("`")
    assert "`" not in inner and "@" not in inner and "\n" not in inner
    assert len(inner) <= dispatcher.round_gate.OPERATOR_HOLD_MAX
    # The link stays inside the code span, so Matrix renders it as text (audit F-04)
    assert "[a](http://e)" in inner


def test_an_unavailable_decision_logs_the_scripts_first_stderr_line(
    dispatcher, round_script, caplog
):
    """Audit F-01: the cause reaches the log, bounded and filtered; later lines do not."""
    round_script.answer(
        3, None, stdout=b"", stderr=b"round-continuation: queue: 'x.yml' \x1b[31m@room\nsecond"
    )
    with caplog.at_level("WARNING"):
        assert dispatcher.return_verdict(_ret(audit_round=2)) == (
            "return-hold",
            "round decision unavailable",
        )
    [line] = [r.getMessage() for r in caplog.records if "round-continuation for" in r.getMessage()]
    assert "queue: 'x.yml'" in line
    assert "\x1b" not in line and "@" not in line and "second" not in line


def test_an_unavailable_decision_is_its_own_hold_rule(dispatcher):
    """Audit F-01: an outage reads apart from the rule, on the bus and on the record."""
    task = _ret(audit_round=3)
    assert (
        dispatcher.return_metadata(task, "return-hold", "round decision unavailable")["hold_rule"]
        == "round_unavailable"
    )
    assert (
        dispatcher.return_metadata(task, "return-hold", "round decision: `halt`")["hold_rule"]
        == "round_ceiling"
    )
    dispatcher.mark_return_hold(task, "round decision unavailable")
    assert task["return_hold"]["rule"] == "round_unavailable"


def test_an_empty_halt_reason_still_says_halt(dispatcher, round_script):
    round_script.answer(20, {"action": "halt", "reason": ""})
    assert dispatcher.return_verdict(_ret(audit_round=6)) == (
        "return-hold",
        "round decision: `halt`",
    )


@pytest.mark.parametrize(
    "code, record, stdout, raises",
    [
        (3, None, b"", None),  # the script's own error
        (2, None, b"", None),  # usage
        (1, {"action": "continue", "reason": ""}, None, None),  # not one of its codes
        (0, {"action": "halt", "reason": ""}, None, None),  # exit and action disagree
        (20, {"action": "continue", "reason": ""}, None, None),
        (10, {"action": "continue", "reason": ""}, None, None),
        (0, None, b"not json", None),
        (0, None, b"", None),
        (0, None, b"[]", None),
        (0, None, b"\xff\xfe", None),
        (0, {"action": "continue"}, None, None),  # no reason
        (20, {"action": "halt", "reason": 7}, None, None),
        (0, None, b'{"action": "continue", "reason": ""}' + b" " * 5000, None),  # too long
        (0, None, None, __import__("subprocess").TimeoutExpired(["x"], 15)),
        (0, None, None, FileNotFoundError("/usr/bin/python3")),
        (0, None, None, RuntimeError("anything")),
    ],
)
def test_anything_the_script_cannot_answer_holds(
    dispatcher, round_script, code, record, stdout, raises
):
    round_script.answer(code, record, stdout=stdout, raises=raises)
    assert dispatcher.return_verdict(_ret(audit_round=2)) == (
        "return-hold",
        "round decision unavailable",
    )


def test_no_round_operator_hold_and_malformed_never_ask(dispatcher, round_script):
    """The checks that stay in the dispatcher run first and need no answer."""
    _write_audit(dispatcher)
    dispatcher.return_verdict(_ret(audit_round=None))
    dispatcher.return_verdict(_ret(audit_outcome=_outcome(operator_hold="x")))
    dispatcher.return_verdict(_ret(audit_round=0))
    dispatcher.return_verdict(_ret(audit_round=True))
    dispatcher.return_verdict(_ret(audit_outcome={"finding_count": "1"}))
    assert dispatcher.return_verdict(_ret(id="../../x")) == ("return-hold", dispatcher._MALFORMED)
    assert dispatcher.return_verdict(_ret(id=None)) == ("return-hold", dispatcher._MALFORMED)
    # A valid id with something after it: .match or .search would accept these (audit F-08)
    good = "bbbbbbbb-1111-4222-8333-444444444444"
    for bad in (good + "\n", good + "0", good + "/../x"):
        assert dispatcher.return_verdict(_ret(id=bad)) == ("return-hold", dispatcher._MALFORMED)
    assert round_script.calls == []


def test_one_answer_per_return_per_tick(dispatcher, round_script):
    task = _ret(audit_round=3)
    round_script.answer(20, HALT)
    for _ in range(3):
        assert dispatcher.launch_kind(task, "developer") == "return-hold"
    dispatcher.return_verdict(task)
    assert len(round_script.calls) == 1
    other = _ret(id="cccccccc-1111-4222-8333-444444444444", audit_round=3)
    dispatcher.return_verdict(other)
    assert len(round_script.calls) == 2


def test_a_tick_asks_once_for_the_gate_the_dispatch_and_the_notice(
    dispatcher, launches, notifications, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    assert len(round_script.calls) == 1
    assert (
        "round decision: `medium finding past the soft ceiling`"
        in (dispatcher.load_yaml(path)["history"][-1]["note"])
    )


def test_main_starts_each_tick_with_no_answers(dispatcher, monkeypatch):
    dispatcher.round_gate._round_memo["x"] = ("return", None)
    for name in ("load_manifests", "reap_runs"):
        monkeypatch.setattr(dispatcher, name, lambda *a: [] if name == "reap_runs" else {})
    for name in (
        "sweep_dead_runs",
        "process_submitted",
        "process_routing_failed",
        "renotify_holds",
        "archive_expired",
        "flush_quarantine_alert",
    ):
        monkeypatch.setattr(dispatcher, name, lambda *a: None)
    assert dispatcher.main() == 0
    assert dispatcher.round_gate._round_memo == {}


def test_the_fixed_ceiling_is_gone(dispatcher):
    assert not hasattr(dispatcher, "RETURN_ROUND_CEILING")
    assert not hasattr(dispatcher, "HOLD_SEVERITIES")


def _import_with_env(dispatcher, env_extra: dict) -> str:
    import os
    import subprocess
    import sys

    env = {**os.environ, **env_extra}
    proc = subprocess.run(
        [sys.executable, "-c", "import task_dispatcher.cli"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout  # the dispatcher logs to stdout (cron's redirect is the one sink)


def test_a_leftover_ceiling_env_is_warned_once(dispatcher, real_popen):
    err = _import_with_env(dispatcher, {"DISPATCHER_RETURN_ROUND_CEILING": "4"})
    assert err.count("DISPATCHER_RETURN_ROUND_CEILING is set but ignored") == 1
    assert "round-continuation.py" in err
    err = _import_with_env(dispatcher, {})
    assert "DISPATCHER_RETURN_ROUND_CEILING" not in err


# --- the real process ------------------------------------------------------------------------


def _script(tmp_path, body: str):
    path = tmp_path / "round-continuation.py"
    path.write_text(body)
    return path


def test_a_real_child_answers(dispatcher, real_popen, monkeypatch, tmp_path):
    import sys

    from conftest import _REAL_RUN_ROUND_SCRIPT

    monkeypatch.setattr(dispatcher.round_gate, "_run_round_script", _REAL_RUN_ROUND_SCRIPT)
    monkeypatch.setattr(dispatcher.round_gate, "ROUND_CONTINUATION_PYTHON", sys.executable)
    script = _script(
        tmp_path,
        "import json, sys\n"
        "assert sys.argv[1:3] == ['--return', 'bbbbbbbb-1111-4222-8333-444444444444']\n"
        "reason = 'diverging: security round 2 3 findings, security round 1 2'\n"
        "print(json.dumps({'action': 'halt', 'reason': reason}))\n"
        "sys.exit(20)\n",
    )
    monkeypatch.setattr(dispatcher.round_gate, "ROUND_CONTINUATION_SCRIPT", script)
    assert dispatcher.return_verdict(_ret(audit_round=2)) == (
        "return-hold",
        "round decision: `diverging: security round 2 3 findings, security round 1 2`",
    )


def test_a_real_child_that_hangs_is_a_hold(dispatcher, real_popen, monkeypatch, tmp_path):
    import sys

    from conftest import _REAL_RUN_ROUND_SCRIPT

    monkeypatch.setattr(dispatcher.round_gate, "_run_round_script", _REAL_RUN_ROUND_SCRIPT)
    monkeypatch.setattr(dispatcher.round_gate, "ROUND_CONTINUATION_PYTHON", sys.executable)
    monkeypatch.setattr(dispatcher.round_gate, "ROUND_CONTINUATION_TIMEOUT", 1)
    monkeypatch.setattr(
        dispatcher.round_gate,
        "ROUND_CONTINUATION_SCRIPT",
        _script(tmp_path, "import time\ntime.sleep(30)\n"),
    )
    assert dispatcher.return_verdict(_ret(audit_round=2)) == (
        "return-hold",
        "round decision unavailable",
    )


def test_a_missing_script_is_a_hold(dispatcher, real_popen, monkeypatch, tmp_path):
    from conftest import _REAL_RUN_ROUND_SCRIPT

    monkeypatch.setattr(dispatcher.round_gate, "_run_round_script", _REAL_RUN_ROUND_SCRIPT)
    monkeypatch.setattr(dispatcher.round_gate, "ROUND_CONTINUATION_SCRIPT", tmp_path / "absent.py")
    assert dispatcher.return_verdict(_ret(audit_round=2))[0] == "return-hold"


def test_the_real_script_end_to_end(dispatcher, real_popen, monkeypatch):
    """Against host-forge/scripts when a checkout is named (HOST_FORGE_SCRIPTS=<its scripts/>).

    That repo is private to forge, so CI has no checkout and this skips there; HALT above is
    the same answer recorded from round-continuation 0.1.0.
    """
    import os
    from pathlib import Path

    from conftest import _REAL_RUN_ROUND_SCRIPT

    root = os.environ.get("HOST_FORGE_SCRIPTS")
    script = Path(root) / "round-continuation.py" if root else None
    if script is None or not script.is_file():
        pytest.skip("no host-forge/scripts checkout (HOST_FORGE_SCRIPTS)")
    monkeypatch.setattr(dispatcher.round_gate, "_run_round_script", _REAL_RUN_ROUND_SCRIPT)
    monkeypatch.setattr(dispatcher.round_gate, "ROUND_CONTINUATION_SCRIPT", script)
    prev = _ret(id="dddddddd-1111-4222-8333-444444444444", audit_round=2, status="completed")
    prev["audit_outcome"] = _outcome(finding_count=2, severity_max="low")
    dispatcher.atomic_write(dispatcher.TASK_QUEUE_DIR / "20261218-000000-dddddddd.yml", prev)
    medium = _ret(audit_round=3, status="submitted", created="2026-12-18 01:00:00+00:00")
    medium["audit_outcome"] = _outcome(finding_count=1, severity_max="medium")
    dispatcher.atomic_write(dispatcher.TASK_QUEUE_DIR / "20261218-010000-bbbbbbbb.yml", medium)
    assert dispatcher.return_verdict(medium) == (
        "return-hold",
        f"round decision: `{HALT['reason']}`",
    )
    dispatcher.round_gate._round_memo.clear()
    low = {**medium, "audit_outcome": _outcome(finding_count=1, severity_max="low")}
    dispatcher.atomic_write(dispatcher.TASK_QUEUE_DIR / "20261218-010000-bbbbbbbb.yml", low)
    assert dispatcher.return_verdict(low) == ("return", None)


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
    assert len(inner) <= dispatcher.round_gate.OPERATOR_HOLD_MAX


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


def test_a_hold_outranks_auto(dispatcher, round_script):
    round_script.answer(20, HALT)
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
    assert launch["env"]["FORGE_LAUNCH_KIND"] == "return"
    assert launch["env"]["FORGE_TASK_ID"] == task["id"]
    record = dispatcher.read_run_record(dispatcher.LAUNCH_DIR / f"developer-{task['id'][:8]}.json")
    assert record["launched_by"] == "dispatcher-return"
    assert "dispatcher-return" in dispatcher.DISPATCHER_LAUNCHED_BY
    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    md = approved["metadata"]
    assert (md["launch"], md["severity_max"], md["finding_count"]) == ("return", "medium", 2)
    assert "hold_rule" not in md
    assert not [ev for ev, _ in bus if ev == "task.held"]
    assert not [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]


def test_a_held_return_approves_launches_nothing_and_notifies(
    dispatcher, launches, notifications, bus, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})

    assert launches == []
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "approved"
    assert (
        "held for Ted, not started: round decision: `medium finding past the soft ceiling`"
        in stored["history"][-1]["note"]
    )
    [hold] = [n for n in notifications if n[1].startswith("[INPUT NEEDED]")]
    room, title, body = hold
    assert room == dispatcher.HOLD_NOTIFY_ROOM == "approvals"
    assert title == "[INPUT NEEDED] b-1"
    assert "Agent: developer | Task: bbbbbbbb | audit_round: 3 | Severity max: medium" in body
    assert "Held: round decision: `medium finding past the soft ceiling`" in body
    assert "CloudCLI" in body and "bbbbbbbb" in body
    # no `[task ready]` to the agent room: the hold notice replaces it
    assert not [n for n in notifications if n[1].startswith("[task ready]")]
    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    assert (approved["metadata"]["launch"], approved["metadata"]["hold_rule"]) == (
        "return-hold",
        "round_ceiling",
    )
    # The status change, then the decision (agent-bus 0.8.0), and nothing else.
    assert [ev for ev, _ in bus] == ["task.approved", "task.held"]


def test_a_security_hold_reason_is_not_in_the_bus_event(
    dispatcher, notifications, bus, launchable, write_task
):
    reason = "rotation list non-empty (F-02)"
    write_task(**_ret(status="submitted", audit_outcome=_outcome(operator_hold=reason)))
    dispatcher.process_submitted({})

    [approved] = [kw for ev, kw in bus if ev == "task.approved"]
    assert approved["metadata"]["hold_rule"] == "operator_hold"
    assert reason not in repr(approved)
    [held] = [kw for ev, kw in bus if ev == "task.held"]
    assert held["metadata"]["hold_rule"] == "operator_hold"
    assert reason not in repr(held)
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


def test_a_hostile_build_name_is_not_echoed(
    dispatcher, notifications, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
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
    dispatcher, launches, live_pids, launchable, monkeypatch, write_task, round_script
):
    """A hold launches nothing, so it must not queue behind a live session."""
    round_script.answer(20, HALT)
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
    assert launches[0]["env"]["FORGE_LAUNCH_KIND"] == "return"
    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_retry_holds_a_held_return_even_in_auto(
    dispatcher, launches, notifications, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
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
    assert dispatcher.HOLD_NOTIFY_ROOM == "approvals"
    assert dispatcher.round_gate.ROUND_CONTINUATION_TIMEOUT == 15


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
    dispatcher, notifications, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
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


def test_a_lost_notice_is_reposted_next_tick(
    dispatcher, monkeypatch, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
    calls = _failing_then(monkeypatch, dispatcher, [False, False, True])
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    holds = [c for c in calls if c[1].startswith("[INPUT NEEDED]")]
    assert len(holds) == 1
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is False

    dispatcher.renotify_holds()  # fails again: still false
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is False
    dispatcher.renotify_holds()  # goes out
    stored = dispatcher.load_yaml(path)
    assert stored["return_hold"]["notified"] is True
    assert stored["status"] == "approved"
    repost = [c for c in calls if c[1].startswith("[INPUT NEEDED]")][-1]
    # the recorded rule, not a fresh answer: the script's reason is in the history note
    assert f"Held: {dispatcher._REPOST_ROUND_CEILING}" in repost[2]
    assert len(round_script.calls) == 1

    n = len(calls)
    dispatcher.renotify_holds()  # delivered: never posted twice
    assert len(calls) == n


def test_a_reposted_unavailable_hold_says_unavailable(
    dispatcher, monkeypatch, launchable, write_task, round_script
):
    """Audit R2-02: the script fails at the hold and the notice is lost; on the next tick the
    script answers `continue`. The re-post still names the outage, never "malformed", and the
    script is not asked again."""
    round_script.answer(3, stdout=b"")
    calls = _failing_then(monkeypatch, dispatcher, [False, True])
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    hold = dispatcher.load_yaml(path)["return_hold"]
    assert (hold["rule"], hold["notified"]) == ("round_unavailable", False)
    asked = len(round_script.calls)
    round_script.answer(0, {"action": "continue", "reason": ""})
    dispatcher.round_gate._round_memo.clear()  # a new tick
    dispatcher.renotify_holds()
    repost = [c for c in calls if c[1].startswith("[INPUT NEEDED]")][-1]
    assert "Held: round decision unavailable" in repost[2]
    assert "malformed" not in repost[2]
    assert len(round_script.calls) == asked
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is True


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ("malformed", "the return's audit_outcome or round is malformed"),
        ("round_ceiling", "round decision: halt (the reason is in the task's history note)"),
        ("round_unavailable", "round decision unavailable"),
        ("something-else", "the return's audit_outcome or round is malformed"),
        (None, "the return's audit_outcome or round is malformed"),
    ],
)
def test_the_repost_reason_is_the_recorded_rule(dispatcher, round_script, rule, expected):
    round_script.answer(0, {"action": "continue", "reason": ""})
    task = {**_ret(audit_round=3), "return_hold": {"rule": rule, "notified": False}}
    assert dispatcher._return_hold_reason(task) == expected
    assert round_script.calls == []


def test_a_reposted_operator_hold_keeps_securitys_text(dispatcher, round_script):
    task = _ret(audit_round=3)
    task["audit_outcome"] = {**task["audit_outcome"], "operator_hold": "reopened: F-02"}
    task["return_hold"] = {"rule": "operator_hold", "notified": False}
    assert dispatcher._return_hold_reason(task) == "security hold: `reopened: F-02`"
    task["audit_outcome"]["operator_hold"] = None  # edited since: still a security hold
    assert dispatcher._return_hold_reason(task) == "security hold"
    task["audit_outcome"]["operator_hold"] = "@room `x`\x1b"
    assert dispatcher._return_hold_reason(task) == "security hold: `(at)room 'x'`"
    assert round_script.calls == []  # the script is never asked on a re-post


def test_a_claimed_held_return_is_not_reposted(dispatcher, monkeypatch, launchable, write_task):
    calls = _failing_then(monkeypatch, dispatcher, [False])
    path, _ = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})
    task = dispatcher.load_yaml(path)
    task["status"] = "in-progress"
    dispatcher.atomic_write(path, task)
    n = len(calls)
    dispatcher.renotify_holds()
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
    dispatcher.renotify_holds()
    assert len([n for n in notifications if n[1].startswith("[INPUT NEEDED]")]) == 1


def test_a_poison_file_does_not_stop_renotify(dispatcher, notifications, monkeypatch, write_task):
    # operator_hold: the one rule whose re-post reads the record's text, through _shown()
    held = {
        "status": "approved",
        "audit_outcome": {"finding_count": 1, "severity_max": "low", "operator_hold": "x"},
        "return_hold": {"rule": "operator_hold", "notified": False},
    }
    write_task(**_ret(**held))
    write_task(**_ret(**held))
    real = dispatcher._shown
    seen = []

    def boom(text):
        seen.append(text)
        if len(seen) == 1:
            raise RuntimeError("x")
        return real(text)

    monkeypatch.setattr(dispatcher, "_shown", boom)
    dispatcher.renotify_holds()
    assert len(seen) == 2
    assert len([n for n in notifications if n[1].startswith("[INPUT NEEDED]")]) == 1


def test_the_retry_path_records_the_hold(
    dispatcher, notifications, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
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
    monkeypatch.setattr(dispatcher, "renotify_holds", lambda: order.append("renotify"))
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
    dispatcher.renotify_holds()
    stored = dispatcher.load_yaml(path)
    assert stored["status"] == "in-progress"
    assert stored["return_hold"]["notified"] is False


# --- R2-02: a notice that never goes out is escalated; a delivered one is never "failed" ---


def test_repeated_failures_alert_once(dispatcher, monkeypatch, write_task):
    n = getattr(dispatcher, "HOLD_NOTIFY_ESCALATE_AFTER", 5)  # pre-fix fails on behaviour
    calls = _failing_then(monkeypatch, dispatcher, [False] * (n + 3))
    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    for _ in range(n - 1):
        dispatcher.renotify_holds()
    assert [c for c in calls if c[0] == "alerts"] == []
    assert dispatcher.load_yaml(path)["return_hold"]["attempts"] == n - 1

    dispatcher.renotify_holds()  # the n-th failure
    alerts = [c for c in calls if c[0] == "alerts"]
    assert len(alerts) == 1
    assert task["id"][:8] in alerts[0][1]
    assert f"{n} failed attempts since it was last delivered" in alerts[0][2]
    assert "in a row" not in alerts[0][2] and "has not been announced" not in alerts[0][2]
    assert dispatcher.load_yaml(path)["return_hold"]["escalated"] is True

    dispatcher.renotify_holds()
    dispatcher.renotify_holds()
    assert len([c for c in calls if c[0] == "alerts"]) == 1  # once, not every tick
    stored = dispatcher.load_yaml(path)
    assert stored["return_hold"]["notified"] is False
    assert stored["status"] == "approved"


def test_a_delivered_post_resets_the_count(dispatcher, monkeypatch, write_task):
    """Failures before a delivered post don't count towards the alert (audit R3-02 b)."""
    n = getattr(dispatcher, "HOLD_NOTIFY_ESCALATE_AFTER", 5)
    calls = _failing_then(monkeypatch, dispatcher, [False] * (n - 1) + [True] + [False] * (n - 1))
    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    for _ in range(n - 1):
        dispatcher.renotify_holds()
    assert dispatcher.post_return_hold(path, task, "x") is True
    assert "attempts" not in dispatcher.load_yaml(path)["return_hold"]
    for _ in range(n - 1):
        dispatcher.post_return_hold(path, task, "x")
    assert dispatcher.load_yaml(path)["return_hold"]["attempts"] == n - 1
    assert [c for c in calls if c[0] == "alerts"] == []


def test_a_failed_alert_is_tried_again(dispatcher, monkeypatch, write_task):
    n = getattr(dispatcher, "HOLD_NOTIFY_ESCALATE_AFTER", 5)  # pre-fix fails on behaviour
    calls: list[tuple[str, str, str]] = []
    alert_results = iter([False, True])

    def fake(room, title, body):
        calls.append((room, title, body))
        return next(alert_results, True) if room == "alerts" else False

    monkeypatch.setattr(dispatcher, "matrix_notify", fake)
    path, _ = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    for _ in range(n):
        dispatcher.renotify_holds()
    assert "escalated" not in dispatcher.load_yaml(path)["return_hold"]
    dispatcher.renotify_holds()
    assert dispatcher.load_yaml(path)["return_hold"]["escalated"] is True
    assert len([c for c in calls if c[0] == "alerts"]) == 2


def test_a_failed_flag_write_still_counts_as_delivered(
    dispatcher, notifications, monkeypatch, write_task, caplog
):
    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )

    def disk_full(p, data):
        raise OSError("no space")

    monkeypatch.setattr(dispatcher, "atomic_write", disk_full)
    with caplog.at_level("WARNING"):
        assert dispatcher.post_return_hold(path, task, "x") is True
    assert "delivered; notified flag not recorded" in caplog.text
    assert "not delivered" not in caplog.text

    caplog.clear()
    with caplog.at_level("WARNING"):
        dispatcher.renotify_holds()
    assert "retry failed" not in caplog.text


# --- R2-03: the flag write holds task-queue-mcp's per-task lock -----------------------------


@pytest.mark.parametrize("delivered", [True, False])
def test_the_hold_write_holds_the_queue_lock(dispatcher, monkeypatch, write_task, delivered):
    """A claim (update_task, under .locks/<id>.lock) cannot land between this read and write."""
    import fcntl

    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    monkeypatch.setattr(dispatcher, "matrix_notify", lambda room, title, body: delivered)
    real_load = dispatcher.load_yaml
    held = []

    def probing_load(p):
        lock = dispatcher.TASK_QUEUE_DIR / ".locks" / f"{task['id']}.lock"
        lock.parent.mkdir(exist_ok=True)
        with open(lock, "w") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                held.append(False)
        return real_load(p)

    monkeypatch.setattr(dispatcher, "load_yaml", probing_load)
    dispatcher.post_return_hold(path, task, "x")
    assert held and all(held)
    hold = real_load(path)["return_hold"]
    assert hold["notified"] is delivered


class _Hung(BaseException):
    """Raised by the alarm below. A BaseException, so no per-task `except Exception` eats it."""


def test_a_held_queue_lock_times_out_instead_of_hanging_the_tick(
    dispatcher, monkeypatch, notifications, write_task, caplog
):
    """6d9d1a3acba0026b. Any same-uid process, and task-queue-mcp's container, can flock
    `.locks/<id>.lock`. A tick that waits on it for good never reaches the next task, the
    quarantine alert or the run-complete line, and cron stacks a new tick on it every two
    minutes. The lock is bounded, and a timeout is a failed write for that task only."""
    import fcntl
    import os
    import signal
    import time

    monkeypatch.setattr(dispatcher.run_wrap, "LOCK_TIMEOUT_SECONDS", 0.3)
    held_path, held = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    free_path, _ = write_task(
        **_ret(
            status="approved",
            id="cccccccc-1111-4222-8333-444444444444",
            return_hold={"rule": "malformed", "notified": False},
        )
    )
    before = held_path.read_bytes()
    lock = dispatcher.TASK_QUEUE_DIR / ".locks" / f"{held['id']}.lock"
    lock.parent.mkdir(mode=0o700)
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)

    def hung(signum, frame):
        raise _Hung("the tick blocked on the queue-task lock")

    previous = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)  # a regression fails here rather than hanging CI
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = time.monotonic()
        with caplog.at_level("INFO"):
            assert dispatcher.main() == 0
        assert time.monotonic() - start < 5
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        os.close(fd)

    assert held_path.read_bytes() == before
    assert dispatcher.load_yaml(free_path)["return_hold"]["notified"] is True
    assert "=== task-dispatcher run complete ===" in caplog.text


def test_an_uncounted_failure_is_logged(dispatcher, monkeypatch, write_task, caplog):
    _failing_then(monkeypatch, dispatcher, [False])
    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    monkeypatch.setattr(dispatcher, "atomic_write", lambda p, d: (_ for _ in ()).throw(OSError()))
    with caplog.at_level("WARNING"):
        assert dispatcher.post_return_hold(path, task, "x") is False
    assert "failure not counted" in caplog.text


def test_the_alert_checks_the_target_and_survives_a_failed_record(
    dispatcher, monkeypatch, write_task, caplog
):
    n = getattr(dispatcher, "HOLD_NOTIFY_ESCALATE_AFTER", 5)
    calls = _failing_then(monkeypatch, dispatcher, [False])
    path, task = write_task(
        **_ret(
            status="approved",
            target_agent="@room <b>",
            return_hold={"rule": "malformed", "notified": False, "attempts": n - 1},
        )
    )
    real_write = dispatcher.atomic_write
    writes = []

    def second_write_fails(p, d):
        writes.append(p)
        if len(writes) == 2:
            raise OSError()
        real_write(p, d)

    monkeypatch.setattr(dispatcher, "atomic_write", second_write_fails)
    with caplog.at_level("WARNING"):
        dispatcher.post_return_hold(path, task, "x")
    alerts = [c for c in calls if c[0] == "alerts"]
    assert len(alerts) == 1
    assert "@room" not in alerts[0][2] and "for ? (task" in alerts[0][2]
    assert "alert delivered; not recorded" in caplog.text


_UUID = "0d20f743-3283-45c6-980e-41df07bfdb48"


# `<uuid>\n` and `../<uuid>` pass re.match/$ and re.search; only fullmatch refuses them (R3-04).
@pytest.mark.parametrize("bad_id", ["../x", f"{_UUID}\n", f"../{_UUID}"])
def test_a_task_with_no_valid_id_is_posted_once_and_not_retried(
    dispatcher, notifications, write_task, bad_id
):
    path, task = write_task(
        **_ret(status="approved", id=bad_id, return_hold={"rule": "malformed", "notified": False})
    )
    assert dispatcher.post_return_hold(path, task, "x") is False
    assert len(notifications) == 1
    assert not (dispatcher.TASK_QUEUE_DIR / ".locks").exists()
    dispatcher.renotify_holds()
    assert len(notifications) == 1


# --- R2-01: only a return launch says it is one ---------------------------------------------


def test_other_launches_carry_no_return_kind(
    dispatcher, launches, launchable, write_task, monkeypatch
):
    """A plugin Start sets FORGE_TASK_ID too; only the dispatcher's return launch sets the kind.

    An inherited FORGE_LAUNCH_KIND must not reach a generic launch either.
    """
    monkeypatch.setenv("FORGE_LAUNCH_KIND", "return")
    write_task(
        source_agent="research",
        task_type="build",
        status="submitted",
        requires_approval=False,
        workflow_mode="auto",
    )
    legacy = _ret(
        status="submitted", requires_approval=False, workflow_mode="auto", target_agent="sysadmin"
    )
    del legacy["audit_outcome"]  # a return without the field takes the generic launch
    write_task(**legacy)
    dispatcher.process_submitted({})
    assert len(launches) == 2
    assert all("FORGE_LAUNCH_KIND" not in launch["env"] for launch in launches)


def test_a_planted_lock_link_is_refused_not_written_through(dispatcher, notifications, write_task):
    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    locks = dispatcher.TASK_QUEUE_DIR / ".locks"
    locks.mkdir()
    victim = dispatcher.TASK_QUEUE_DIR.parent / "victim.txt"
    victim.write_text("keep me")
    (locks / f"{task['id']}.lock").symlink_to(victim)
    assert dispatcher.post_return_hold(path, task, "x") is True  # delivered
    assert victim.read_text() == "keep me"
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is False


def test_the_lock_dir_is_created_private(dispatcher, notifications, write_task):
    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    dispatcher.post_return_hold(path, task, "x")
    mode = (dispatcher.TASK_QUEUE_DIR / ".locks").stat().st_mode & 0o777
    assert mode & 0o077 == 0


def test_a_planted_fifo_at_the_lock_path_does_not_hang(dispatcher, notifications, write_task):
    import os

    path, task = write_task(
        **_ret(status="approved", return_hold={"rule": "malformed", "notified": False})
    )
    locks = dispatcher.TASK_QUEUE_DIR / ".locks"
    locks.mkdir()
    os.mkfifo(locks / f"{task['id']}.lock")
    assert dispatcher.post_return_hold(path, task, "x") is True  # returns, never blocks
    assert dispatcher.load_yaml(path)["return_hold"]["notified"] is False


# --- task.held (agent-bus 0.8.0, vikunja#1740) ------------------------------------


def test_a_held_return_emits_task_held_after_task_approved(
    dispatcher, notifications, bus, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
    _, task = write_task(**_ret(status="submitted", audit_round=3, requires_approval=False))
    dispatcher.process_submitted({})

    [(ev1, approved), (ev2, held)] = bus
    assert (ev1, ev2) == ("task.approved", "task.held")
    assert approved["metadata"]["task_id"] == held["metadata"]["task_id"] == task["id"]
    for key in ("launch", "hold_rule", "severity_max", "finding_count"):
        assert held["metadata"][key] == approved["metadata"][key]
    assert held["metadata"]["launch"] == "return-hold"
    # A decision, not a status change: one queue write must match one event.
    assert "from_status" not in held["metadata"]
    assert "to_status" not in held["metadata"]
    assert held["source"] == "dispatcher"
    assert held["target"] == task["target_agent"]


def test_the_retry_path_emits_task_held_too(
    dispatcher, notifications, bus, launchable, write_task, round_script
):
    round_script.answer(20, HALT)
    path, task = write_task(**_routing_failed(audit_round=3))
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})

    assert [ev for ev, _ in bus] == ["task.approved", "task.held"]
    [held] = [kw for ev, kw in bus if ev == "task.held"]
    assert held["metadata"]["task_id"] == task["id"]
    assert held["metadata"]["hold_rule"] == "round_ceiling"


def test_a_retried_return_that_launches_emits_no_task_held(
    dispatcher, launches, bus, launchable, write_task
):
    path, _ = write_task(**_routing_failed())
    dispatcher.retry_routing_failed(path, dispatcher.load_yaml(path), {})

    assert len(launches) == 1
    assert not [ev for ev, _ in bus if ev == "task.held"]


def test_only_a_return_hold_emits_task_held(dispatcher, bus, tmp_path):
    path = tmp_path / "t.yaml"
    for md in (None, {"launch": "return"}, {"launch": "headless"}):
        dispatcher.approve_and_write(path, {"id": "x", "status": "submitted"}, "n", md)
    assert [ev for ev, _ in bus] == ["task.approved"] * 3
