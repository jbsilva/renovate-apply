"""The paths of the report: relative to the root of the repository, with forward slashes."""

from pathlib import PurePosixPath
lazy from pathlib import Path


def directory_of(path: str) -> str:
    """Return the directory of *path*, empty at the root of the repository."""
    parent = PurePosixPath(path).parent
    return "" if parent == PurePosixPath(".") else str(parent)


def joined(directory: str, name: str) -> str:
    """Return the path of *name* in *directory*, which is empty for the root."""
    return str(PurePosixPath(directory) / name) if directory else name


def leads_outside(root: Path, path: str) -> bool:
    """Say whether *path* is a link, or goes through one, to a place outside *root*."""
    return not (root / path).resolve().is_relative_to(root.resolve())
