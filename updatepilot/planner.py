"""The policy engine: pins + registry answers → planned PRs.

Policy, in order:

1. **Ignored names** never update (the config said so; that decision outranks any
   registry answer).
2. **Downgrades and sideways moves** are dropped — a "update" to an older version
   is not an update.
3. **Majors** become their own PR (or are dropped when ``allow_major`` is False) —
   a major needs a changelog read, and mixing it with routine bumps hides it.
4. **minor+patch** group into one PR per ecosystem when ``group_minor_patch`` is on.
5. The **per-run PR ceiling** applies last: the oldest-dependency groups first.
   Everything beyond the ceiling is reported as deferred, never silently dropped.

A planned PR carries every file edit it needs, so the bumper is a dumb applier.
"""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .blast import blast_radii
from .config import BotConfig, EcosystemConfig
from .manifests import PinnedDependency, read_manifests
from .registries import RegistryError
from .versions import classify_update


@dataclass
class Update:
    pin: PinnedDependency
    latest: str
    level: str  # major | minor | patch | other
    #: Files in the repo that mention this dependency (see ``blast.py``). Used for
    #: ordering only; it is a proxy for impact, not a correctness input.
    radius: int = 0


@dataclass
class PlannedPR:
    ecosystem: str
    branch: str
    title: str
    body_lines: list[str]
    updates: list[Update]
    #: {file: {line: rendered_line}} — the bumper applies these verbatim.
    edits: dict[str, dict[int, str]] = field(default_factory=dict)
    #: Scan provenance used by the bumper to reject stale plans (U-01).
    scan_commit: str = ""
    file_digests: dict[str, str] = field(default_factory=dict)
    original_lines: dict[str, dict[int, str]] = field(default_factory=dict)
    #: {file: sha256 with every CRLF/CR folded to LF}. git rewrites line endings on
    #: checkout (``core.autocrlf``, ``.gitattributes``), so one commit can sit in two
    #: working trees with different bytes — the tree that was scanned and the fresh
    #: worktree the edit is applied in. This digest is equal across those trees and
    #: still differs for any real edit; the raw digest above stays the primary one.
    file_digests_folded: dict[str, str] = field(default_factory=dict)

    def total_files(self) -> int:
        return len(self.edits)


def fold_endings(raw: bytes) -> bytes:
    """``CRLF`` and a lone ``CR`` read as ``LF``.

    The only thing a checkout conversion changes is the line ending, so folding
    them is exactly "the same text". Nothing else is normalised: a changed pin,
    a moved line or a different character still produces different bytes.
    """
    return raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


@dataclass
class ScanReport:
    planned: list[PlannedPR]
    deferred: list[str]  # "pip: pytest 9.2.0 → 9.3.0 (minor)" beyond the ceiling
    skipped: list[str]  # ignored / SHA-pinned / registry-unavailable, with reasons
    errors: list[str]  # registry failures worth surfacing

    @property
    def has_updates(self) -> bool:
        return bool(self.planned)


def _branch_slug(name: str) -> str:
    slug = name.replace("/", "-").replace(" ", "-")
    return "".join(ch for ch in slug if ch.isalnum() or ch in "-._")


@dataclass(slots=True)
class _ScanContext:
    """File snapshots taken when the plan was built (U-01)."""

    scan_commit: str
    #: {file: (line bodies, raw-byte digest, digest with line endings folded)}
    files: dict[str, tuple[list[str], str, str]]


def _git_head(repo_root: Any) -> str:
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


def _line_body(line: str) -> str:
    for ending in ("\r\n", "\n", "\r"):
        if line.endswith(ending):
            return line[: -len(ending)]
    return line


def _snapshot_file(repo_root: Any, rel_file: str) -> tuple[list[str], str, str]:
    """Snapshot raw file bytes: two byte digests + lines decoded strictly as UTF-8.

    The first digest covers the exact bytes on disk (not a newline-normalized text
    view), so the bumper can prove byte identity and preserve line endings. The
    second folds line endings first, so the bumper can tell git's checkout
    conversion apart from an edit when the plan is applied in another worktree.
    A file that is not valid UTF-8 yields no line snapshot; the bumper rejects it
    before writing.
    """
    try:
        raw = (Path(repo_root) / rel_file).read_bytes()
    except OSError:
        return [], "", ""
    digest = hashlib.sha256(raw).hexdigest()
    folded = hashlib.sha256(fold_endings(raw)).hexdigest()
    bom = raw[:3] if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = raw[len(bom):].decode("utf-8")
    except UnicodeDecodeError:
        return [], digest, folded
    lines = [_line_body(line) for line in text.splitlines(keepends=True)]
    return lines, digest, folded


