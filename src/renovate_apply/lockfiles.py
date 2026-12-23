"""
Refresh the lock file after a manifest was edited, the way Renovate refreshes it in a pull request.

Renovate does not stop at the manifest. After it raises a version in ``pyproject.toml`` or
``package.json`` it runs the package manager to update the lock file, and both land in the same
commit. A run that skipped that step would leave the lock file describing the old version, and any
CI that installs with ``uv sync --locked`` or ``npm ci`` would fail on the commit this tool made.

Each package manager here keeps its lock file next to the manifest and can refresh it without
installing anything. A manifest with no lock file beside it needs nothing and is left alone.

Both can also move one dependency inside the range its manifest allows, which Renovate reports as a
lock file update, a transitive dependency included. uv does it with ``--upgrade-package
name==version``, as Renovate's own pull request does. ``npm install name@version`` also writes the
version into ``package.json``, so the manifest is put back afterwards, and a second plain run makes
the lock file match it again while it keeps the version just locked.

Lock file maintenance moves every dependency in its lock file to the newest version the manifest
allows, as Renovate's lock file maintenance branch does.

Terraform and OpenTofu lock their providers in ``.terraform.lock.hcl``, beside any ``.tf`` file.
``init`` refuses a lock that the new constraint excludes, and ``init -upgrade`` moves every
provider. So the providers the group moves are dropped from the lock file first, and a plain
``init`` locks them again, leaving the others where they were.
"""

import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import NamedTuple
lazy from collections.abc import Callable, Sequence

from renovate_apply import programs
from renovate_apply.errors import LockError, NoSolutionError
from renovate_apply.lockers import NPM, UV, locker_for, owner_of
from renovate_apply.paths import directory_of, joined, leads_outside
lazy from renovate_apply.lockers import Locker
lazy from renovate_apply.models import Update


# The dependency types whose versions a Terraform lock file records.
_PROVIDER_TYPES = frozenset({"required_provider", "provider"})


def can_move_in_lock(update: Update) -> bool:
    """Say whether a lock file update can be made here: a package manager moves it, not an edit."""
    lock_file = lock_file_of(update)
    if lock_file is None or not update.new_version:
        return False
    locker = locker_for(PurePosixPath(update.package_file).name)
    if locker is None or locker.pin is None:
        return False
    # An alias needs "name@npm:package@version". Without it npm installs another package by name.
    if update.manager == NPM.manager and update.package_name not in {None, update.dep_name}:
        return False
    return lock_file in update.lock_files


def lock_file_of(update: Update) -> str | None:
    """Return the lock file this tool relocks for the update's manifest, or None if it has none."""
    locker = locker_for(PurePosixPath(update.package_file).name)
    if locker is None or locker.manager != update.manager:
        return None
    return joined(update.directory, locker.lock_file)


def refresh(  # noqa: PLR0913 - what was edited, and which lock files may follow
    root: Path,
    package_files: Sequence[str],
    lock_updates: Sequence[Update] = (),
    *,
    moved: Sequence[Update] = (),
    tracked: Callable[[str], bool] = lambda _path: True,
    known: Sequence[str] = (),
) -> tuple[str, ...]:
    """
    Refresh the lock files of every edited manifest, and return those whose content changed.

    They are the one beside it and those of *known* that cover its project, if *tracked* accepts.

    Each of *lock_updates*, which ``can_move_in_lock`` accepted, is moved to its new version in the
    lock file of its own manifest. *moved* are the group's edits: a lock file that keeps a version
    the edit no longer allows (Terraform's) forgets them before it is refreshed.

    Returns the lock files whose content changed, as repository-relative paths, so the caller can
    commit them together with the manifest. When one of them fails, every lock file is put back as
    it was, so a group that touches two projects does not leave the first one relocked.
    """
    targets = [one for one in _targets(root, package_files, known) if tracked(one.lock_file)]
    _require_lock_files(targets, lock_updates)
    return _each(
        root,
        targets,
        lambda target: _relock(
            root,
            target.locker,
            target.directory,
            _specs(target.locker, target.directory, lock_updates),
            _forgotten(target, moved),
        ),
    )


def refreshed_with(
    root: Path,
    package_files: Sequence[str],
    *,
    known: Sequence[str] = (),
) -> tuple[str, ...]:
    """Return the lock files that ``refresh`` would refresh for these package files."""
    return tuple(target.lock_file for target in _targets(root, package_files, known))


