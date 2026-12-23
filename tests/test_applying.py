"""
What a run promises whatever conflicts it meets.

The package manager is a set of rules here, so nothing runs and nothing is committed: each case is
one project, a few lines with a few steps each, and the branches they are on.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers import npm_lock_update

from renovate_apply import applying
from renovate_apply.applying import Mode, Outcome, Run, perform
from renovate_apply.errors import LockError, NoSolutionError
from renovate_apply.models import Update
from renovate_apply.report import chain_branches, group


type Versions = dict[str, int]
type Rule = Callable[[Versions], LockError | None]

NAMES = ("alpha", "bravo", "carol", "delta")
STEPS = ("patch", "minor", "major")


def _step(name: str, version: int, branch: str, update_type: str) -> Update:
    """Return the update of one line from 1 to *version*, as the report has it."""
    return npm_lock_update(
        manager="pep621",
        package_file="pyproject.toml",
        dep_name=name,
        current_value=">=1",
        new_value=f">={version}",
        new_version=None,
        new_digest=None,
        is_lockfile_update=False,
        update_type=update_type,
        branch_name=f"renovate/{branch}",
        neighbors=tuple(other for other in NAMES if other != name),
        dep_index=NAMES.index(name),
    )


def _text(versions: Versions) -> str:
    """Return a manifest that holds each name at its version."""
    return "".join(f'"{name}>={version}",\n' for name, version in versions.items())


def _versions(root: Path) -> Versions:
    """Return what the manifest holds now."""
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    return {name: int(version) for name, version in re.findall(r'"(\w+)>=(\d+)"', text)}


@dataclass
class Project:
    """A project on disk, and how many times its package manager ran."""

    root: Path
    refuses: Rule
    runs: int = 0

    def refresh(self, *_args: object, **_kwargs: object) -> tuple[str, ...]:
        """Stand in for the package manager."""
        self.runs += 1
        versions = _versions(self.root)
        error = self.refuses(versions)
        if error is not None:
            raise error
        (self.root / "uv.lock").write_text(_text(versions), encoding="utf-8")
        return ("uv.lock",)


def _run(
    project: Project, monkeypatch: pytest.MonkeyPatch, updates: Sequence[Update]
) -> tuple[Outcome, list[Update]]:
    """Apply *updates* to a project with every name at 1, and return what was planned."""
    for name in ("pyproject.toml", "uv.lock"):
        (project.root / name).write_text(_text(dict.fromkeys(NAMES, 1)), encoding="utf-8")
    monkeypatch.setattr(applying, "refresh", project.refresh)
    planned, _, order = chain_branches(updates)
    run = Run(project.root, "deps:", Mode.WRITE, lock=True, lock_files=("uv.lock",), drafts=None)
    return perform(run, group(planned, order)), planned


@pytest.mark.parametrize(
    "steps",
    [
        [("alpha", 2, "a"), ("alpha", 3, "b"), ("bravo", 3, "b")],
        [("alpha", 2, "a"), ("alpha", 3, "b"), ("bravo", 3, "c")],
        [("alpha", 2, "a"), ("alpha", 3, "b"), ("bravo", 2, "c"), ("bravo", 3, "d")],
    ],
    ids=["same branch", "another branch", "both have a step to leave out"],
)
def test_a_major_that_needs_its_companion_goes_in_without_the_minor(
    steps: list[tuple[str, int, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """React and react-dom lock only at one version, and a patch of either one is in the way."""

    def refuses(versions: Versions) -> LockError | None:
        apart = versions["alpha"] != versions["bravo"] or versions["alpha"] == 2
        return NoSolutionError("alpha and bravo") if apart else None

    updates = [_step(name, version, branch, STEPS[version - 1]) for name, version, branch in steps]
    outcome, _ = _run(Project(tmp_path, refuses), monkeypatch, updates)
    final = _versions(tmp_path)
    assert (final["alpha"], final["bravo"]) == (3, 3)
    assert outcome.waiting == []
    assert outcome.applied == 1


def test_a_major_goes_in_past_a_minor_that_does_not_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The minor is still reported as failed, and not as held."""

    def refuses(versions: Versions) -> LockError | None:
        return LockError("Failed to build alpha") if versions["alpha"] == 2 else None

    updates = [_step("alpha", 2, "a", "minor"), _step("alpha", 3, "b", "major")]
    outcome, planned = _run(Project(tmp_path, refuses), monkeypatch, updates)
    assert _versions(tmp_path)["alpha"] == 3
    assert outcome.lost == [planned[0]]
    assert outcome.held == []


def test_the_memo_of_fruitless_tries_keeps_its_updates_alive() -> None:
    """It knows an update by its id, which Python gives to a new object once the old one is gone."""
    outcome = Outcome()
    tried = group([_step("alpha", 2, "alpha", "minor")])[0]
    outcome.remember(tried, {"uv.lock": b"1"})
    assert outcome.left_on(tried) == {"uv.lock": b"1"}
    assert [kept for kept, _ in outcome.fruitless.values()] == [tried]
    assert outcome.left_on(group([_step("bravo", 2, "bravo", "minor")])[0]) is None