def _apply_edit(
    pr: PlannedPR, pin: PinnedDependency, new_pin: str, ctx: _ScanContext
) -> None:
    lines = pr.edits.setdefault(pin.file, {})
    rendered = pin.render(new_pin)
    lines[pin.line] = rendered
    file_lines, digest, folded = ctx.files.get(pin.file, ([], "", ""))
    pr.scan_commit = ctx.scan_commit
    if digest:
        pr.file_digests[pin.file] = digest
    if folded:
        pr.file_digests_folded[pin.file] = folded
    original = pin.line - 1
    if 0 <= original < len(file_lines):
        pr.original_lines.setdefault(pin.file, {})[pin.line] = file_lines[original]


def plan_scan(
    repo_root: Any,
    config: BotConfig,
    lookup: dict[str, str | None],
    *,
    github_token: str | None = None,
) -> ScanReport:
    """Build the PR plan.

    ``lookup`` maps ``ecosystem:name`` → latest version string (or None). It is
    injected rather than fetched here so tests can feed a table and the CLI can
    batch all registry calls with its own rate-limit pacing.
    """
    planned: list[PlannedPR] = []
    deferred: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    per_updates: list[Update] = []
    files_needed: set[str] = set()
    for eco_name in config.enabled_ecosystems:
        eco = config.ecosystems[eco_name]
        pins = read_manifests(repo_root, eco_name, eco.manifests)
        files_needed.update(pin.file for pin in pins)
        for pin in pins:
            if pin.name in {i.lower() for i in eco.ignore}:
                skipped.append(f"{eco_name}: {pin.name} 在 ignore 名单")
                continue
            key = f"{eco_name}:{pin.name}"
            latest = lookup.get(key)
            if latest is None:
                # Three states used to collapse into one line, and the collapsed one read
                # like "you are up to date":
                #   * the registry answered and has no such package (404)  -> 查不到
                #   * the lookup failed (network, rate limit, bad JSON)     -> 查询失败
                #   * it answered with nothing newer                        -> 已是最新 (no line)
                # "Cannot check" must be an error, not a skip, or a scan that can see
                # nothing reports success.
                reason = lookup.get(f"{key}:error")
                if reason:
                    errors.append(f"{eco_name}: {pin.name} 查询失败（{reason}）")
                else:
                    skipped.append(
                        f"{eco_name}: {pin.name} 注册表里没有这个包的最新版本信息（可能未发布到该注册表）"
                    )
                continue
            try:
                result = classify_update(pin.current, latest, pin.kind)
            except (ValueError, TypeError) as exc:  # malformed pins must not kill the scan
                errors.append(f"{eco_name}: {pin.name} 版本解析失败（{pin.current!r} → {latest!r}）：{exc}")
                continue
            if result is None:
                continue  # already current (or pre-release) — nothing to say
            level, _cur, new = result
            if level == "other":
                skipped.append(f"{eco_name}: {pin.name} {pin.current} → {latest}（降级/异常段，跳过）")
                continue
            if level == "major" and not eco.allow_major:
                skipped.append(
                    f"{eco_name}: {pin.name} {pin.current} → {latest}（major，需人工读 changelog）"
                )
                continue
            per_updates.append(Update(pin=pin, latest=new.raw, level=level))

    # Order by blast radius before anything is planned: the ceiling below keeps the
    # first N, so this line decides which updates a capped run actually opens. See
    # blast.py for why the measure is "files that mention it" and not a real graph.
    radii = blast_radii(repo_root, {u.pin.name for u in per_updates})
    for update in per_updates:
        update.radius = radii.get(update.pin.name, 0)

    ctx = _ScanContext(
        scan_commit=_git_head(repo_root),
        files={rel: _snapshot_file(repo_root, rel) for rel in sorted(files_needed)},
    )

    majors = [u for u in per_updates if u.level == "major"]
    routines = [u for u in per_updates if u.level in ("minor", "patch", "other")]
    # Majors are isolated PRs, so each one is its own queue slot: widest first.
    majors.sort(key=lambda u: (-u.radius, u.pin.name, u.pin.file, u.pin.line))

    for update in majors:
        planned.append(_single_pr(update, config, ctx))

    eco_cfg: dict[str, EcosystemConfig] = config.ecosystems
    for eco_name in config.enabled_ecosystems:
        eco = eco_cfg.get(eco_name, EcosystemConfig())
        if not eco.group_minor_patch:
            planned.extend(
                _single_pr(u, config, ctx)
                for u in routines
                if u.pin.ecosystem == eco_name
            )
            continue
        grouped = [u for u in routines if u.pin.ecosystem == eco_name]
        if not grouped:
            continue
        grouped.sort(key=lambda u: (-u.radius, u.pin.name, u.pin.file, u.pin.line))
        pr = PlannedPR(
            ecosystem=eco_name,
            branch="",
            title="",
            body_lines=[],
            updates=grouped,
        )
        _fill_group_pr(pr, config, ctx)
        planned.append(pr)

    # Ceiling last: keep the first N planned (majors first, then grouped routine),
    # defer the rest with a reason. The report is the honesty mechanism.
    ceiling = max(0, config.max_prs_per_run)
    if len(planned) > ceiling:
        for pr in planned[ceiling:]:
            names = ", ".join(sorted({u.pin.name for u in pr.updates})[:3])
            deferred.append(f"{pr.ecosystem}: {names}（超出本轮 max_prs_per_run={ceiling}）")
        planned = planned[:ceiling]

    return ScanReport(planned=planned, deferred=deferred, skipped=skipped, errors=errors)


