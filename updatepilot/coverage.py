"""Coverage annotation (Codecov-inspired, self-hosted): the bot reads a
``coverage.json`` that the adopter's own CI already produced — it never runs
tests itself and never uploads anything. For each changed Python file that the
coverage file knows about, the review comment gets a small block: how many of
the changed lines are uncovered, and which.

Missing coverage file / missing entries / coverage for a different tree layout
all degrade to "no annotation" — a comment without the section is still a
complete review.
"""

from __future__ import annotations

import json
from pathlib import Path

from .inline import changed_lines_by_file

#: The annotation is a convenience; a multi-hundred-MiB "coverage" file is not data
#: worth loading into the bot. Real pytest-cov output is well under this.
MAX_COVERAGE_BYTES = 8 * 1024 * 1024


def load_coverage(path: Path) -> dict[str, dict]:
    """Parse a pytest-cov ``coverage.json`` into ``{file: {missing: set, summary}}``.

    Returns {} for anything unreadable/malformed — annotation is best-effort by
    contract. Paths in coverage.json are relative to the coverage run's cwd;
    keys are normalised to posix.

    Everything here is adopted input from the caller's CI: a non-list
    ``missing_lines`` used to raise ``TypeError`` out of the review path
    (S-UP-12), which turned a malformed artifact into "no comment at all".
    """
    try:
        if path.stat().st_size > MAX_COVERAGE_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    out: dict[str, dict] = {}
    for raw_path, info in files.items():
        if not isinstance(info, dict) or not isinstance(raw_path, str):
            continue
        norm = raw_path.replace("\\", "/")
        raw_missing = info.get("missing_lines")
        if isinstance(raw_missing, list):
            # Booleans are ints in Python; a ``true`` entry is not a line number.
            missing = {
                int(value)
                for value in raw_missing
                if isinstance(value, int) and not isinstance(value, bool) and value > 0
            }
        else:
            missing = set()
        summary = info.get("summary") if isinstance(info.get("summary"), dict) else {}
        out[norm] = {"missing": missing, "summary": summary}
    return out


def annotate_changed(
    coverage: dict[str, dict],
    diff: str,
    *,
    max_files: int = 12,
) -> list[str]:
    """Render the coverage section lines for changed files, or [] when there is
    nothing to say (no coverage data / no overlaps). Files the coverage run did
    not see are not listed — absence of data is stated once by the caller."""
    if not coverage:
        return []
    changed = changed_lines_by_file(diff)
    lines_out: list[str] = []
    for path in sorted(changed):
        info = coverage.get(path)
        if not info:
            continue
        touched = changed[path]
        if not touched:
            continue
        missing = info.get("missing", set())
        uncovered = sorted(touched & missing)
        if uncovered:
            shown = ", ".join(str(n) for n in uncovered[:10])
            more = f" 等 {len(uncovered)} 行" if len(uncovered) > 10 else ""
            lines_out.append(
                f"- `{path}`：变更 {len(touched)} 行，其中未覆盖 {len(uncovered)} 行（{shown}{more}）"
            )
        else:
            lines_out.append(f"- `{path}`：变更 {len(touched)} 行，全部覆盖 ✓")
        if len(lines_out) >= max_files:
            break
    return lines_out


def coverage_section(workspace: Path, diff: str) -> str:
    """Full section (or "") for the review comment. Reads ``coverage.json`` from
    the workspace root if present — read-only, by design."""
    coverage = load_coverage(workspace / "coverage.json")
    if not coverage:
        return ""
    rows = annotate_changed(coverage, diff)
    if not rows:
        return ""
    head = "### 覆盖标注（coverage.json 由你的 CI 生成，本 bot 只读）"
    return head + "\n" + "\n".join(rows)
