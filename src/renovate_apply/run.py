"""The state of one run: what every group shares, and what became of each update so far."""

from dataclasses import dataclass, field
from enum import Enum
lazy from collections.abc import Iterable, Mapping
lazy from pathlib import Path

from rich.console import Console

from renovate_apply.models import Held
from renovate_apply.report import HELD_NO_SOLUTION
lazy from renovate_apply.models import Group, Update
lazy from renovate_apply.solving import Part


# markup off because an image tag or a version can hold square brackets, and rich would read those
# as style tags. soft_wrap off-loads wrapping to the terminal, so a long path or a long error stays
# one line and can be copied out of the scrollback whole.
out = Console(markup=False, highlight=False, soft_wrap=True)
err = Console(markup=False, highlight=False, soft_wrap=True, stderr=True)


class Mode(Enum):
    """How far each group goes once its edits are computed; each value is the run's last line."""

    DRY_RUN = "Nothing was written."
    WRITE = "Written, not committed. `git diff` to read it."
    STAGE = "Staged, not committed. `git diff --cached` to read it."
    COMMIT = "Committed. Nothing is pushed."


@dataclass(frozen=True, slots=True)
class Run:
    """What every group of one run shares."""

    root: Path
    prefix: str
    mode: Mode
    lock: bool
    lock_files: tuple[str, ...]
    """Every lock file that git tracks and this tool can refresh."""

    drafts: dict[str, str] | None
    """The texts a dry run would have written so far, by package file; None when it writes."""


@dataclass(slots=True)
class Outcome:
    """What became of the groups of one run."""

    applied: int = 0
    waiting: list[Held] = field(default_factory=list)
    """The updates that did not lock, and the ones rebased onto an update that was not applied."""

    overtaken: list[Held] = field(default_factory=list)
    """The updates that did not lock, and that a later step of the same line went past."""

    lost: list[Update] = field(default_factory=list)
    """The updates that failed."""

    unusable: list[Update] = field(default_factory=list)
    """The failed updates that the package manager could not process: a later step may do better."""

    explained: set[tuple[str, str, str]] = field(default_factory=set)
    """The updates that did not lock and whose reason was printed."""

    fruitless: dict[frozenset[int], tuple[Group, Mapping[str, bytes]]] = field(default_factory=dict)
    """
    What the files held when these updates were left, and none of them could be added.

    The group is kept because its updates are known by id, which a freed object gives to another.
    """

    stopped: bool = False
    """Whether git failed, which stops the run."""

    @property
    def held(self) -> list[Held]:
        """Return every update held back, with its reason."""
        return [*self.waiting, *self.overtaken]

    @property
    def failed(self) -> int:
        """Return how many of Renovate's branches have an update that failed."""
        return len({update.branch_name for update in self.lost})

    def remember(self, one: Group, files: Mapping[str, bytes]) -> None:
        """Note that no update of *one* could be added to what *files* hold."""
        self.fruitless[ids(one.updates)] = one, files

    def left_on(self, one: Group) -> Mapping[str, bytes] | None:
        """Return what the files held when no update of *one* could be added, if it was tried."""
        known = self.fruitless.get(ids(one.updates))
        return None if known is None else known[1]

    def fail(self, updates: Iterable[Update]) -> None:
        """Count *updates* as failed."""
        self.lost += updates

    def wait(self, updates: Iterable[Update], reason: str) -> None:
        """Hold *updates* back, to be tried again at the end of the run."""
        self.waiting += [Held(update, reason) for update in updates]

    def take(self, updates: Iterable[Update]) -> None:
        """Take *updates* off the waiting list, to try them."""
        mine = ids(updates)
        self.waiting = [held for held in self.waiting if id(held.update) not in mine]

    def missing(self, part: Part) -> Update | None:
        """Return an update that *part* is rebased onto and that is not in the tree, if any."""
        absent = ids([*self.lost, *(held.update for held in self.held)])
        return next((update.onto for update in part if id(update.onto) in absent), None)

    def unsolved(self) -> list[Update]:
        """Return the waiting updates that did not lock, without the ones waiting for another."""
        return [held.update for held in self.waiting if held.reason == HELD_NO_SOLUTION]


def ids(updates: Iterable[Update]) -> frozenset[int]:
    """Return which updates these are: two lines can hold equal ones."""
    return frozenset(map(id, updates))