def decided_by(root: Path, package_files: Sequence[str], *, known: Sequence[str]) -> list[str]:
    """Return every file that decides whether the lock files of *package_files* lock."""
    files = [*package_files]
    for target in _targets(root, package_files, known):
        files.append(target.lock_file)
        # The projects it covers too: one of them can be what holds a version back.
        covered = sorted(target.locker.covers(root, target.lock_file))
        for directory in dict.fromkeys((target.directory or ".", *covered)):
            files += target.locker.files_in(root, directory)
    return list(dict.fromkeys(files))


def maintenance_targets(
    root: Path,
    package_files: Sequence[tuple[str, str]],
    *,
    tracked: Callable[[str], bool] = lambda _path: True,
) -> tuple[str, ...]:
    """Return the lock files that maintenance moves: of each (manager, path) its locker reads."""
    return tuple(target.lock_file for target in _maintained(root, package_files, tracked))


def maintain(
    root: Path,
    package_files: Sequence[tuple[str, str]],
    *,
    tracked: Callable[[str], bool] = lambda _path: True,
) -> tuple[str, ...]:
    """
    Move every dependency in each lock file to the newest version its manifest allows.

    Returns the lock files whose content changed. When one fails, every lock file is put back.
    """
    targets = _maintained(root, package_files, tracked)
    return _each(root, targets, lambda one: _upgrade(root, one.locker, one.directory))


def _maintained(
    root: Path,
    package_files: Sequence[tuple[str, str]],
    tracked: Callable[[str], bool],
) -> list[_Target]:
    """Return the targets of the package files that their own manager's locker reads."""
    paths = [
        path
        for manager, path in package_files
        if (locker := locker_for(PurePosixPath(path).name)) and locker.manager == manager
    ]
    return [target for target in _targets(root, paths) if tracked(target.lock_file)]


def _each(
    root: Path,
    targets: Sequence[_Target],
    action: Callable[[_Target], None],
) -> tuple[str, ...]:
    """Run *action* on each target, and return the lock files it changed, or put them all back."""
    before = {target.lock_file: (root / target.lock_file).read_bytes() for target in targets}
    try:
        for target in targets:
            action(target)
    except BaseException:  # Ctrl-C too, or the next run refuses the changed files
        for lock_file, content in before.items():
            (root / lock_file).write_bytes(content)
        raise
    return tuple(name for name, content in before.items() if (root / name).read_bytes() != content)


def _upgrade(root: Path, locker: Locker, directory: str) -> None:
    """Run the package manager's upgrade in one directory, keeping its manifest as it was."""
    _require_program(locker, directory)
    if locker.patterns:
        # Many manifests, and the upgrade writes none of them.
        _run(root, locker, directory, argv=locker.upgrade)
        return
    manifest = root / directory / locker.manifest
    original = manifest.read_bytes()
    try:
        _run(root, locker, directory, argv=locker.upgrade)
    finally:
        manifest.write_bytes(original)


def _require_lock_files(targets: Sequence[_Target], lock_updates: Sequence[Update]) -> None:
    """Raise for a lock file update whose lock file is not on disk: there is nothing to move."""
    for update in lock_updates:
        if not any(_beside(target.locker, target.directory, update) for target in targets):
            msg = (
                f"{update.dep_name}: the report has a lock file update for {update.package_file}, "
                "but there is no lock file beside it."
            )
            raise LockError(msg)


class _Target(NamedTuple):
    """One lock file to refresh, and the package files that ask for it."""

    locker: Locker
    directory: str
    lock_file: str
    package_files: tuple[str, ...]


def _targets(root: Path, package_files: Sequence[str], known: Sequence[str] = ()) -> list[_Target]:
    """
    Return the targets of the edited manifests, each lock file once.

    A manifest decides the lock file beside it, and each of the *known* lock files that covers its
    directory: a workspace root's, or that of a project that depends on it by path.
    """
    found: dict[str, _Target] = {}
    for package_file in package_files:
        path = PurePosixPath(package_file)
        locker = locker_for(path.name)
        if locker is None:
            continue
        beside = joined(directory_of(package_file), locker.lock_file)
        for lock_file in dict.fromkeys((beside, *_covering(root, locker, package_file, known))):
            if not (root / lock_file).is_file():
                continue
            # The package manager writes both, or reads one of them to write the other.
            manifest = (
                package_file
                if locker.patterns
                else joined(directory_of(lock_file), locker.manifest)
            )
            for file in (lock_file, manifest):
                if leads_outside(root, file):
                    msg = f"{file} is a link to a file outside the repository"
                    raise LockError(msg)
            owner = owner_of(root / lock_file, path.name)
            before = found[lock_file].package_files if lock_file in found else ()
            found[lock_file] = _Target(
                owner, directory_of(lock_file), lock_file, (*before, package_file)
            )
    return list(found.values())


