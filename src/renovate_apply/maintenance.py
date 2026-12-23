"""
Lock file maintenance: one more commit, after the groups, that moves only lock files.

Renovate opens it as a branch of its own. The report has no update for it, so the run makes it from
the package files that Renovate found.
"""

from enum import Enum
lazy from collections.abc import Sequence

from renovate_apply.errors import RenovateApplyError
from renovate_apply.git import commit, stage
from renovate_apply.lockfiles import maintain, maintenance_targets
from renovate_apply.run import Mode, err, out
lazy from renovate_apply.run import Run


class Maintenance(Enum):
    """What lock file maintenance came to."""

    NOTHING = "no lock file to maintain"
    UNCHANGED = "every lock file is up to date"
    APPLIED = "applied"
    FAILED = "failed"


def maintain_lock_files(run: Run, package_files: Sequence[tuple[str, str]]) -> Maintenance:
    """Upgrade the lock file of each (manager, path) in *package_files*, as far as the mode says."""
    subject = f"{run.prefix} lock file maintenance".strip()
    tracked = run.lock_files.__contains__
    try:
        targets = maintenance_targets(run.root, package_files, tracked=tracked)
        if not targets:
            return Maintenance.NOTHING
        if run.mode is Mode.DRY_RUN:
            _announce("would apply  ", subject, targets)
            return Maintenance.APPLIED
        changed = maintain(run.root, package_files, tracked=tracked)
        if not changed:
            _announce("unchanged  ", subject, ())
            out.print(f"    {Maintenance.UNCHANGED.value}", style="yellow")
            return Maintenance.UNCHANGED
        _announce("applied  ", subject, changed)
        if run.mode is Mode.STAGE:
            stage(run.root, changed)
        elif run.mode is Mode.COMMIT:
            commit(run.root, changed, [subject])
    except RenovateApplyError as error:
        err.print(f"renovate-apply: lock file maintenance: {error}", style="red")
        return Maintenance.FAILED
    return Maintenance.APPLIED


def _announce(verb: str, subject: str, lock_files: tuple[str, ...]) -> None:
    """Print what lock file maintenance did, one lock file per line."""
    out.print(verb, style="dim", end="")
    out.print(subject, style="bold")
    for lock_file in lock_files:
        out.print(f"    {lock_file}  upgraded", style="dim")