def _single_pr(update: Update, config: BotConfig, ctx: _ScanContext) -> PlannedPR:
    slug = _branch_slug(update.pin.name)
    level = update.level
    pr = PlannedPR(
        ecosystem=update.pin.ecosystem,
        branch="",
        title="",
        body_lines=[],
        updates=[update],
    )
    pr.branch = f"{config.branch_prefix}/{update.pin.ecosystem}/{slug}-{update.latest}"
    pr.title = (
        f"chore(deps): bump {update.pin.name} "
        f"{update.pin.current} → {update.latest}"
    )
    pr.body_lines = [
        (f"**{update.pin.ecosystem}** · **{level}** · `{update.pin.name}` "
         f"`{update.pin.current}` → `{update.latest}`"),
        "",
        f"文件：`{update.pin.file}` 第 {update.pin.line} 行",
        "",
        f"影响面：仓库内 {update.radius} 个文件提到它（用于排定本轮顺序的代理指标）。",
        "",
    ]
    if update.pin.ecosystem == "npm":
        # The bot edits the manifest, never the lockfile — say so, or a lockfile-
        # enforcing CI fails in a way that reads like the bot broke the build.
        pr.body_lines += [
            "合并前请运行 `npm install` 刷新 lockfile（本 PR 不改 lock 文件）。",
            "",
        ]
    elif update.pin.ecosystem == "cargo":
        # A Cargo.toml version is a *requirement*, not a resolution: raising it
        # changes nothing until Cargo.lock is refreshed. `cargo update -p` is
        # scoped, so it does not sweep unrelated crates into this PR.
        pr.body_lines += [
            (
                f"合并前请运行 `cargo update -p {update.pin.name}` 刷新 `Cargo.lock`"
                "（本 PR 只改清单，不动 lock 文件）。"
            ),
            "",
        ]
    pr.body_lines += [
        "本 PR 由 UpdatePilot 开出，并已附带完整文件 AI 审查（见下方评论）；",
        "合并决定仍由维护者做出。",
    ]
    _apply_edit(pr, update.pin, update.latest, ctx)
    return pr


def _fill_group_pr(pr: PlannedPR, config: BotConfig, ctx: _ScanContext) -> None:
    names = sorted({u.pin.name for u in pr.updates})
    pr.branch = f"{config.branch_prefix}/{pr.ecosystem}/group-{_branch_slug('-'.join(names))[:40]}"
    pr.title = f"chore(deps): group {pr.ecosystem} minor/patch updates ({len(names)} packages)"
    pr.body_lines = [
        f"**{pr.ecosystem}** · minor/patch 分组 · {len(names)} 个包：",
        "",
    ]
    pr.body_lines.extend(
        f"- `{u.pin.name}` `{u.pin.current}` → `{u.latest}`（{u.level}，影响面 {u.radius}）"
        for u in pr.updates
    )
    if pr.ecosystem == "npm":
        pr.body_lines += [
            "",
            "合并前请运行 `npm install` 刷新 lockfile（本 PR 不改 lock 文件）。",
        ]
    elif pr.ecosystem == "cargo":
        pr.body_lines += [
            "",
            "合并前请运行 `cargo update` 刷新 `Cargo.lock`（本 PR 只改清单，不动 lock 文件）。",
        ]
    pr.body_lines += [
        "",
        "本 PR 由 UpdatePilot 开出，并已附带完整文件 AI 审查（见下方评论）；",
        "合并决定仍由维护者做出。",
    ]
    for update in pr.updates:
        _apply_edit(pr, update.pin, update.latest, ctx)


