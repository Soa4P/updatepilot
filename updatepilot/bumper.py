"""Applies a planned PR's edits to the working tree.

Deliberately dumb: it writes exactly the lines the planner rendered (from the
manifest reader's own spans), after checking that the plan still describes the
files on disk. A plan carries the scan commit, each file's raw-byte sha256, the
same digest with line endings folded, and each original line; the bumper refuses
to write when any of those drifted (U-01). The folded digest exists because the
plan is applied in a worktree checked out after the scan: git may have rewritten
CRLF/LF on the way (``core.autocrlf``, ``.gitattributes``), which leaves the
text — and every check below the digest — unchanged.
Every replacement is pre-staged beside its target and committed with
``os.replace``; a failure at any point rolls previously replaced files back from
their staged originals (U-02) — a half-applied change is worse than a skipped
update.

Line endings and bytes are preserved deliberately (U-04): each file is read once
as bytes, decoded strictly as UTF-8 (a BOM is kept aside and restored), edited by
line while retaining each line's own ``\\n``/``\\r\\n``/``\\r`` ending, and written
back as bytes. A file that cannot be decoded losslessly is refused untouched.

If rollback itself fails (U-05), the unrecovered original copies are not deleted:
they stay where they are and a recovery manifest is written, so an operator (or
the CLI's recovery-point copy) can restore them without relying on temp cleanup.

Every write path must resolve inside ``repo_root`` (the same containment the
reviewer enforces): manifest paths come from the adopter's config, but a drifted
or malicious config must not turn the bumper into an arbitrary-file writer.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from .planner import PlannedPR, fold_endings
from .review import safe_join

_BOM = b"\xef\xbb\xbf"


class BumpError(RuntimeError):
    """The working tree no longer matches what the scan saw."""


class PlanStaleError(BumpError):
    """The plan's scan commit, digest or original line no longer matches disk."""


class RollbackIncompleteError(BumpError):
    """Replacement failed and at least one original copy could not be restored."""

    def __init__(
        self,
        message: str,
        *,
        entries: list[tuple[Path, Path, str]],
        manifest: Path | None,
    ) -> None:
        super().__init__(message)
        self.entries = entries
        self.preserved = [backup for _target, backup, _reason in entries]
        self.manifest = manifest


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


def _cleanup_temps(paths: list[Path], preserve: set[Path] | None = None) -> None:
    keep = preserve or set()
    for path in paths:
        if path in keep:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _stage_file(target: Path, *, prefix: str) -> Path:
    """Create an empty temp file beside ``target`` with its permission bits."""
    fd, name = tempfile.mkstemp(prefix=prefix, dir=str(target.parent))
    os.close(fd)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
        os.chmod(name, mode)
    except OSError:
        pass
    return Path(name)


def _line_and_ending(line: str) -> tuple[str, str]:
    for ending in ("\r\n", "\n", "\r"):
        if line.endswith(ending):
            return line[: -len(ending)], ending
    return line, ""


def _decode_lossless(raw_bytes: bytes, rel_file: str) -> tuple[bytes, str]:
    bom = _BOM if raw_bytes.startswith(_BOM) else b""
    try:
        return bom, raw_bytes[len(bom):].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BumpError(
            f"{rel_file} 含无法按 UTF-8 无损解码的字节（{exc}）；"
            "拒绝写入以保留原始字节"
        ) from exc


def _file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _write_recovery_manifest(
    repo_root: Path, entries: list[tuple[Path, Path, str]]
) -> Path | None:
    payload = {
        "tool": "updatepilot-recovery",
        "created_at": time.time(),
        "entries": [
            {
                "target": str(target),
                "backup": str(backup),
                "error": reason,
                "original_sha256": _file_sha256(backup),
            }
            for target, backup, reason in entries
        ],
    }
    try:
        fd, name = tempfile.mkstemp(
            prefix=".updatepilot-recovery-", suffix=".json", dir=str(repo_root)
        )
        os.close(fd)
        manifest = Path(name)
        manifest.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return manifest
    except OSError:
        return None