def _covering(root: Path, locker: Locker, package_file: str, known: Sequence[str]) -> list[str]:
    """Return the *known* lock files that hold what the project of *package_file* depends on."""
    path = PurePosixPath(package_file)
    if path.name in locker.inputs:
        return []
    directory = str(path.parent)
    return [
        lock_file
        for lock_file in known
        if PurePosixPath(lock_file).name == locker.lock_file
        and directory_of(lock_file) != directory_of(package_file)
        and (root / lock_file).is_file()
        and not leads_outside(root, lock_file)
        and directory in locker.covers(root, lock_file)
    ]


def _specs(locker: Locker, directory: str, lock_updates: Sequence[Update]) -> list[str]:
    """Return the arguments that pin each lock file update of the manifest in *directory*."""
    pin = locker.pin
    if pin is None:
        return []  # can_move_in_lock held them all
    return [
        *pin(_package(locker, update), str(update.new_version))
        for update in lock_updates
        if _beside(locker, directory, update)
    ]


def _forgotten(target: _Target, moved: Sequence[Update]) -> list[str]:
    """Return the providers whose edit leaves the version in the lock file of *target* behind."""
    return [
        update.package_name or update.dep_name
        for update in moved
        if update.manager == target.locker.manager
        and update.dep_type in _PROVIDER_TYPES
        and update.package_file in target.package_files
    ]


def _beside(locker: Locker, directory: str, update: Update) -> bool:
    """Say whether the update's package file is one of *locker*'s manifests in *directory*."""
    path = PurePosixPath(update.package_file)
    return directory_of(update.package_file) == directory and locker.reads(path.name)


def _package(locker: Locker, update: Update) -> str:
    """Return the name the package manager knows: uv's is the normalized package name."""
    if locker is UV and update.package_name:
        return update.package_name
    return update.dep_name


def _relock(
    root: Path,
    locker: Locker,
    directory: str,
    specs: Sequence[str] = (),
    forgotten: Sequence[str] = (),
) -> None:
    """
    Run the package manager in one directory to refresh its lock file.

    With *specs*, the manager locks each of them. One that also rewrote the manifest has it put back
    and runs once more, so the lock file matches the manifest again. The *forgotten* packages are
    dropped from the lock file first.
    """
    _require_program(locker, directory)
    if forgotten:
        lock_file = root / directory / locker.lock_file
        lock_file.write_text(
            locker.unlock(lock_file.read_text(encoding="utf-8"), forgotten), encoding="utf-8"
        )
    if not locker.rewrites_manifest:
        _run(root, locker, directory, specs)
        return
    if not specs and locker.checks_twice:
        _run(root, locker, directory)
    if specs:
        manifest = root / directory / locker.manifest
        original = manifest.read_bytes()
        try:
            _run(root, locker, directory, specs)
        finally:
            manifest.write_bytes(original)
    _run(root, locker, directory)


def _require_program(locker: Locker, directory: str) -> None:
    """Raise when the package manager is not installed."""
    if not programs.installed(locker.program):
        msg = (
            f"{locker.lock_file} sits beside {joined(directory, locker.manifest)}, but "
            f"{locker.program} is not on PATH. Install {locker.program}, or pass --no-lock and "
            "refresh the lock file yourself."
        )
        raise LockError(msg)


def _run(
    root: Path,
    locker: Locker,
    directory: str,
    specs: Sequence[str] = (),
    *,
    argv: Sequence[str] = (),
) -> None:
    """Run the package manager once, raising with what it said when it fails."""
    command = [*(argv or locker.argv), *specs]
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, locker.data_dir_env: scratch} if locker.data_dir_env else None
        completed = programs.run(command, cwd=root / directory, env=env)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        msg = f"{' '.join(command[:2])} failed in {directory or '.'}:\n{detail}"
        # Terraform wraps its messages in the middle of a sentence.
        said = " ".join(detail.split())
        unsolved = any(text in said for text in locker.no_solution)
        raise (NoSolutionError if unsolved else LockError)(msg)
