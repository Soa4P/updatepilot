"""Regression tests for the v1.0.1 audit fixes.

Each test pins one finding from the security review: deleted-detection false
positive, brace-safe pin rendering, branch validation coverage, bumper path
containment, and the registry egress guard.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updatepilot.bumper import BumpError, apply_edits
from updatepilot.gh import GitError, validate_branch
from updatepilot.manifests import PinnedDependency
from updatepilot.registries import RegistryError, _get_json
from updatepilot.review import collect_file_entries


def test_real_diff_header_does_not_falsify_deletion(tmp_path: Path) -> None:
    """A REAL `gh pr diff` section always contains "\\n--- a/…" — that must not
    classify a tree-missing LIVE file as deleted (fully_read=True), or the
    not-fully-read downgrade is defeated."""
    diff = (
        "diff --git a/src/app.py b/src/app.py\n"
        "index abc..def 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    entries = collect_file_entries(["src/app.py"], tree_root=tmp_path, diff=diff, critical_paths=())
    assert entries[0].deleted is False
    assert entries[0].fully_read is False  # 树缺失 = 未完整读取 = 强制降级


def test_true_deletion_is_recognized_structurally(tmp_path: Path) -> None:
    diff = (
        "diff --git a/gone.py b/gone.py\n"
        "index abc..000\n"
        "--- a/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-body\n"
    )
    entries = collect_file_entries(["gone.py"], tree_root=tmp_path, diff=diff, critical_paths=())
    assert entries[0].deleted is True and entries[0].fully_read is True


def test_pin_render_is_brace_safe() -> None:
    """A comment containing "{docs}" must not crash str.format on the template."""
    pin = PinnedDependency(
        ecosystem="pip", name="pytest", current="9.2.0", file="requirements.txt",
        line=1, kind="pep440",
        replace_span=("pytest==9.2.0  # see {docs}", "pytest=={pin}  # see {docs}"),
    )
    assert pin.render("9.3.0") == "pytest==9.3.0  # see {docs}"


def test_validate_branch_rejects_injection_shapes() -> None:
    for hostile in (
        "-oProxyCommand=evil", "--upload-pack=evil", "a/../..b", "", "x" * 200,
        "分支名", "with space", "with;semicolon",
    ):
        with pytest.raises(GitError):
            validate_branch(hostile)
    assert validate_branch("updatepilot/pip/pytest-9.3.0") == "updatepilot/pip/pytest-9.3.0"


def test_bumper_refuses_paths_that_escape_the_repo(tmp_path: Path) -> None:
    from updatepilot.planner import PlannedPR

    (tmp_path / "requirements.txt").write_text("pytest==9.2.0\n", encoding="utf-8")
    pr = PlannedPR(ecosystem="pip", branch="b", title="t", body_lines=[], updates=[])
    pr.edits["../../outside.txt"] = {1: "pwned"}
    with pytest.raises(BumpError, match="越出仓库根"):
        apply_edits(tmp_path, pr)
    assert not (tmp_path.parent / "outside.txt").exists()


def test_registry_get_json_refuses_non_https(tmp_path: Path) -> None:
    with pytest.raises(RegistryError, match="https"):
        _get_json("http://pypi.org/pypi/x/json")
    with pytest.raises(RegistryError, match="https"):
        _get_json("file:///etc/passwd")


def test_audit_issue_discloses_partial_and_over_budget_files() -> None:
    """S-UP-11: "scanned N files" must not read as full coverage when it was not."""
    from updatepilot.audit import build_audit_issue

    body = build_audit_issue(
        "2026-12-10T00:00:00", "结论", None, [],
        scanned=160,
        truncated=["src/big.py"],
        over_budget=["src/late.py", "src/later.py"],
    )
    assert "未完整覆盖" in body
    assert "`src/big.py`" in body
    assert "`src/late.py`" in body and "`src/later.py`" in body


def test_plan_groups_only_includes_partial_when_audit_asks() -> None:
    """PR mode keeps fully-read-only; audit mode reviews capped prefixes, labelled."""
    from updatepilot.review import FileEntry, plan_groups

    partial = FileEntry(path="a.py", mode="partial", content="x", fully_read=False)
    full = FileEntry(path="b.py", mode="full", content="y", fully_read=True)

    pr_groups, pr_left = plan_groups([partial, full], max_calls=5)
    assert {e.path for group in pr_groups for e in group} == {"b.py"}
    # Ineligible entirely: PR mode's existing "unread files" disclosure covers it,
    # not the audit over-budget list.
    assert pr_left == []

    audit_groups, audit_left = plan_groups([partial, full], max_calls=5, allow_partial=True)
    assert {e.path for group in audit_groups for e in group} == {"a.py", "b.py"}
    assert audit_left == []


def test_a_diff_body_line_cannot_forge_a_deletion() -> None:
    """S-UP-10: content `++ /dev/null` renders as `+++ /dev/null` in the hunk.

    That used to make a live file look deleted (fully_read=True), skipping the
    not-fully-read downgrade when ``git archive`` omitted it via export-ignore.
    """
    from updatepilot.review import diff_says_deleted

    forged = (
        "diff --git a/live.py b/live.py\n"
        "--- a/live.py\n"
        "+++ b/live.py\n"
        "@@ -1 +1 @@\n"
        "+++ /dev/null\n"
    )
    assert diff_says_deleted(forged) is False

    real = (
        "diff --git a/gone.py b/gone.py\n"
        "deleted file mode 100644\n"
        "--- a/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-body\n"
    )
    assert diff_says_deleted(real) is True


def test_base_url_error_never_echoes_the_value() -> None:
    """S-UP-08: this message reaches the public PR comment's degraded summary."""
    from updatepilot.review import ReviewError, validate_base_url

    with pytest.raises(ReviewError) as caught:
        validate_base_url("sk-live-not-a-url")
    assert "sk-live" not in str(caught.value)