def preserve_recovery_artifacts(
    error: RollbackIncompleteError, destination: Path, root: Path
) -> Path:
    """Copy preserved originals + manifest out of a temporary worktree (U-05 CLI)."""
    destination.mkdir(parents=True, exist_ok=True)
    copied: list[dict[str, str]] = []
    for index, (target, backup, reason) in enumerate(error.entries):
        if not backup.is_file():
            continue
        dest = destination / f"{index:02d}-{backup.name}"
        shutil.copy2(backup, dest)
        copied.append({
            "target": str(target),
            "backup": str(dest),
            "source_backup": str(backup),
            "error": reason,
            "original_sha256": _file_sha256(dest),
        })
    manifest = destination / "recovery.json"
    manifest.write_text(
        json.dumps(
            {"tool": "updatepilot-recovery", "root": str(root), "entries": copied},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest


def apply_edits(repo_root: Path, pr: PlannedPR) -> list[str]:
    """Validate, stage and atomically replace planned edits; return touched files.

    All files are validated before any temporary file is created, all new/old
    contents are written to same-directory temp files before the first target is
    touched, and failure while replacing restores every already-replaced target
    from its staged original copy. Files are treated as bytes end to end (U-04).
    """
    if pr.scan_commit:
        head = _current_head(Path(repo_root))
        if head and head != pr.scan_commit:
            raise PlanStaleError(
                f"计划来自提交 {pr.scan_commit[:12]}，当前 HEAD 是 {head[:12]}；"
                "拒绝写入，请重新扫描"
            )

    prepared: list[tuple[str, Path, bytes, bytes]] = []
    for rel_file, line_map in pr.edits.items():
        resolved = safe_join(repo_root, rel_file)
        if resolved is None:
            raise BumpError(
                f"manifest 路径越出仓库根，拒绝写入：{rel_file!r}"
            )
        try:
            raw_bytes = resolved.read_bytes()
        except OSError as exc:
            raise PlanStaleError(
                f"无法读取 {rel_file}（扫描后文件变了？）：{exc}"
            ) from exc
        digest = hashlib.sha256(raw_bytes).hexdigest()
        expected_digest = pr.file_digests.get(rel_file)
        if expected_digest and digest != expected_digest:
            # The scan commit matched above, so this is the same blob — but git
            # rewrites line endings on checkout (``core.autocrlf``,
            # ``.gitattributes``), and the tree that was scanned can hold other
            # bytes than the fresh worktree this edit is applied in. That is not an
            # edit: compare again with every CRLF/CR folded to LF. A plan without
            # the folded digest, or any other difference, is stale as before.
            expected_folded = pr.file_digests_folded.get(rel_file, "")
            if (
                not expected_folded
                or hashlib.sha256(fold_endings(raw_bytes)).hexdigest() != expected_folded
            ):
                raise PlanStaleError(
                    f"{rel_file} 在扫描后已变化（字节摘要不一致）；请重新扫描后再更新"
                )
        bom, text = _decode_lossless(raw_bytes, rel_file)
        lines = text.splitlines(keepends=True)
        original_map = pr.original_lines.get(rel_file, {})
        for lineno, rendered in sorted(line_map.items()):
            if lineno < 1 or lineno > len(lines):
                raise PlanStaleError(
                    f"{rel_file}:{lineno} 不在当前文件里（扫描后文件变了？）；"
                    "请重新扫描后再更新"
                )
            body, ending = _line_and_ending(lines[lineno - 1])
            expected_line = original_map.get(lineno)
            if expected_line is not None and body != expected_line:
                raise PlanStaleError(
                    f"{rel_file}:{lineno} 原行与扫描时不一致；请重新扫描后再更新"
                )
            lines[lineno - 1] = rendered + ending
        new_bytes = bom + "".join(lines).encode("utf-8")
        prepared.append((rel_file, resolved, raw_bytes, new_bytes))

    staged: list[tuple[str, Path, Path, Path]] = []
    # target -> staged original copy, for files already replaced
    replaced: list[tuple[Path, Path]] = []
    temps: list[Path] = []
    preserve: set[Path] = set()
    try:
        for rel_file, target, raw_bytes, new_bytes in prepared:
            new_path = _stage_file(target, prefix=f".{target.name}.new-")
            temps.append(new_path)
            old_path = _stage_file(target, prefix=f".{target.name}.old-")
            temps.append(old_path)
            new_path.write_bytes(new_bytes)
            old_path.write_bytes(raw_bytes)
            staged.append((rel_file, target, new_path, old_path))

        try:
            for _rel_file, target, new_path, old_path in staged:
                os.replace(new_path, target)
                replaced.append((target, old_path))
        except BaseException as exc:
            rollback_failures: list[tuple[Path, Path, str]] = []
            for target, old_path in reversed(replaced):
                try:
                    os.replace(old_path, target)
                except OSError as rollback_exc:
                    rollback_failures.append((target, old_path, str(rollback_exc)))
            if rollback_failures:
                preserve = {old_path for _target, old_path, _reason in rollback_failures}
                manifest = _write_recovery_manifest(Path(repo_root), rollback_failures)
                details = "；".join(
                    f"{target.name}: {reason}"
                    for target, _old_path, reason in rollback_failures
                )
                message = (
                    f"写入 {exc} 失败且回滚不完整：{details}；"
                    "原始副本已保留："
                    + "、".join(str(path) for path in sorted(preserve))
                )
                if manifest is not None:
                    message += f"；恢复清单：{manifest}"
                raise RollbackIncompleteError(
                    message,
                    entries=rollback_failures,
                    manifest=manifest,
                ) from exc
            raise BumpError(f"写入失败，已回滚：{exc}") from exc

        for _rel_file, _target, _new_path, old_path in staged:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
        return [rel_file for rel_file, *_ in staged]
    finally:
        _cleanup_temps(temps, preserve)
