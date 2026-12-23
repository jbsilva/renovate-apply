"""
Run the programs this package needs: git, gh, Renovate and the package managers.

Every one of them is run here, so that each gets the same care: no shell, no input to wait for, and
output that never stops the run because of how it is encoded.
"""

import shutil
import subprocess  # nosec B404  # each argv is built by this package, and no shell reads it
lazy from collections.abc import Mapping, Sequence
lazy from pathlib import Path


def installed(name: str) -> bool:
    """Say whether the program *name* is on PATH."""
    return shutil.which(name) is not None


def run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run *argv* and hand back the finished process with what it printed, failure and all."""
    # By its full path: Windows starts npm.cmd that way, and does not find it by the name npm.
    program = shutil.which(argv[0]) or argv[0]
    return subprocess.run(  # noqa: S603  # nosec B603  # argv built by this package, no shell
        [program, *argv[1:]],
        cwd=cwd,
        env=env,
        # A program that asks a question nobody can see would wait forever.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
