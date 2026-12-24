"""Tests for process_routing_failed — the retry pass.

This function existed entirely untested, and it is the one that re-dispatches work that has
already failed once. Its whole reason for being separate from process_submitted is that it
must NOT re-run the approval pipeline: a task parked here normally passed it already, and
resetting it to "submitted" fired a spurious tasks.approved event on every retry
(TQMCP-1/MDISP-1). A task that raised before its approval decision ran is quarantined in
dead-letters/ instead of parked here (OV-24, OV-33).

The property that matters most here is that the retry pass is not a way around the
vocabulary guards. A task with an unknown workflow_mode that was refused on the first tick
comes back five minutes later; if this pass lacked the guard it would fall through the
`== "auto"` test into operator-pickup and quietly reach the state the guard exists to
refuse. A guard only on the first pass is not a guard, so both guards are asserted here
against the retry entry point specifically.

`== "auto"`, not `!= "semi-auto"`, is asserted directly. That rewrite reads like a tidy-up
and is the one edit that would silently auto-launch `manual-then-auto` — destroying the
only property that mode has.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

# Capability-DISTINCT on purpose. An earlier version gave all three agents the same
# capability list, which made every find_agent() call return the first key in the dict —
# so a test asserting that a `docs` task routes to the writer was really asserting dict
# ordering, and passed for a reason that had nothing to do with routing.
MANIFESTS = {
    "developer": {"max_auto_risk": "high", "capabilities": ["build", "fix"]},
    "security": {"max_auto_risk": "high", "capabilities": ["audit"]},
    "writer": {"max_auto_risk": "high", "capabilities": ["docs"]},
}


@pytest.fixture
def creds(dispatcher, monkeypatch):
    monkeypatch.setattr(dispatcher, "load_agent_env", lambda a: {"SCOPED_MCP_BEARER_TOKEN": "t"})
    monkeypatch.setattr(dispatcher, "anthropic_creds_usable", lambda env: True)
    monkeypatch.setattr(dispatcher, "alert_auth_blocked", lambda *a, **k: None)


def _rf(**kw):
    """Defaults for a task sitting in routing-failed and due for a retry."""
    base = {
        "status": "routing-failed",
        "retry_policy": {"retry_count": 1, "max_retries": 3, "next_retry_at": None},
    }
    base.update(kw)
    return base


# --- Eligibility and selection -----------------------------------------------------


def test_a_task_not_yet_due_is_left_alone(dispatcher, write_task, launches):
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    path, _ = write_task(**_rf(retry_policy={"retry_count": 1, "next_retry_at": future}))

    dispatcher.process_routing_failed(MANIFESTS)

    assert dispatcher.load_yaml(path)["status"] == "routing-failed"
    assert launches == []


@pytest.mark.parametrize("status", ["submitted", "approved", "in-progress", "completed"])
def test_only_routing_failed_tasks_are_considered(dispatcher, write_task, launches, status):
    path, _ = write_task(status=status, workflow_mode="auto")

    dispatcher.process_routing_failed(MANIFESTS)

    assert dispatcher.load_yaml(path)["status"] == status
    assert launches == []


def test_dotfiles_and_unparseable_files_are_skipped(dispatcher, queue, write_task):
    (queue / ".hidden.yml").write_text("status: routing-failed")
    (queue / "broken.yml").write_text("{{{ not yaml")
    path, _ = write_task(**_rf())

    dispatcher.process_routing_failed(MANIFESTS)  # must not raise

    assert dispatcher.load_yaml(path)["status"] == "approved"


# --- The vocabulary guards must apply on the retry pass too ------------------------


def test_an_unknown_task_type_is_refused_on_retry(dispatcher, write_task, launches):
    path, _ = write_task(**_rf(task_type="nonsense"))

    dispatcher.process_routing_failed(MANIFESTS)

    on_disk = dispatcher.load_yaml(path)
    assert on_disk["status"] in ("routing-failed", "failed")
    assert "not in" in on_disk["retry_policy"]["last_failure_reason"]
    assert launches == []


def test_an_unknown_workflow_mode_is_refused_on_retry(dispatcher, write_task, launches):
    """The guard-evasion case. Without this, the mode falls through to operator-pickup."""
    path, _ = write_task(**_rf(workflow_mode="turbo"))

    dispatcher.process_routing_failed(MANIFESTS)

    on_disk = dispatcher.load_yaml(path)
    assert on_disk["status"] != "approved", "an unknown mode must not reach approved"
    assert "workflow_mode" in on_disk["retry_policy"]["last_failure_reason"]
    assert launches == []


def test_workflow_is_accepted_even_though_it_is_not_in_the_mcp_vocabulary(
    dispatcher, write_task, monkeypatch
):
    """DISPATCHER_ONLY_TASK_TYPES. Temporal tasks are written to the queue directly by
    temporal-workflow-start.sh, bypassing submit_task, so the unknown-type guard would
    dead-letter every one of them."""
    monkeypatch.setattr(dispatcher, "launch_temporal_workflow", lambda p, t: True)
    path, _ = write_task(
        **_rf(
            task_type="workflow", payload={"plan_name": "p", "workflow_type": "BuildPlanWorkflow"}
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    assert dispatcher.load_yaml(path)["status"] == "in-progress"


# --- Self-terminal types -----------------------------------------------------------


def test_a_notify_task_is_closed_not_launched(dispatcher, write_task, launches):
    """vikunja#507. `notify` carries a result, not work — launching a session to read a
    notification is the entire thing that ticket is about."""
    path, _ = write_task(**_rf(task_type="notify", payload={"description": "all done"}))

    dispatcher.process_routing_failed(MANIFESTS)

    on_disk = dispatcher.load_yaml(path)
    assert on_disk["status"] == "completed"
    assert on_disk["result"]["output"] == "all done"
    assert "dispatcher (notify)" in on_disk["result"]["completed_by"]
    assert launches == []


# --- Re-routing --------------------------------------------------------------------


def test_auto_routing_resolves_a_target_and_records_it(dispatcher, write_task):
    path, _ = write_task(**_rf(target_agent="auto", task_type="docs"))

    dispatcher.process_routing_failed(MANIFESTS)

    on_disk = dispatcher.load_yaml(path)
    assert on_disk["target_agent"] == "writer"
    assert on_disk["status"] == "approved"


def test_an_unroutable_task_fails_routing_again(dispatcher, write_task):
    path, _ = write_task(**_rf(target_agent="auto", task_type="deploy"))

    dispatcher.process_routing_failed(MANIFESTS)

    on_disk = dispatcher.load_yaml(path)
    assert on_disk["status"] == "routing-failed"
    assert "routing-failed retry" in on_disk["retry_policy"]["last_failure_reason"]
    assert on_disk["retry_policy"]["retry_count"] == 2


def test_a_retry_that_exhausts_the_budget_dead_letters(dispatcher, queue, write_task):
    path, _ = write_task(
        **_rf(target_agent="auto", task_type="deploy", retry_policy={"retry_count": 3})
    )

    dispatcher.process_routing_failed(MANIFESTS)

    assert not path.exists()
    assert (queue / "dead-letters" / path.name).is_file()


# --- Dispatch: auto vs operator pickup ---------------------------------------------


def test_auto_mode_launches_headlessly(dispatcher, write_task, monkeypatch):
    launched: list[dict] = []
    monkeypatch.setattr(
        dispatcher, "launch_agent_headless", lambda t, *a, **k: launched.append(t) or True
    )
    path, _ = write_task(**_rf(workflow_mode="auto"))

    dispatcher.process_routing_failed(MANIFESTS)

    assert len(launched) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


@pytest.mark.parametrize("mode", ["semi-auto", "manual-then-auto"])
def test_every_mode_that_is_not_literally_auto_falls_to_operator_pickup(
    dispatcher, write_task, monkeypatch, notifications, mode
):
    """`== "auto"` is load-bearing. Rewriting it as `!= "semi-auto"` reads like a tidy-up
    and would silently auto-launch manual-then-auto, whose only property is that its own
    leg waits for an operator."""
    monkeypatch.setattr(
        dispatcher,
        "launch_agent_headless",
        lambda t, *a, **k: pytest.fail(f"{mode} must not launch"),
    )
    path, _ = write_task(**_rf(workflow_mode=mode))

    dispatcher.process_routing_failed(MANIFESTS)

    assert dispatcher.load_yaml(path)["status"] == "approved"
    assert [r for r, _, _ in notifications] == ["developer"]


def test_the_operator_notification_carries_the_task_id(dispatcher, write_task, notifications):
    """Without the id the message is not actionable — it is what the operator resumes on."""
    _path, task = write_task(**_rf())

    dispatcher.process_routing_failed(MANIFESTS)

    assert task["id"] in notifications[0][2]


def test_the_retry_records_why_it_transitioned(dispatcher, write_task):
    path, _ = write_task(**_rf())

    dispatcher.process_routing_failed(MANIFESTS)

    assert dispatcher.load_yaml(path)["history"][-1]["note"] == (
        "Routing retry succeeded; launch: operator-pickup"
    )


# --- The audit branch on the retry path --------------------------------------------


def test_an_audit_retry_launches_and_is_approved(
    dispatcher, write_task, audit_root, creds, launches
):
    build = audit_root / "retried-build"
    build.mkdir()
    (build / "request.md").write_text("x")
    path, _ = write_task(
        **_rf(
            task_type="audit",
            target_agent="security",
            payload={"request": str(build / "request.md")},
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    assert len(launches) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_an_audit_retry_with_a_bad_request_path_does_not_reach_approved(
    dispatcher, write_task, audit_root, creds, launches
):
    """The guard must gate the write, not merely precede it. Returning False and falling
    through would mark a task approved for a session that never started."""
    path, _ = write_task(
        **_rf(
            task_type="audit",
            target_agent="security",
            payload={"request": f"{audit_root}/../escape/request.md"},
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    assert launches == []
    assert dispatcher.load_yaml(path)["status"] != "approved"


def test_the_audit_retry_prompt_carries_the_task_id(
    dispatcher, write_task, audit_root, creds, launches
):
    """This is the drift the extraction closed — the retry path passed no task id at all,
    leaving the security agent no way to identify which queue entry to claim and close."""
    build = audit_root / "id-check"
    build.mkdir()
    (build / "request.md").write_text("x")
    _path, task = write_task(
        **_rf(
            task_type="audit",
            target_agent="security",
            payload={"request": str(build / "request.md")},
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    assert f"Task ID: {task['id']}" in launches[0]["argv"][-1]


def test_refused_auto_retry_is_not_approved_over_its_refusal(dispatcher, write_task):
    """launch_agent_headless records a refusal on the task's own file; the retry must not
    then approve it, which would leave it `approved` with no session."""
    path, _ = write_task(**_rf(workflow_mode="auto"))  # `isolate` leaves no bearer token

    dispatcher.process_routing_failed(MANIFESTS)

    data = dispatcher.load_yaml(path)
    assert data["status"] == "routing-failed"
    assert sorted(p.name for p in dispatcher.TASK_QUEUE_DIR.glob("*.yml")) == [path.name]


# --- The approval decision on the retry path (2967eff5d7e04299) ------------------------
#
# process_submitted parks a `target_agent: auto` task find_agent can't resolve BEFORE its
# approval decision runs. When the retry resolves it, the same decision has to run before
# anything is approved or launched, or `requires_approval` and the risk ladder are skipped
# for exactly the tasks that were unroutable on submission.

# The target's ceiling is low, so a high-risk task needs the operator under the fallback.
LOW_CEILING = {
    "developer": {"max_auto_risk": "low", "capabilities": ["build", "fix"]},
    "security": {"max_auto_risk": "low", "capabilities": ["audit"]},
    "writer": {"max_auto_risk": "low", "capabilities": ["docs"]},
}


def _assert_sent_for_approval(dispatcher, path, launches, notifications):
    on_disk = dispatcher.load_yaml(path)
    assert on_disk["status"] == "pending-approval"
    assert on_disk["target_agent"] == "developer"
    assert launches == []
    assert [room for room, _, _ in notifications] == ["approvals"]


def test_a_requires_approval_task_routed_on_retry_goes_to_the_operator(
    dispatcher, write_task, launchable, launches, notifications
):
    path, _ = write_task(
        **_rf(target_agent="auto", task_type="build", workflow_mode="auto", requires_approval=True)
    )

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_sent_for_approval(dispatcher, path, launches, notifications)


@pytest.mark.parametrize("mode", ["auto", "semi-auto"])
def test_a_high_risk_task_routed_on_retry_goes_to_the_operator(
    dispatcher, write_task, launchable, launches, notifications, mode
):
    path, _ = write_task(
        **_rf(
            target_agent="auto",
            task_type="build",
            workflow_mode=mode,
            risk_level="high",
            requires_approval=None,
        )
    )

    dispatcher.process_routing_failed(LOW_CEILING)

    _assert_sent_for_approval(dispatcher, path, launches, notifications)


def test_a_source_on_the_needs_approval_list_goes_to_the_operator_on_retry(
    dispatcher, write_task, launchable, launches, notifications
):
    manifests = {
        **MANIFESTS,
        "developer": {
            **MANIFESTS["developer"],
            "interaction_permissions": {"needs_approval": ["research"]},
        },
    }
    path, _ = write_task(
        **_rf(target_agent="auto", task_type="build", workflow_mode="auto", requires_approval=None)
    )

    dispatcher.process_routing_failed(manifests)

    _assert_sent_for_approval(dispatcher, path, launches, notifications)


def test_the_approval_decision_also_gates_an_audit_routed_on_retry(
    dispatcher, write_task, audit_root, creds, launches, notifications
):
    """The audit branch runs ahead of the generic one, so it needs the same decision."""
    build = audit_root / "gated-build"
    build.mkdir()
    (build / "request.md").write_text("x")
    path, _ = write_task(
        **_rf(
            target_agent="auto",
            task_type="audit",
            requires_approval=True,
            payload={"request": str(build / "request.md")},
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    on_disk = dispatcher.load_yaml(path)
    assert on_disk["status"] == "pending-approval"
    assert launches == []
    assert [room for room, _, _ in notifications] == ["approvals"]


def test_the_approval_decision_also_gates_a_return_routed_on_retry(
    dispatcher, write_task, launchable, launches, notifications
):
    """A security return outranks workflow_mode, but not the approval decision."""
    path, _ = write_task(
        **_rf(
            target_agent="auto",
            task_type="build",
            source_agent="security",
            requires_approval=True,
            build_name="b-1",
            audit_round=1,
            audit_outcome={"finding_count": 1, "severity_max": "low", "operator_hold": None},
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_sent_for_approval(dispatcher, path, launches, notifications)


def test_the_approval_decision_also_gates_a_crossagent_task_routed_on_retry(
    dispatcher, write_task, launchable, launches, notifications
):
    """A crossagent task outranks workflow_mode, but not the approval decision either."""
    path, _ = write_task(
        **_rf(
            target_agent="auto",
            task_type="fix",
            source_agent="sysadmin",
            requires_approval=True,
            build_name="b-1",
        )
    )

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_sent_for_approval(dispatcher, path, launches, notifications)


def test_an_explicit_no_approval_task_routed_on_retry_still_launches(
    dispatcher, write_task, launchable, launches
):
    """Control: the decision says no, so the retry launches as it always has."""
    path, _ = write_task(
        **_rf(
            target_agent="auto",
            task_type="build",
            workflow_mode="auto",
            risk_level="high",
            requires_approval=False,
        )
    )

    dispatcher.process_routing_failed(LOW_CEILING)

    assert len(launches) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_a_low_risk_task_routed_on_retry_still_goes_to_pickup(
    dispatcher, write_task, launches, notifications
):
    """Control: the fallback says no for a low-risk task, so it goes to operator pickup."""
    path, _ = write_task(
        **_rf(target_agent="auto", task_type="build", risk_level="low", requires_approval=None)
    )

    dispatcher.process_routing_failed(LOW_CEILING)

    assert launches == []
    assert dispatcher.load_yaml(path)["status"] == "approved"
    assert [room for room, _, _ in notifications] == ["developer"]


# An unrecognised level ranked as `low` (`RISK_ORDER.get(level, 0)`), so it passed the
# ceiling. Both passes read approval_decision(), so both are driven here.
@pytest.mark.parametrize("entry", ["submitted", "retry"])
@pytest.mark.parametrize(
    ("risk", "ceiling"), [("critical", "high"), ("low", "meduim")], ids=["risk", "ceiling"]
)
def test_an_unrecognised_level_goes_to_the_operator(
    dispatcher, write_task, launchable, launches, notifications, entry, risk, ceiling
):
    manifests = {"developer": {"max_auto_risk": ceiling, "capabilities": ["build", "fix"]}}
    fields = {
        "target_agent": "auto",
        "task_type": "build",
        "workflow_mode": "auto",
        "risk_level": risk,
        "requires_approval": None,
    }
    if entry == "retry":
        path, _ = write_task(**_rf(**fields))
        dispatcher.process_routing_failed(manifests)
    else:
        path, _ = write_task(status="submitted", **fields)
        dispatcher.process_submitted(manifests)

    _assert_sent_for_approval(dispatcher, path, launches, notifications)
    assert "fail closed" in dispatcher.load_yaml(path)["history"][-1]["note"]


# --- The launch gate on the generic retry (05c5794f5143fc3f) ---------------------------
#
# process_submitted holds a launch for an auth outage or a full slot, and so do the return,
# crossagent and fixcheck retries. The generic auto retry has to as well: without the gate
# an outage spends one retry per tick until the task is dead-lettered, and a full cap is
# simply ignored. A held task spends no retry and stays routing-failed; is_eligible() keeps
# a past next_retry_at eligible, so the next tick picks it up again.


def _assert_held(dispatcher, path, launches):
    on_disk = dispatcher.load_yaml(path)
    assert launches == []
    assert on_disk["status"] == "routing-failed"
    assert on_disk["retry_policy"]["retry_count"] == 1


def test_an_auth_outage_holds_the_generic_retry(
    dispatcher, write_task, launchable, launches, live_pids
):
    dispatcher.AUTH_ALERT_STAMP.write_text(dispatcher.now_iso())
    path, _ = write_task(**_rf(workflow_mode="auto"))

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_held(dispatcher, path, launches)


@pytest.mark.parametrize("cap", ["global", "per-agent"])
def test_a_full_cap_holds_the_generic_retry(
    dispatcher, write_task, launchable, launches, live_pids, monkeypatch, cap
):
    if cap == "global":
        monkeypatch.setattr(dispatcher, "MAX_CONCURRENT_RUNS", 1)
        monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 0)
        agent = "writer"
    else:
        monkeypatch.setattr(dispatcher, "MAX_CONCURRENT_RUNS", 8)
        monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
        agent = "developer"
    dispatcher.atomic_write_json(
        dispatcher.LAUNCH_DIR / f"{agent}-11.json",
        {
            "run_id": "run-11",
            "task_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "agent": agent,
            "started": dispatcher.now_iso(),
            "pid": 11,
            "pid_start_ticks": 1,
            "ended": None,
        },
    )
    live_pids.add(11)
    path, _ = write_task(**_rf(workflow_mode="auto"))

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_held(dispatcher, path, launches)

    # The slot frees: the next tick launches and approves it.
    live_pids.discard(11)
    dispatcher.process_routing_failed(MANIFESTS)
    assert len(launches) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


def _audit_rf(audit_root, name):
    build = audit_root / name
    build.mkdir()
    (build / "request.md").write_text("x")
    return _rf(
        task_type="audit",
        target_agent="security",
        payload={"request": str(build / "request.md")},
    )


def test_an_auth_outage_holds_the_audit_retry(
    dispatcher, write_task, audit_root, creds, launches, live_pids
):
    dispatcher.AUTH_ALERT_STAMP.write_text(dispatcher.now_iso())
    path, _ = write_task(**_audit_rf(audit_root, "held-audit"))

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_held(dispatcher, path, launches)


@pytest.mark.parametrize("cap", ["global", "per-agent"])
def test_a_full_cap_holds_the_audit_retry(
    dispatcher, write_task, audit_root, creds, launches, live_pids, monkeypatch, cap
):
    if cap == "global":
        monkeypatch.setattr(dispatcher, "MAX_CONCURRENT_RUNS", 1)
        monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 0)
        agent = "writer"
    else:
        monkeypatch.setattr(dispatcher, "MAX_CONCURRENT_RUNS", 8)
        monkeypatch.setattr(dispatcher, "MAX_RUNS_PER_AGENT", 1)
        agent = "security"
    dispatcher.atomic_write_json(
        dispatcher.LAUNCH_DIR / f"{agent}-11.json",
        {
            "run_id": "run-11",
            "task_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "agent": agent,
            "started": dispatcher.now_iso(),
            "pid": 11,
            "pid_start_ticks": 1,
            "ended": None,
        },
    )
    live_pids.add(11)
    path, _ = write_task(**_audit_rf(audit_root, f"capped-audit-{cap}"))

    dispatcher.process_routing_failed(MANIFESTS)

    _assert_held(dispatcher, path, launches)

    # The slot frees: the next tick launches and approves it.
    live_pids.discard(11)
    dispatcher.process_routing_failed(MANIFESTS)
    assert len(launches) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_a_cleared_outage_lets_the_held_retry_launch(
    dispatcher, write_task, launchable, launches, live_pids
):
    dispatcher.AUTH_ALERT_STAMP.write_text(dispatcher.now_iso())
    path, _ = write_task(**_rf(workflow_mode="auto"))
    dispatcher.process_routing_failed(MANIFESTS)
    _assert_held(dispatcher, path, launches)

    dispatcher.AUTH_ALERT_STAMP.unlink()
    dispatcher.process_routing_failed(MANIFESTS)

    assert len(launches) == 1
    assert dispatcher.load_yaml(path)["status"] == "approved"


def test_operator_pickup_is_not_held_by_an_outage(dispatcher, write_task, launches, notifications):
    """Pickup launches nothing, so neither gate applies to it."""
    dispatcher.AUTH_ALERT_STAMP.write_text(dispatcher.now_iso())
    path, _ = write_task(**_rf(workflow_mode="semi-auto"))

    dispatcher.process_routing_failed(MANIFESTS)

    assert dispatcher.load_yaml(path)["status"] == "approved"
    assert [room for room, _, _ in notifications] == ["developer"]
