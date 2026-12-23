"""The paths of the report: relative to the root of the repository, with forward slashes."""

from pathlib import PurePosixPath


def directory_of(path: str) -> str:
    """Return the directory of *path*, empty at the root of the repository."""
    parent = PurePosixPath(path).parent
    return "" if parent == PurePosixPath(".") else str(parent)


def joined(directory: str, name: str) -> str:
    """Return the path of *name* in *directory*, which is empty for the root."""
    return str(PurePosixPath(directory) / name) if directory else name