def fetch_latest_versions(
    pins: list[PinnedDependency], *, github_token: str | None = None
) -> dict[str, str | None]:
    """Batch every registry lookup the plan needs, keyed ``ecosystem:name``.

    Registry failures are swallowed into None (the planner reports them as
    skipped) because one unreachable package must not stop the other thirty.
    """
    from .registries import crates_latest, github_action_latest, npm_latest, pypi_latest

    lookup: dict[str, str | None] = {}
    seen: set[str] = set()
    for pin in pins:
        key = f"{pin.ecosystem}:{pin.name}"
        if key in seen:
            continue
        seen.add(key)
        try:
            if pin.ecosystem == "pip":
                lookup[key] = pypi_latest(pin.name)
            elif pin.ecosystem == "github_actions":
                lookup[key] = github_action_latest(pin.name, github_token)
            elif pin.ecosystem == "npm":
                lookup[key] = npm_latest(pin.name)
            elif pin.ecosystem == "cargo":
                lookup[key] = crates_latest(pin.name)
            else:
                lookup[key] = None
        except RegistryError as exc:
            lookup[key] = None
            # The reason lands in the scan report via a marker key the caller reads.
            lookup[f"{key}:error"] = str(exc)
    return lookup


def attach_release_notes(
    report: ScanReport,
    *,
    github_token: str | None = None,
) -> None:
    """Best-effort changelog excerpts into every planned PR's body.

    Sources stay inside the already-allowed egress set: actions resolve their
    own ``owner/repo``; npm packages resolve a GitHub-hosted ``repository`` from
    Sources stay inside the already-allowed egress set: actions resolve their
    own ``owner/repo``; npm and cargo packages resolve a GitHub-hosted
    ``repository`` from the registry record (anything else gets no notes, not a
    new outbound host). pip has no reliable package→repo mapping in v1 — its PR
    body points at the PyPI release page instead. Notes are cosmetic: a failure
    yields no notes, never a failed scan.
    """
    from .registries import (
        crates_repository_slug,
        github_latest_release_notes,
        npm_repository_slug,
    )

    for pr in report.planned:
        for update in pr.updates:
            slug: str | None = None
            if update.pin.ecosystem == "github_actions":
                slug = update.pin.name
            elif update.pin.ecosystem == "npm":
                try:
                    slug = npm_repository_slug(update.pin.name)
                except RegistryError:
                    slug = None
            elif update.pin.ecosystem == "cargo":
                try:
                    slug = crates_repository_slug(update.pin.name)
                except RegistryError:
                    slug = None
            notes = None
            if slug:
                try:
                    notes = github_latest_release_notes(slug, github_token)
                except RegistryError:
                    notes = None
            if notes:
                pr.body_lines += [
                    "",
                    # Labelled, not just pasted: this text is written by a third party and
                    # lands in a PR this bot signs. Saying so is what makes a reader treat it
                    # as data (audit S-UP-06); the HTML comments and tags are stripped before
                    # it gets here, in registries.sanitize_release_notes.
                    (
                        f"**{update.pin.name}** `{update.pin.current}` → `{update.latest}` "
                        "上游发布说明（第三方原文，未经本仓库审核；markdown 之外的内容已剔除）："
                    ),
                    "",
                    notes,
                ]
            elif update.pin.ecosystem == "pip":
                pr.body_lines += [
                    "",
                    f"- [{update.pin.name} 版本页](https://pypi.org/project/{update.pin.name}/{update.latest}/)（pip 无稳定的包→仓库映射，未附 release notes）",
                ]
            elif update.pin.ecosystem == "npm":
                pr.body_lines += [
                    "",
                    f"- `{update.pin.name}`：仓库未托管在 GitHub 或未声明 repository，未附 release notes。合并前请运行 `npm install` 刷新 lockfile（本 PR 不改 lock 文件）。",
                ]
            elif update.pin.ecosystem == "cargo":
                pr.body_lines += [
                    "",
                    f"- [`{update.pin.name}`](https://crates.io/crates/{update.pin.name}/{update.latest})（仓库未托管在 GitHub 或未声明 repository，未附 release notes）",
                ]
