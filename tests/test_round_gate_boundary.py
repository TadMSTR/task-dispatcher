"""round_gate.py as host-forge/scripts' security-recheck-always.yml names it.

The list puts `src/task_dispatcher/round_gate.py` on the boundary tier: a change to it gets a
security re-check before merge. Two promises keep that entry meaningful, and the list's own
import walk covers host-forge/scripts only, so they are tested here (security audit F-03 and
F-07, build-loop-autostart-followups-2026-12):

* the file is at the path the list names. Renamed, the entry would quietly cover nothing;
* it imports only the standard library, so nothing it runs lives in untiered code (`cli.py`
  or any other module of this package).

`merge_literals` (the vocabulary parity test's merge, audit F-06) is tested here too: the
parity script needs the network and can't hold a failing fixture.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# The literal path in host-forge/scripts scripts/config/security-recheck-always.yml.
LISTED = "src/task_dispatcher/round_gate.py"


def imported_roots(source: str) -> list[tuple[str, int]]:
    """(top-level module, level) for every import in `source`, nested ones included."""
    out: list[tuple[str, int]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            out += [(a.name.split(".")[0], 0) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            out.append(((node.module or "").split(".")[0], node.level))
    return out


def non_stdlib(source: str) -> list[str]:
    bad = []
    for mod, level in imported_roots(source):
        if level:
            bad.append(f"relative import (level {level}) of {mod or '.'}")
        elif mod != "__future__" and mod not in sys.stdlib_module_names:
            bad.append(mod)
    return bad


def test_round_gate_is_at_the_listed_path():
    assert (ROOT / LISTED).is_file(), (
        f"{LISTED} moved: update security-recheck-always.yml in host-forge/scripts"
    )


def test_round_gate_imports_only_the_stdlib():
    assert non_stdlib((ROOT / LISTED).read_text()) == []


@pytest.mark.parametrize(
    "src",
    [
        "from . import cli\n",
        "from .cli import _find_task_fast\n",
        "import task_dispatcher.cli\n",
        "def f():\n    import yaml\n",
        "from task_dispatcher import cli\n",
    ],
)
def test_non_stdlib_import_is_reported(src):
    assert non_stdlib(src), src


def test_stdlib_imports_pass():
    src = "from __future__ import annotations\nimport json, re\nfrom pathlib import Path\n"
    assert non_stdlib(src) == []


def test_merge_literals_refuses_a_name_both_files_define():
    sys.path.insert(0, str(ROOT / "tests"))
    try:
        import test_task_queue_vocabulary as v
    finally:
        sys.path.pop(0)
    assert v.merge_literals([("cli.py", {"A": 1}), ("round_gate.py", {"B": 2})]) == {"A": 1, "B": 2}
    with pytest.raises(ValueError, match="AUDIT_OUTCOME_SEVERITIES is defined in both"):
        v.merge_literals(
            [
                ("cli.py", {"AUDIT_OUTCOME_SEVERITIES": {"low"}}),
                ("round_gate.py", {"AUDIT_OUTCOME_SEVERITIES": {"low", "medium"}}),
            ]
        )
