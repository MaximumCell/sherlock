"""The server plans scans from the module registry and runs them in-process. A module whose optional
library is not installed is silently skipped, so the server must install every extra that
sherlock-core defines (this once left image metadata, phone metadata and the email sweep unscheduled)."""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _core_extras_used(pyproject: Path) -> set[str]:
    deps = tomllib.loads(pyproject.read_text())["project"]["dependencies"]
    for dep in deps:
        m = re.match(r"sherlock-core\[([^\]]*)\]", dep.replace(" ", ""))
        if m:
            return set(m.group(1).split(","))
    return set()


def test_server_installs_every_extra_of_core():
    core = tomllib.loads((ROOT / "packages/core/pyproject.toml").read_text())
    defined = set(core["project"]["optional-dependencies"])
    used = _core_extras_used(ROOT / "services/gateway/pyproject.toml")
    assert used >= defined, f"the server is missing extras: {sorted(defined - used)}"
