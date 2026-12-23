"""
Find the updates of a group that lock, when the group as a whole does not.

One update that conflicts with another dependency makes the package manager refuse the whole
manifest, and with it every update that shares the commit. The package manager is the only one that
knows which updates conflict, so this asks it again with fewer of them, and halves what fails until
the updates that cannot be locked are alone.
"""

import re
from dataclasses import dataclass
from itertools import combinations
lazy from collections.abc import Callable, Iterable, Sequence

from renovate_apply.placing import name_key
lazy from renovate_apply.errors import NoSolutionError
lazy from renovate_apply.models import Update


# The words a pre-commit hook's repository adds to the name of the tool it runs.
_HOOK_WORDS = frozenset({"pre", "commit", "mirror", "mirrors"})

type Part = tuple[Update, ...]
# Locks the parts and undoes it: returns None when they lock, else what the package manager said.
type Attempt = Callable[[Sequence[Part]], NoSolutionError | None]


@dataclass(frozen=True, slots=True)
class Solution:
    """The parts that lock together, and the ones left out with the reason for each."""

    kept: list[Part]
    left: list[tuple[Part, NoSolutionError]]


def parts_of(updates: Sequence[Update]) -> list[Part]:
    """
    Split *updates* into the smallest parts that may be applied without the others.

    Two uses of one dependency move together, since a manifest that asks for two versions of it
    never locks. So do a package and the pre-commit hook of the same tool, or its image at the same
    version: a repository that groups them wants one version of both.
    """
    parts: list[Part] = []
    for update in updates:
        mine = [part for part in parts if any(_move_together(update, other) for other in part)]
        merged = (*(*part for part in mine), update)
        if not mine:
            parts.append(merged)
            continue
        at = _index(parts, mine[0])
        parts[at] = merged
        parts = [part for part in parts if not any(part is one for one in mine[1:])]
    return parts


def solve(
    fixed: Sequence[Part],
    movable: Sequence[Part],
    attempt: Attempt,
    whole: NoSolutionError,
) -> Solution:
    """
    Return which of *movable* lock together, on top of *fixed*, which no lock file depends on.

    *whole* is why all of them together do not, which is what brought the caller here.

    No update that is left out can be added on its own. When two updates exclude each other, the one
    the report lists first is kept.
    """
    kept: frozenset[int] = frozenset()
    left = tuple(range(len(movable)))
    search = _Search(fixed, movable, attempt, {frozenset(left): whole})
    while left:
        added = search.halve(kept, left) or search.combine(kept, left)
        if not added:
            break
        kept |= added
        left = tuple(index for index in left if index not in kept)
    return Solution(
        [*fixed, *(movable[index] for index in sorted(kept))],
        [(movable[index], error) for index in left if (error := search.error(kept | {index}))],
    )


@dataclass(slots=True)
class _Search:
    """The attempts made so far: each one runs the package manager, so none is made twice."""

    fixed: Sequence[Part]
    movable: Sequence[Part]
    attempt: Attempt
    tried: dict[frozenset[int], NoSolutionError | None]

    def error(self, chosen: frozenset[int]) -> NoSolutionError | None:
        """Return why the *chosen* parts do not lock, or None when they do."""
        if chosen not in self.tried:
            parts = [*self.fixed, *(self.movable[index] for index in sorted(chosen))]
            self.tried[chosen] = self.attempt(parts)
        return self.tried[chosen]

    def halve(self, kept: frozenset[int], some: Sequence[int]) -> frozenset[int]:
        """Return the parts of *some* that lock on top of *kept*, trying them all at once first."""
        if self.error(kept.union(some)) is None:
            return frozenset(some)
        if len(some) == 1:
            return frozenset()
        half = len(some) // 2
        first = self.halve(kept, some[:half])
        return first | self.halve(kept | first, some[half:])

    def combine(self, kept: frozenset[int], left: Sequence[int]) -> frozenset[int]:
        """
        Return parts of *left* that lock only together, such as two packages released in step.

        Tries all but one, then each pair, and not every combination: each try is a run of the
        package manager.
        """
        for size in dict.fromkeys((len(left) - 1, 2)):
            for some in combinations(left, size) if size > 1 else ():
                if self.error(kept.union(some)) is None:
                    return frozenset(some)
        return frozenset()


def _index(parts: Iterable[Part], wanted: Part) -> int:
    """Return where *wanted* itself is, not a part that only equals it."""
    return next(at for at, part in enumerate(parts) if part is wanted)


def _move_together(one: Update, other: Update) -> bool:
    """Say whether two updates move one dependency of a project, or one tool two managers read."""
    if one.manager != other.manager:
        # The redis client and the redis image share only a name, unless they share a version too.
        return (
            bool(_tool(one))
            and _tool(one) == _tool(other)
            and ("pre-commit" in {one.manager, other.manager} or _version(one) == _version(other))
        )
    return one.directory == other.directory and (
        name_key(one.dep_name, one.manager) == name_key(other.dep_name, other.manager)
    )


def _tool(update: Update) -> str:
    """Return the tool a name stands for: ruff for ruff and for astral-sh/ruff-pre-commit."""
    words = re.split(r"[-_.]+", update.dep_name.rpartition("/")[2].lower())
    return "-".join(word for word in words if word not in _HOOK_WORDS)


def _version(update: Update) -> str:
    """Return the version an update goes to, without the range or the v around it."""
    return (update.new_version or update.new_value or "").lstrip("^~<>=! v")
