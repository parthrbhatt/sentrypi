"""Checks the workspace layout rules in AGENTS.md.

Each folder under src/ is its own project. A project's code imports only the standard
library, its own package and the packages its pyproject.toml declares, so the decision
engine, the enforcers and the jobs can never import each other.
"""

import ast
import importlib.metadata
import re
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
MEMBERS = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]["members"]
MODULE_TO_DISTS = importlib.metadata.packages_distributions()


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


@pytest.mark.parametrize("member", MEMBERS)
def test_project_imports_only_what_it_declares(member):
    project = ROOT / member
    meta = tomllib.loads((project / "pyproject.toml").read_text())
    own = meta["tool"]["setuptools"]["packages"][0]
    declared = {_norm(re.split(r"[<>=!~;\[ ]", d, maxsplit=1)[0]) for d in meta["project"]["dependencies"]}
    for path in project.glob("*.py"):
        for module in _imports(path) - {own} - sys.stdlib_module_names:
            # Editable workspace packages may be missing from the map; their names match.
            dists = {_norm(d) for d in MODULE_TO_DISTS.get(module, [])} or {_norm(module)}
            assert dists & declared, f"{path.relative_to(ROOT)} imports {module}, which {member} doesn't declare"


@pytest.mark.parametrize("member", MEMBERS)
def test_project_installs_its_folder_as_one_package(member):
    # The code sits directly in the project folder; setuptools installs only those .py
    # files under the package name, so tests/ and pyproject.toml never get installed.
    setuptools = tomllib.loads((ROOT / member / "pyproject.toml").read_text())["tool"]["setuptools"]
    (package,) = setuptools["packages"]
    assert package.startswith("sentrypi_")
    assert setuptools["package-dir"] == {package: "."}
    assert setuptools["include-package-data"] is False
    assert (ROOT / member / "__init__.py").is_file()
    # Ignores leftover cache folders from before the layout changed.
    assert not list((ROOT / member / package).glob("**/*.py"))


def test_engine_and_enforcers_never_import_each_other():
    engine = {m for p in (ROOT / "src/decision-engine").rglob("*.py") for m in _imports(p)}
    enforcers = {m for p in (ROOT / "src/enforcers").rglob("*.py") for m in _imports(p)}
    assert not any(m.startswith("sentrypi_squid") or m.startswith("sentrypi_hagezi") for m in engine)
    assert "sentrypi_decision_engine" not in enforcers
