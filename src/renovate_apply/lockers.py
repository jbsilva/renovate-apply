"""
The package managers whose lock files this tool can refresh, one ``Locker`` each.

What differs between them is here: the files each one reads, the commands that lock, how it says
that no versions fit, and which other projects its lock file covers. ``lockfiles`` runs them.
"""

import json
import posixpath
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
lazy from collections.abc import Callable, Iterable, Sequence
lazy from pathlib import Path

from renovate_apply.paths import directory_of, joined, leads_outside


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

    covers: Callable[[Path, str], set[str]] = lambda _root, _lock_file: set()
    """The directories, from the root, of the other projects that a lock file covers."""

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

    def files_in(self, root: Path, directory: str) -> list[str]:
        """Return the files in *directory* that this tool reads, as paths from the root."""
        if self.patterns:
            names = sorted(file.name for file in (root / directory).glob("*"))
            names = [name for name in names if self.reads(name)]
        else:
            names = [self.manifest, *self.inputs]
        files = [joined(directory, name) for name in names]
        # is_file: an editor can leave a broken link that is named like the file, .#main.tf
        return [one for one in files if (root / one).is_file() and not leads_outside(root, one)]


_UV_PATH = re.compile(r'\b(?:editable|virtual|directory) = "(?P<path>[^"]+)"')
_MODULE_PATH = re.compile(r'^\s*source\s*=\s*"(?P<path>\.{1,2}/[^"]*)"', re.MULTILINE)


def _uv_projects(root: Path, lock_file: str) -> set[str]:
    """Return the workspace members and path dependencies that a uv.lock records."""
    text = (root / lock_file).read_text(encoding="utf-8", errors="replace")
    return _paths_from(lock_file, (found["path"] for found in _UV_PATH.finditer(text)))


def _npm_projects(root: Path, lock_file: str) -> set[str]:
    """Return the workspace members and file: dependencies that a package-lock.json records."""
    try:
        packages = json.loads((root / lock_file).read_text(encoding="utf-8")).get("packages")
    except ValueError, AttributeError:
        return set()  # npm itself says what is wrong with it
    paths = packages if isinstance(packages, dict) else ()
    return _paths_from(lock_file, (path for path in paths if "node_modules/" not in path))


def _terraform_modules(root: Path, lock_file: str) -> set[str]:
    """Return the local modules that the configuration beside a Terraform lock file calls."""
    found: set[str] = set()
    waiting = [str(PurePosixPath(lock_file).parent)]
    while waiting:
        directory = waiting.pop()
        for file in OPENTOFU.files_in(root, directory):
            text = (root / file).read_text(encoding="utf-8", errors="replace")
            called = _paths_from(file, (one["path"] for one in _MODULE_PATH.finditer(text))) - found
            found |= called
            waiting += called
    return found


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
    covers=_uv_projects,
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
    covers=_npm_projects,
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


def _terraform(program: str, *patterns: str, lock_marker: str = "") -> Locker:
    """Return the locker of Terraform or OpenTofu, which share their manifests and lock file."""
    # -backend=false reads no state, and the scratch TF_DATA_DIR keeps the downloads out of the
    # repository.
    init = (program, "init", "-backend=false", "-input=false", "-no-color")
    return Locker(
        manifest="*.tf",
        patterns=patterns,
        lock_file=".terraform.lock.hcl",
        argv=init,
        no_solution=("no available releases match", "does not match configured version constraint"),
        covers=_terraform_modules,
        manager="terraform",
        upgrade=(*init, "-upgrade"),
        lock_marker=lock_marker,
        data_dir_env="TF_DATA_DIR",
        unlock=_forget_providers,
    )


OPENTOFU = _terraform("tofu", "*.tf", "*.tofu", lock_marker='provider "registry.opentofu.org/')
TERRAFORM = _terraform("terraform", "*.tf")
# OpenTofu first: it is the one with a marker, and Terraform takes any other lock file.
_LOCKERS = (UV, NPM, OPENTOFU, TERRAFORM)


def locker_for(manifest: str) -> Locker | None:
    """Return the package manager that reads a manifest of this file name, if this tool has one."""
    return next((one for one in _LOCKERS if one.reads(manifest)), None)


def owner_of(lock_file: Path, manifest: str) -> Locker:
    """Return the tool whose lock file this is, among those that read the manifest."""
    text = lock_file.read_text(encoding="utf-8", errors="replace")
    readers = [locker for locker in _LOCKERS if locker.reads(manifest)]
    marked = (one for one in readers if one.lock_marker and one.lock_marker in text)
    return next(marked, readers[-1])


def lock_file_names() -> frozenset[str]:
    """Return the names of the lock files this tool can refresh."""
    return frozenset(locker.lock_file for locker in _LOCKERS)


def _paths_from(lock_file: str, paths: Iterable[str]) -> set[str]:
    """Return *paths*, relative to the directory of *lock_file*, from the root, if under it."""
    found = {posixpath.normpath(posixpath.join(directory_of(lock_file), path)) for path in paths}
    return {path for path in found if path != ".." and not path.startswith(("../", "/"))}
