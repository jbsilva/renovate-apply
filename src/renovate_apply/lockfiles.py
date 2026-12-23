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
import re
import shutil
import subprocess  # nosec B404  # only used to run a package manager, with an argv from _LOCKERS
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
lazy from collections.abc import Callable, Sequence

from renovate_apply.errors import LockError, NoSolutionError
lazy from renovate_apply.models import Update


@dataclass(frozen=True, slots=True)
class Locker:
    """One package manager: the manifest it reads, its lock file, and how to refresh it."""

    manifest: str
    """The manifest's file name, or a pattern for a manager that reads every file of one kind."""

    lock_file: str
    argv: tuple[str, ...]
    no_solution: tuple[str, ...]
    """What the tool prints when no versions satisfy the manifest, as opposed to failing to run."""

    inputs: tuple[str, ...] = ()
    """The other files beside the manifest that decide whether it locks."""

    checks_twice: bool = False
    """Whether a conflict only fails a second run, which reads the lock file the first one wrote."""

    manager: str = ""
    """The Renovate manager whose lock file updates this can make."""

    pin: Callable[[str, str], tuple[str, ...]] | None = None
    """The arguments that lock one package at one version, if the tool can do that."""

    rewrites_manifest: bool = False
    """Whether pinning also writes the version into the manifest, which then has to be put back."""

    upgrade: tuple[str, ...] = ()
    """The command that moves every dependency to the newest version the manifest allows."""

    patterns: tuple[str, ...] = ()
    """For a manager with no fixed manifest name: the file name patterns it reads."""

    lock_marker: str = ""
    """Text that only this tool's lock file holds, when two tools share one lock file name."""

    data_dir_env: str = ""
    """The variable that moves the tool's downloads, pointed at a scratch directory for each run."""

    unlock: Callable[[str, Sequence[str]], str] = lambda text, _names: text
    """Drop the named packages from the lock file's text, so that the tool locks them anew."""

    @property
    def program(self) -> str:
        """Return the program that has to be on PATH."""
        return self.argv[0]

    def reads(self, name: str) -> bool:
        """Say whether a file of this name is one of the manifests this tool locks."""
        if self.patterns:
            return any(fnmatchcase(name, pattern) for pattern in self.patterns)
        return name in {self.manifest, *self.inputs}


