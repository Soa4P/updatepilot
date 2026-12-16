"""UpdatePilot — dependency update bot whose every PR arrives pre-reviewed.

Two jobs, one bot:

1. **scan** — read the manifests, ask the registries what changed, and open update
   PRs under the repository's own policy (exact pins respected, majors isolated,
   minor/patch grouped).
2. **review** — run a full-file AI review over every PR it just opened, before the
   human ever sees it: complete file contents, a coverage table, and deterministic
   downgrade rules the model cannot argue with.

The bot never merges and never approves. It brings the proposal to your door with
its own homework already done; the merge button stays yours.
"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

# pyproject.toml is the single place a release bumps the version; reading it back from
# the installed distribution keeps this attribute from drifting (it sat at 1.4.8 while
# releases went on to 1.4.15). tests/test_version.py pins the two together.
try:
    __version__ = _dist_version("updatepilot")
except PackageNotFoundError:  # a source tree that was never installed
    __version__ = "0+unknown"
