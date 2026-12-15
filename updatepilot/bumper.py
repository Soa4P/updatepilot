"""Applies a planned PR's edits to the working tree.

Deliberately dumb: it writes exactly the lines the planner rendered (from the
manifest reader's own spans), after checking that the plan still describes the
files on disk. A plan carries the scan commit, each file's sha256 and each
original line; the bumper refuses to write when any of those drifted (U-01).
Every replacement is pre-staged beside its target and committed with
``os.replace``; a failure at any point rolls previously replaced files back from
their staged originals (U-02) — a half-applied change is worse than a skipped
update.

Every write path must resolve inside ``repo_root`` (the same containment the
reviewer enforces): manifest paths come from the adopter's config, but a drifted
or malicious config must not turn the bumper into an arbitrary-file writer.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from .planner import PlannedPR
from .review import safe_join


class BumpError(RuntimeError):
    """The working tree no longer matches what the scan saw."""


class PlanStaleError(BumpError):
    """The plan's scan commit, digest or original line no longer matches disk."""


def _current_head(repo_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _cleanup_temps(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _stage_file(target: Path, *, prefix: str) -> tuple[Path, int]:
    """Create an empty temp file beside ``target`` with its permission bits."""
    fd, name = tempfile.mkstemp(prefix=prefix, dir=str(target.parent))
    os.close(fd)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
        os.chmod(name, mode)
    except OSError:
        pass
    return Path(name), fd


def apply_edits(repo_root: Path, pr: PlannedPR) -> list[str]:
    """Validate, stage and atomically replace planned edits; return touched files.

    All files are validated before any temporary file is created, all new/old
    contents are written to same-directory temp files before the first target is
    touched, and failure while replacing restores every already-replaced target
    from its staged original copy.
    """
    if pr.scan_commit:
        head = _current_head(Path(repo_root))
        if head and head != pr.scan_commit:
            raise PlanStaleError(
                f"计划来自提交 {pr.scan_commit[:12]}，当前 HEAD 是 {head[:12]}；"
                "拒绝写入，请重新扫描"
            )

    prepared: list[tuple[str, Path, bytes, str]] = []
    for rel_file, line_map in pr.edits.items():
        resolved = safe_join(repo_root, rel_file)
        if resolved is None:
            raise BumpError(
                f"manifest 路径越出仓库根，拒绝写入：{rel_file!r}"
            )
        try:
            raw_bytes = resolved.read_bytes()
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise PlanStaleError(
                f"无法读取 {rel_file}（扫描后文件变了？）：{exc}"
            ) from exc
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        expected_digest = pr.file_digests.get(rel_file)
        if expected_digest and digest != expected_digest:
            raise PlanStaleError(
                f"{rel_file} 在扫描后已变化（摘要不一致）；请重新扫描后再更新"
            )
        lines = text.splitlines()
        original_map = pr.original_lines.get(rel_file, {})
        for lineno, rendered in sorted(line_map.items()):
            if lineno < 1 or lineno > len(lines):
                raise PlanStaleError(
                    f"{rel_file}:{lineno} 不在当前文件里（扫描后文件变了？）；"
                    "请重新扫描后再更新"
                )
            expected_line = original_map.get(lineno)
            if expected_line is not None and lines[lineno - 1] != expected_line:
                raise PlanStaleError(
                    f"{rel_file}:{lineno} 原行与扫描时不一致；请重新扫描后再更新"
                )
            lines[lineno - 1] = rendered
        new_text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        prepared.append((rel_file, resolved, raw_bytes, new_text))

    staged: list[tuple[str, Path, Path, Path]] = []
    # target -> staged original copy, for files already replaced
    replaced: list[tuple[Path, Path]] = []
    temps: list[Path] = []
    try:
        for rel_file, target, raw_bytes, new_text in prepared:
            new_path, _ = _stage_file(target, prefix=f".{target.name}.new-")
            temps.append(new_path)
            old_path, _ = _stage_file(target, prefix=f".{target.name}.old-")
            temps.append(old_path)
            # errors="replace" mirrors the read: a manifest that round-trips with
            # replacement characters must not crash the write.
            new_path.write_text(new_text, encoding="utf-8", errors="replace")
            old_path.write_bytes(raw_bytes)
            staged.append((rel_file, target, new_path, old_path))

        try:
            for _rel_file, target, new_path, old_path in staged:
                os.replace(new_path, target)
                replaced.append((target, old_path))
        except BaseException as exc:
            rollback_failures: list[str] = []
            for target, old_path in reversed(replaced):
                try:
                    os.replace(old_path, target)
                except OSError as rollback_exc:
                    rollback_failures.append(f"{target.name}: {rollback_exc}")
            if rollback_failures:
                raise BumpError(
                    f"写入 {exc} 失败且回滚不完整："
                    + "；".join(rollback_failures)
                ) from exc
            raise BumpError(f"写入失败，已回滚：{exc}") from exc

        for _rel_file, _target, _new_path, old_path in staged:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
        return [rel_file for rel_file, *_ in staged]
    finally:
        _cleanup_temps(temps)
