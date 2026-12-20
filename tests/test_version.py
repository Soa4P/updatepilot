"""``updatepilot.__version__`` must be the version pyproject.toml declares.

Releases bump only pyproject.toml; ``__version__`` is read back from the installed
distribution. CI installs fresh every run, so a mismatch here means the attribute has
stopped following the release again.

Both checks need that installed metadata. A source tree that was only unpacked — never
``pip install``-ed — reports ``0+unknown`` by design, so there is nothing to compare
and the tests skip, saying why, instead of failing. (An external audit ran the suite
from such a snapshot and got exactly these two failures.)
"""

from __future__ import annotations

import importlib
import importlib.metadata
import re
from pathlib import Path

import pytest

import updatepilot

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _installed() -> bool:
    try:
        importlib.metadata.version("updatepilot")
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


NEEDS_INSTALL = pytest.mark.skipif(
    not _installed(),
    reason="updatepilot is not installed in this environment; __version__ comes from "
    "the installed metadata — run: pip install -e .",
)


def _declared_version() -> str:
    # tomllib is 3.11+; the [project] version line is simple enough for a regex on 3.10.
    text = PYPROJECT.read_text(encoding="utf-8")
    match = re.search(r'(?m)^version = "([^"]+)"\s*$', text)
    assert match, "pyproject.toml has no top-level version line"
    return match.group(1)


@NEEDS_INSTALL
def test_version_matches_pyproject() -> None:
    assert updatepilot.__version__ == _declared_version()


@NEEDS_INSTALL
def test_uninstalled_source_tree_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source tree that was never installed reports ``0+unknown`` instead of
    failing at import time."""

    def _missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", _missing)
    try:
        importlib.reload(updatepilot)
        assert updatepilot.__version__ == "0+unknown"
    finally:
        monkeypatch.undo()
        importlib.reload(updatepilot)
    assert updatepilot.__version__ == _declared_version()
