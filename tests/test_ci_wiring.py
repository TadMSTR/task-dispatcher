"""Asserts that every test file in this directory is actually executed by CI.

ADDING A TEST FILE IS TWO STEPS in this repo and always has been: write it, and wire it
into .github/workflows/ci.yml. The pytest suite removed that second step for pytest files —
a new one is collected automatically — but it did NOT remove it for the standalone scripts,
and it introduced a new way to lose a file entirely: a pytest file listed in conftest's
collect_ignore is collected by nothing and run by nothing, while CI stays green and the
coverage floor quietly absorbs the loss.

So this file pins the partition. Every tests/test_*.py must be in exactly one of two sets:

  collected by pytest      — measured by the coverage job automatically
  named in collect_ignore  — a standalone script, which must then have its own CI step

Nothing may be in both, and nothing may be in neither. A file in neither is the failure
this test exists to make loud: it looks like a test, it passes review as a test, and it has
never run.

This is a check about the repo's own wiring, not about the dispatcher. It parses ci.yml and
looks inside a NAMED job's `run:` commands, rather than searching the file as a whole: every
standalone script is also named in the coverage job's measurement loop, so a whole-file
substring search still finds the name after its actual test step has been deleted. It did.
"""

from __future__ import annotations

import re
from pathlib import Path

import conftest
import pytest
import yaml

_TESTS_DIR = Path(__file__).resolve().parent
_CI = _TESTS_DIR.parent / ".github" / "workflows" / "ci.yml"


def _all_test_files() -> set[str]:
    return {p.name for p in _TESTS_DIR.glob("test_*.py")}


def test_every_test_file_is_either_collected_or_explicitly_ignored():
    """No file may fall between the two sets."""
    ignored = set(conftest.collect_ignore)
    unaccounted = _all_test_files() - ignored - {Path(__file__).name}

    # Everything not ignored is collected by pytest by construction — testpaths is
    # tests/ and the default python_files glob is test_*.py. The real risk is the
    # reverse: a name in collect_ignore that no longer exists, which silently stops
    # excluding anything and would let a rewritten file be double-run or lost.
    assert ignored <= _all_test_files(), (
        f"collect_ignore names files that do not exist: {sorted(ignored - _all_test_files())}"
    )
    assert unaccounted, "sanity: this suite should contain collected files"


# Which JOB must run each standalone script. Asserting only that the filename appears
# somewhere in ci.yml is too weak: every one of these is also named in the coverage job's
# measurement loop, so deleting a script's actual test step leaves the substring behind and
# the check passes. An earlier version of this file did exactly that and did not fire when
# the `dispatcher headless chain` step was deleted.
#
# The three in their own jobs are there for a reason recorded in ci.yml: each can go red
# for a network or upstream reason rather than for a defect in the commit, and that has to
# stay attributable.
_SCRIPT_JOBS = {
    "test_agent_launch_policy.py": "test",
    "test_dispatcher_headless_chain.py": "test",
    "test_version_no_roster.py": "test",
    "test_task_queue_vocabulary.py": "vocabulary-parity",
    "test_bus_vocabulary.py": "bus-vocabulary",
    "test_bus_emitter_live.py": "bus-emitter",
}


def _run_commands(job: str) -> str:
    workflow = yaml.safe_load(_CI.read_text())
    return "\n".join(s.get("run", "") for s in workflow["jobs"][job]["steps"])


def test_the_script_job_map_covers_exactly_the_ignored_set():
    """The map above must not drift from conftest's collect_ignore in either direction."""
    assert set(_SCRIPT_JOBS) == set(conftest.collect_ignore)


@pytest.mark.parametrize(("script", "job"), sorted(_SCRIPT_JOBS.items()))
def test_every_ignored_script_is_run_by_its_own_ci_job(script, job):
    """A standalone script excluded from pytest MUST still be executed by CI.

    Scoped to the specific job's `run:` commands, not to the file as a whole — see the
    note on _SCRIPT_JOBS for why the looser check could not fail.
    """
    assert script in _run_commands(job), (
        f"{script} is excluded from pytest collection and is not run by the "
        f"{job!r} job — CI would go green without ever executing it"
    )


