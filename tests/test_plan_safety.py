"""U-01/U-02/U-03 regression tests: stale plans, transactional edits, exit codes."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updatepilot import cli
from updatepilot.bumper import BumpError, PlanStaleError, apply_edits
from updatepilot.config import BotConfig, EcosystemConfig, ReviewConfig
from updatepilot.gh import GitError
from updatepilot.planner import PlannedPR, ScanReport, plan_scan


def _config(manifests: list[str] | None = None) -> BotConfig:
    return BotConfig(
        ecosystems={
            "pip": EcosystemConfig(
                manifests=manifests or ["requirements.txt"],
                group_minor_patch=True,
            )
        },
        review=ReviewConfig(),
        max_prs_per_run=5,
    )


def _lookup(*pairs: tuple[str, str | None]) -> dict[str, str | None]:
    return {f"pip:{name}": version for name, version in pairs}


def _plan_one(repo: Path, name: str = "first") -> PlannedPR:
    report = plan_scan(repo, _config(), _lookup((name, "1.1.0")))
    assert len(report.planned) == 1
    return report.planned[0]


def test_plan_carries_scan_commit_original_lines_and_file_digest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("first==1.0.0\nother==1.0.0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "requirements.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True,
        capture_output=True, text=True,
    ).stdout.strip()

    pr = _plan_one(repo)

    assert pr.scan_commit == head
    assert pr.original_lines["requirements.txt"][1] == "first==1.0.0"
    expected = hashlib.sha256((repo / "requirements.txt").read_bytes()).hexdigest()
    assert pr.file_digests["requirements.txt"] == expected


def _git(where: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=where,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=False,
    )
    return result.stdout.strip()


def _repo_under_eol_policy(root: Path, *, autocrlf: str, newline: str) -> None:
    """One committed manifest written with ``newline``, under one EOL policy.

    This is the shape the audit reproduced: the scanning tree holds the bytes that
    were written to it, while a worktree added later holds what ``git checkout``
    produces under ``core.autocrlf`` for the same commit.
    """
    root.mkdir()
    (root / "requirements.txt").write_bytes(
        f"first==1.0.0{newline}other==1.0.0{newline}".encode()
    )
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "core.autocrlf", autocrlf)
    _git(root, "add", "requirements.txt")
    _git(root, "commit", "-q", "-m", "init")


def test_plan_also_records_the_digest_with_line_endings_folded(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_bytes(b"first==1.0.0\r\nother==1.0.0\r\n")
    pr = _plan_one(tmp_path)

    # The raw-byte digest stays the primary identity; the folded one is what lets
    # the bumper tell git's line-ending conversion apart from an edit.
    assert pr.file_digests["requirements.txt"] == hashlib.sha256(
        b"first==1.0.0\r\nother==1.0.0\r\n"
    ).hexdigest()
    assert pr.file_digests_folded["requirements.txt"] == hashlib.sha256(
        b"first==1.0.0\nother==1.0.0\n"
    ).hexdigest()


@pytest.mark.parametrize(
    ("autocrlf", "newline"),
    [("true", "\n"), ("true", "\r\n"), ("false", "\n"), ("false", "\r\n")],
)
def test_a_fresh_worktree_with_other_line_endings_is_not_a_stale_plan(
    tmp_path: Path, autocrlf: str, newline: str
) -> None:
    repo = tmp_path / "repo"
    _repo_under_eol_policy(repo, autocrlf=autocrlf, newline=newline)
    pr = _plan_one(repo)

    # The scan happens in the first tree; the edit happens in a worktree of the
    # same commit, which is what the CLI does for every PR.
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")
    assert _git(worktree, "rev-parse", "HEAD") == pr.scan_commit
    checked_out = (worktree / "requirements.txt").read_bytes()
    ending = b"\r\n" if b"\r\n" in checked_out else b"\n"

    assert apply_edits(worktree, pr) == ["requirements.txt"]

    # The edit lands, and keeps the line endings this tree was checked out with.
    written = (worktree / "requirements.txt").read_bytes()
    assert written == b"first==1.1.0" + ending + b"other==1.0.0" + ending


def test_other_line_endings_do_not_hide_a_real_edit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _repo_under_eol_policy(repo, autocrlf="true", newline="\n")
    pr = _plan_one(repo)
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")

    # The endings differ from the scan *and* someone bumped another pin here.
    edited = b"first==1.0.0\r\nother==2.0.0\r\n"
    (worktree / "requirements.txt").write_bytes(edited)

    with pytest.raises(PlanStaleError):
        apply_edits(worktree, pr)
    assert (worktree / "requirements.txt").read_bytes() == edited


def test_stale_plan_does_not_touch_an_unrelated_dependency(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("first==1.0.0\n", encoding="utf-8")
    pr = _plan_one(tmp_path)

    # The file was replaced by an unrelated pin before the plan applied.
    (tmp_path / "requirements.txt").write_text("other==1.0.0\n", encoding="utf-8")

    with pytest.raises(PlanStaleError, match=r"摘要|原行|重新扫描"):
        apply_edits(tmp_path, pr)
    assert (tmp_path / "requirements.txt").read_text(encoding="utf-8") == "other==1.0.0\n"


def test_changed_unrelated_line_invalidates_the_whole_plan(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "first==1.0.0\nother==1.0.0\n", encoding="utf-8"
    )
    pr = _plan_one(tmp_path)
    (tmp_path / "requirements.txt").write_text(
        "first==1.0.0\nother==3.0.0\n", encoding="utf-8"
    )

    with pytest.raises(PlanStaleError):
        apply_edits(tmp_path, pr)
    assert (tmp_path / "requirements.txt").read_text(encoding="utf-8") == (
        "first==1.0.0\nother==3.0.0\n"
    )


def test_line_numbers_below_and_above_bounds_are_refused(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("first==1.0.0\n", encoding="utf-8")
    pr = _plan_one(tmp_path)
    pr.edits["requirements.txt"] = {0: "first==1.1.0"}
    with pytest.raises(PlanStaleError):
        apply_edits(tmp_path, pr)
    pr.edits["requirements.txt"] = {99: "first==1.1.0"}
    with pytest.raises(PlanStaleError):
        apply_edits(tmp_path, pr)
    assert (tmp_path / "requirements.txt").read_text(encoding="utf-8") == "first==1.0.0\n"


def test_second_file_out_of_range_leaves_first_file_unchanged(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a==1.0.0\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b==1.0.0\n", encoding="utf-8")
    config = _config(manifests=["a.txt", "b.txt"])
    report = plan_scan(tmp_path, config, _lookup(("a", "1.1.0"), ("b", "1.1.0")))
    assert len(report.planned) == 1
    pr = report.planned[0]
    assert set(pr.edits) == {"a.txt", "b.txt"}
    pr.edits["b.txt"][99] = "b==1.1.0"

    with pytest.raises(PlanStaleError):
        apply_edits(tmp_path, pr)

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a==1.0.0\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b==1.0.0\n"


def test_failed_replace_rolls_back_the_first_file(tmp_path: Path, monkeypatch) -> None:
    from updatepilot import bumper

    (tmp_path / "a.txt").write_text("a==1.0.0\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b==1.0.0\n", encoding="utf-8")
    config = _config(manifests=["a.txt", "b.txt"])
    pr = plan_scan(tmp_path, config, _lookup(("a", "1.1.0"), ("b", "1.1.0"))).planned[0]

    real_replace = bumper.os.replace
    calls = {"n": 0}

    def failing_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("injected replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(bumper.os, "replace", failing_replace)
    with pytest.raises(BumpError, match="写入失败，已回滚"):
        apply_edits(tmp_path, pr)

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "a==1.0.0\n"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "b==1.0.0\n"
    assert not list(tmp_path.glob(".*.new-*"))
    assert not list(tmp_path.glob(".*.old-*"))


def test_apply_edits_preserves_lf_and_mixed_bytes(tmp_path: Path) -> None:
    bom = b"\xef\xbb\xbf"
    raw = bom + b"pkg==1.0.0\r\nother==1.0.0\nthird==1.0.0\r\nlast==1.0.0"
    (tmp_path / "requirements.txt").write_bytes(raw)
    pr = _plan_one(tmp_path, "pkg")

    apply_edits(tmp_path, pr)

    assert (tmp_path / "requirements.txt").read_bytes() == (
        bom + b"pkg==1.1.0\r\nother==1.0.0\nthird==1.0.0\r\nlast==1.0.0"
    )


def test_invalid_utf8_is_refused_without_changing_bytes(tmp_path: Path) -> None:
    raw = b"# bad byte \xff\npkg==1.0.0\n"
    (tmp_path / "requirements.txt").write_bytes(raw)
    pr = _plan_one(tmp_path, "pkg")

    with pytest.raises(BumpError, match=r"UTF-8|无损"):
        apply_edits(tmp_path, pr)
    assert (tmp_path / "requirements.txt").read_bytes() == raw


def test_double_failure_preserves_original_copy_and_manifest(
    tmp_path: Path, monkeypatch
) -> None:
    from updatepilot import bumper
    from updatepilot.bumper import RollbackIncompleteError, preserve_recovery_artifacts

    (tmp_path / "a.txt").write_bytes(b"a==1.0.0\n")
    (tmp_path / "b.txt").write_bytes(b"b==1.0.0\n")
    config = _config(manifests=["a.txt", "b.txt"])
    pr = plan_scan(tmp_path, config, _lookup(("a", "1.1.0"), ("b", "1.1.0"))).planned[0]

    real_replace = bumper.os.replace
    calls = {"n": 0}

    def failing_replace(src, dst):
        calls["n"] += 1
        if calls["n"] in (2, 3):
            raise OSError(f"injected failure {calls['n']}")
        return real_replace(src, dst)

    monkeypatch.setattr(bumper.os, "replace", failing_replace)
    with pytest.raises(RollbackIncompleteError) as caught:
        apply_edits(tmp_path, pr)

    assert (tmp_path / "a.txt").read_bytes() == b"a==1.1.0\n"
    assert (tmp_path / "b.txt").read_bytes() == b"b==1.0.0\n"
    preserved = caught.value.preserved
    assert preserved and preserved[0].is_file()
    assert preserved[0].read_bytes() == b"a==1.0.0\n"
    manifest = caught.value.manifest
    assert manifest is not None and manifest.is_file()
    assert str(preserved[0]) in str(caught.value)
    assert str(manifest) in str(caught.value)

    outside = tmp_path.parent / "recovery-copy"
    copied_manifest = preserve_recovery_artifacts(caught.value, outside, tmp_path)
    assert copied_manifest.is_file()
    copied_backup = next(outside.glob("00-*"))
    assert copied_backup.read_bytes() == b"a==1.0.0\n"


# --------------------------------------------------------------------- CLI U-03


class _FakeConfig:
    dry_run = False
    review = object()


def _fake_plan(branch: str, title: str = "") -> PlannedPR:
    return PlannedPR(
        ecosystem="pip",
        branch=branch,
        title=title or branch,
        body_lines=["body"],
        updates=[],
        edits={"requirements.txt": {1: "pkg==2"}},
    )


def _patch_cli(monkeypatch, plans: list[PlannedPR]) -> dict:
    state: dict = {"reports": 0, "worktrees": [], "opened": []}
    monkeypatch.setattr(cli, "load_config", lambda root: _FakeConfig())
    monkeypatch.setattr(cli, "resolve_api_key", lambda review: None)
    monkeypatch.setattr(cli, "_review_options", lambda cfg, key: object())
    monkeypatch.setattr(cli, "attach_release_notes", lambda report, **kw: None)
    monkeypatch.setattr(cli, "_render_report", lambda report: None)
    monkeypatch.setattr(cli.gh, "default_branch", lambda root: "main")
    monkeypatch.setattr(cli.gh, "checkout_base", lambda root: None)

    def fake_report(root, cfg):
        state["reports"] += 1
        return ScanReport(planned=list(plans), deferred=[], skipped=[], errors=[])

    monkeypatch.setattr(cli, "_scan_report", fake_report)

    def fake_add(cwd, path, base):
        state["worktrees"].append((Path(path), base))
        return "base"

    monkeypatch.setattr(cli.gh, "add_worktree", fake_add)
    monkeypatch.setattr(cli.gh, "remove_worktree", lambda cwd, path: None)
    monkeypatch.setattr(cli, "apply_edits", lambda root, pr: ["requirements.txt"])
    monkeypatch.setattr(
        cli.gh, "create_branch_and_commit", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        cli.gh,
        "open_pr",
        lambda cwd, **kwargs: state["opened"].append(kwargs["branch"]) or len(state["opened"]),
    )
    monkeypatch.setattr(cli.gh, "comment_on_pr", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli.gh, "label_pr", lambda *args, **kwargs: None)
    return state


def test_cli_empty_plan_exits_zero(tmp_path: Path, monkeypatch, capsys) -> None:
    state = _patch_cli(monkeypatch, [])
    assert cli._scan(tmp_path) == 0
    assert state["worktrees"] == []
    assert "0 个 PR" in capsys.readouterr().out


def test_cli_all_plans_created_exits_zero_with_separate_worktrees(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    state = _patch_cli(monkeypatch, [_fake_plan("b1"), _fake_plan("b2")])
    assert cli._scan(tmp_path) == 0
    out = capsys.readouterr().out
    assert "2 个 PR 已开出" in out
    assert len(state["worktrees"]) == 2
    assert state["worktrees"][0][0] != state["worktrees"][1][0]
    assert {path for path, _base in state["worktrees"]}
    assert all(base == "main" for _path, base in state["worktrees"])


def test_cli_create_failure_exits_nonzero(tmp_path: Path, monkeypatch, capsys) -> None:
    state = _patch_cli(monkeypatch, [_fake_plan("b1"), _fake_plan("b2")])

    def fail_open(cwd, **kwargs):
        if kwargs["branch"] == "b2":
            raise GitError("gh pr create failed")
        return state["opened"].append(kwargs["branch"]) or 1

    monkeypatch.setattr(cli.gh, "open_pr", fail_open)
    assert cli._scan(tmp_path) == 1
    out = capsys.readouterr().out
    assert "1 个计划的 PR 创建失败" in out
    assert "完成：1 个 PR 已开出" in out


def test_cli_all_create_failures_exit_nonzero(tmp_path: Path, monkeypatch, capsys) -> None:
    _patch_cli(monkeypatch, [_fake_plan("b1"), _fake_plan("b2")])

    def fail_open(cwd, **kwargs):
        raise GitError("gh pr create failed")

    monkeypatch.setattr(cli.gh, "open_pr", fail_open)
    assert cli._scan(tmp_path) == 1
    out = capsys.readouterr().out
    assert "2 个计划的 PR 创建失败" in out
    assert "完成：0 个 PR 已开出" in out


def test_cli_review_publication_failure_exits_nonzero(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _patch_cli(monkeypatch, [_fake_plan("b1")])

    def fail_comment(*args, **kwargs):
        raise GitError("gh pr comment failed")

    monkeypatch.setattr(cli.gh, "comment_on_pr", fail_comment)
    assert cli._scan(tmp_path) == 1
    out = capsys.readouterr().out
    assert "审查结论没有发布成功" in out


def test_cli_stale_plan_triggers_rescan_and_opens_only_valid_plan(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    state = _patch_cli(monkeypatch, [])
    reports = [
        ScanReport(planned=[_fake_plan("stale", "stale")], deferred=[], skipped=[], errors=[]),
        ScanReport(planned=[_fake_plan("fresh", "fresh")], deferred=[], skipped=[], errors=[]),
    ]
    calls = {"n": 0}

    def report(root, cfg):
        calls["n"] += 1
        state["reports"] += 1
        return reports[calls["n"] - 1]

    def apply_plan(root, pr):
        if pr.branch == "stale":
            raise PlanStaleError("digest changed")
        return ["requirements.txt"]

    monkeypatch.setattr(cli, "_scan_report", report)
    monkeypatch.setattr(cli, "apply_edits", apply_plan)

    assert cli._scan(tmp_path) == 0
    assert calls["n"] == 2
    assert state["opened"] == ["fresh"]
    assert "重新扫描" in capsys.readouterr().out