UV = Locker(
    manifest="pyproject.toml",
    lock_file="uv.lock",
    argv=("uv", "lock"),
    no_solution=(
        "No solution found",
        "No interpreter found",
        "incompatible with the project's Python requirement",
    ),
    inputs=(".python-version",),
    manager="pep621",
    pin=lambda name, version: ("--upgrade-package", f"{name}=={version}"),
    upgrade=("uv", "lock", "--upgrade"),
)
NPM = Locker(
    manifest="package.json",
    lock_file="package-lock.json",
    # Only the lock file is written: no node_modules, no install scripts, no audit or funding calls.
    argv=("npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"),
    # The error code: npm also warns "ERESOLVE overriding" on runs that fail for other reasons.
    # ETARGET is a version that does not exist, or that min-release-age refuses.
    no_solution=("code ERESOLVE", "code ETARGET"),
    # npm only warns about a peer conflict that an edit brings in, and npm ci then refuses it.
    checks_twice=True,
    manager="npm",
    pin=lambda name, version: (f"{name}@{version}",),
    rewrites_manifest=True,
    upgrade=(
        *("npm", "update", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"),
        "--no-save",
    ),
)
_PROVIDER_BLOCK = re.compile(
    r'^provider "(?P<address>[^"]+)" \{\n.*?^\}\n\n?', re.MULTILINE | re.DOTALL
)


def _provider(name: str) -> str:
    """Return the namespace/type of a provider, without a registry host: ``hashicorp`` if none."""
    parts = name.lower().split("/")
    return "/".join(parts[-2:]) if len(parts) > 1 else f"hashicorp/{parts[0]}"


def _forget_providers(text: str, names: Sequence[str]) -> str:
    """Drop the lock blocks of the named providers, whatever registry each lock entry names."""
    wanted = {_provider(name) for name in names}
    return _PROVIDER_BLOCK.sub(
        lambda block: "" if _provider(block["address"]) in wanted else block[0], text
    )


def _terraform(program: str, lock_marker: str = "") -> Locker:
    """Return the locker of Terraform or OpenTofu, which share their manifests and lock file."""
    # -backend=false reads no state, and the scratch TF_DATA_DIR keeps the downloads out of the
    # repository.
    init = (program, "init", "-backend=false", "-input=false", "-no-color")
    return Locker(
        manifest="*.tf",
        patterns=("*.tf", "*.tofu"),
        lock_file=".terraform.lock.hcl",
        argv=init,
        no_solution=("no available releases match",),
        manager="terraform",
        upgrade=(*init, "-upgrade"),
        lock_marker=lock_marker,
        data_dir_env="TF_DATA_DIR",
        unlock=_forget_providers,
    )


OPENTOFU = _terraform("tofu", 'provider "registry.opentofu.org/')
TERRAFORM = _terraform("terraform")
# OpenTofu first: it is the one with a marker, and Terraform takes any other lock file.
_LOCKERS = (UV, NPM, OPENTOFU, TERRAFORM)
# The dependency types whose versions a Terraform lock file records.
_PROVIDER_TYPES = frozenset({"required_provider", "provider"})


def can_move_in_lock(update: Update) -> bool:
    """Say whether a lock file update can be made here: a package manager moves it, not an edit."""
    lock_file = lock_file_of(update)
    if lock_file is None or not update.new_version:
        return False
    locker = _locker_for(PurePosixPath(update.package_file).name)
    if locker is None or locker.pin is None:
        return False
    # An alias needs "name@npm:package@version". Without it npm installs another package by name.
    if update.manager == NPM.manager and update.package_name not in {None, update.dep_name}:
        return False
    return lock_file in update.lock_files


def lock_file_of(update: Update) -> str | None:
    """Return the lock file this tool relocks for the update's manifest, or None if it has none."""
    locker = _locker_for(PurePosixPath(update.package_file).name)
    if locker is None or locker.manager != update.manager:
        return None
    return _joined(update.directory, locker.lock_file)


def refresh(
    root: Path,
    package_files: Sequence[str],
    lock_updates: Sequence[Update] = (),
    *,
    moved: Sequence[Update] = (),
    tracked: Callable[[str], bool] = lambda _path: True,
) -> tuple[str, ...]:
    """
    Refresh the lock file of every edited manifest that has one beside it, and *tracked* accepts.

    Each of *lock_updates*, which ``can_move_in_lock`` accepted, is moved to its new version in the
    lock file of its own manifest. *moved* are the group's edits: a lock file that keeps a version
    the edit no longer allows (Terraform's) forgets them before it is refreshed.

    Returns the lock files whose content changed, as repository-relative paths, so the caller can
    commit them together with the manifest. When one of them fails, every lock file is put back as
    it was, so a group that touches two projects does not leave the first one relocked.
    """
    targets = [target for target in _targets(root, package_files) if tracked(target[2])]
    _require_lock_files(targets, lock_updates)
    return _each(
        root,
        targets,
        lambda locker, directory: _relock(
            root,
            locker,
            directory,
            _specs(locker, directory, lock_updates),
            _forgotten(locker, directory, moved),
        ),
    )


def refreshed_with(
    root: Path,
    package_files: Sequence[str],
    *,
    tracked: Callable[[str], bool] = lambda _path: True,
) -> tuple[str, ...]:
    """Return the lock files that ``refresh`` would refresh for these package files."""
    return tuple(target[2] for target in _targets(root, package_files) if tracked(target[2]))


def maintenance_targets(
    root: Path,
    package_files: Sequence[tuple[str, str]],
    *,
    tracked: Callable[[str], bool] = lambda _path: True,
) -> tuple[str, ...]:
    """Return the lock files that maintenance moves: of each (manager, path) its locker reads."""
    return tuple(target[2] for target in _maintained(root, package_files, tracked))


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
    return _each(root, targets, lambda locker, directory: _upgrade(root, locker, directory))


def _maintained(
    root: Path,
    package_files: Sequence[tuple[str, str]],
    tracked: Callable[[str], bool],
) -> list[_Target]:
    """Return the targets of the package files that their own manager's locker reads."""
    paths = [
        path
        for manager, path in package_files
        if (locker := _locker_for(PurePosixPath(path).name)) and locker.manager == manager
    ]
    return [target for target in _targets(root, paths) if tracked(target[2])]


def _each(
    root: Path,
    targets: Sequence[_Target],
    action: Callable[[Locker, str], None],
) -> tuple[str, ...]:
    """Run *action* on each target, and return the lock files it changed, or put them all back."""
    before = {lock_file: (root / lock_file).read_bytes() for _, _, lock_file in targets}
    try:
        for locker, directory, _ in targets:
            action(locker, directory)
    except LockError:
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
        if not any(_beside(locker, directory, update) for locker, directory, _ in targets):
            msg = (
                f"{update.dep_name}: the report has a lock file update for {update.package_file}, "
                "but there is no lock file beside it."
            )
            raise LockError(msg)


type _Target = tuple[Locker, str, str]


def _targets(root: Path, package_files: Sequence[str]) -> list[_Target]:
    """Return each edited manifest's locker, directory and lock file, each lock file once."""
    found: dict[str, _Target] = {}
    for package_file in package_files:
        path = PurePosixPath(package_file)
        locker = _locker_for(path.name)
        if locker is None:
            continue
        directory = _directory(package_file)
        lock_file = _joined(directory, locker.lock_file)
        if lock_file not in found and (root / lock_file).exists():
            found[lock_file] = (_owner(root / lock_file, path.name), directory, lock_file)
    return list(found.values())


def _owner(lock_file: Path, manifest: str) -> Locker:
    """Return the tool whose lock file this is, among those that read the manifest."""
    text = lock_file.read_text(encoding="utf-8", errors="replace")
    readers = [locker for locker in _LOCKERS if locker.reads(manifest)]
    marked = (one for one in readers if one.lock_marker and one.lock_marker in text)
    return next(marked, readers[-1])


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


def _forgotten(locker: Locker, directory: str, moved: Sequence[Update]) -> list[str]:
    """Return the providers of *directory* whose edit leaves the lock file's version behind."""
    return [
        update.package_name or update.dep_name
        for update in moved
        if update.manager == locker.manager
        and update.dep_type in _PROVIDER_TYPES
        and _beside(locker, directory, update)
    ]


def _beside(locker: Locker, directory: str, update: Update) -> bool:
    """Say whether the update's package file is one of *locker*'s manifests in *directory*."""
    path = PurePosixPath(update.package_file)
    return _directory(update.package_file) == directory and locker.reads(path.name)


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
    if not shutil.which(locker.program):
        msg = (
            f"{locker.lock_file} sits beside {_joined(directory, locker.manifest)}, but "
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
        completed = subprocess.run(  # noqa: S603  # nosec B603 B607  # argv from _LOCKERS, no shell
            command,
            cwd=root / directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        msg = f"{' '.join(command[:2])} failed in {directory or '.'}:\n{detail}"
        unsolved = any(text in detail for text in locker.no_solution)
        raise (NoSolutionError if unsolved else LockError)(msg)


def _locker_for(manifest: str) -> Locker | None:
    """Return the package manager that reads a manifest of this file name, if this tool has one."""
    return next((one for one in _LOCKERS if one.reads(manifest)), None)


def _directory(package_file: str) -> str:
    """Return the directory of a repository-relative path, empty at the repository root."""
    parent = PurePosixPath(package_file).parent
    return "" if parent == PurePosixPath(".") else str(parent)


def _joined(directory: str, name: str) -> str:
    """Return a repository-relative path with the forward slashes the report uses."""
    return str(PurePosixPath(directory) / name) if directory else name