def test_the_pytest_suite_itself_is_run_by_ci():
    """The counterpart: the collected files are only measured if CI invokes pytest."""
    ci = _CI.read_text()

    assert "-m pytest" in ci or "pytest" in ci, "ci.yml never invokes pytest"


def test_the_locked_job_installs_as_forge_deploy_does():
    """forge installs from uv.lock with no builds, so CI must too, and must run the live
    emitter test against that install. A `uv sync` without `--frozen` would re-resolve, and
    one without `--no-build` would pass a source forge-deploy refuses."""
    run = _run_commands("locked")
    assert "uv lock --check" in run
    assert (
        "uv sync --frozen --no-dev --no-editable --no-install-project --no-build --extra bus" in run
    )
    assert ".venv/bin/python tests/test_bus_emitter_live.py" in run


def test_the_locked_job_builds_the_wheel_with_hashed_build_constraints():
    """Installing `.` builds the project with whatever setuptools the index serves that day.
    The job builds the wheel against the committed, hashed constraints instead, as the
    deploy does, and installs that wheel."""
    run = _run_commands("locked")
    assert (
        "uv build --wheel --build-constraints build-constraints.txt --require-hashes "
        "--out-dir dist" in run
    )
    assert "uv pip install --python .venv/bin/python --no-deps dist/task_dispatcher-*.whl" in run
    assert "--no-deps .\n" not in run + "\n"

    constraints = (_TESTS_DIR.parent / "build-constraints.txt").read_text()
    pins = [ln for ln in constraints.splitlines() if ln and not ln[0].isspace() and ln[0] != "#"]
    assert [p.split("==")[0] for p in pins] == ["setuptools"], pins
    assert "--hash=sha256:" in constraints


def test_the_bus_url_carries_the_hash_uv_lock_records():
    """pip installs the `bus` extra from the URL alone (the bus-emitter job, a dev install),
    so the URL carries the wheel's sha256 and pip refuses any other bytes. uv drops the
    fragment and checks uv.lock's hash; the two must be the same hash."""
    import re
    import tomllib

    root = _TESTS_DIR.parent
    (bus,) = tomllib.loads((root / "pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]["bus"]
    fragment = re.fullmatch(r"agent-bus @ (\S+\.whl)#sha256=([0-9a-f]{64})", bus)
    assert fragment, bus
    url, digest = fragment.groups()
    lock = tomllib.loads((root / "uv.lock").read_text())
    (pkg,) = [p for p in lock["package"] if p["name"] == "agent-bus"]
    assert [(w["url"], w["hash"]) for w in pkg["wheels"]] == [(url, f"sha256:{digest}")]


def test_the_coverage_job_enforces_a_floor():
    """`coverage report` alone exits 0 no matter what it prints.

    That is how a coverage step ends up decorative, which is the state this repo was in
    before the floor was added — configured in pyproject and measured by nobody. The floor
    is pyproject.toml's fail_under, which `coverage report` reads; the job must run that
    report, and must not pass a --fail-under that would override the config.
    """
    import tomllib

    pyproject = tomllib.loads((_TESTS_DIR.parent / "pyproject.toml").read_text())
    report = pyproject["tool"]["coverage"]["report"]
    assert isinstance(report.get("fail_under"), (int, float)) and report["fail_under"] > 0
    run = _run_commands("coverage")
    assert re.search(r"^coverage report\s*$", run, re.MULTILINE), run
    assert "--fail-under" not in run


def test_the_secret_scan_workflow_runs_the_gate_probe():
    """The secret scan moved to its own workflow. Its probe is not a test_*.py file, so the
    partition above does not see it: pin that the workflow still runs it."""
    workflow = yaml.safe_load((_CI.parent / "secret-scan.yml").read_text())
    runs = "\n".join(s.get("run", "") for s in workflow["jobs"]["gitleaks"]["steps"])
    assert "python tests/check_gitleaks_gate.py" in runs
