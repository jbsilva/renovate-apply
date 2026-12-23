"""
Apply the groups of a run: make the edits, refresh the lock files, commit, and go on.

A run applies everything it can. An update that cannot be applied leaves its group, and the rest of
the group goes in. What did not lock is tried again once the other groups are in the tree.
"""

from dataclasses import dataclass, field
from enum import Enum
from functools import partial
lazy from collections.abc import Iterable, Sequence
lazy from pathlib import Path

from rich.console import Console

from renovate_apply.errors import (
    GitError,
    LockError,
    NoSolutionError,
    RenovateApplyError,
    ReplaceError,
)
from renovate_apply.files import apply_group, restore, snapshot
from renovate_apply.git import commit, is_tracked, stage
from renovate_apply.lockfiles import refresh, refreshed_with
from renovate_apply.messages import body, message
from renovate_apply.models import Held
from renovate_apply.report import (
    HELD_NO_SOLUTION,
    gather,
    group,
    held_rebased,
)
from renovate_apply.solving import Solution, parts_of, solve
lazy from renovate_apply.models import Group, Update
lazy from renovate_apply.solving import Part


# markup off because an image tag or a version can hold square brackets, and rich would read those
# as style tags. soft_wrap off-loads wrapping to the terminal, so a long path or a long error stays
# one line and can be copied out of the scrollback whole.
out = Console(markup=False, highlight=False, soft_wrap=True)


err = Console(markup=False, highlight=False, soft_wrap=True, stderr=True)


NOTHING_LEFT = "no file changed, so there is nothing to commit"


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
    drafts: dict[str, str] | None
    """The texts a dry run would have written so far, by package file; None when it writes."""


@dataclass(slots=True)
class Outcome:
    """What became of the groups of one run."""

    applied: int = 0
    waiting: list[Held] = field(default_factory=list)
    """The updates that did not lock, and the ones rebased onto an update that was not applied."""

    lost: list[Update] = field(default_factory=list)
    """The updates that failed."""

    stopped: bool = False
    """Whether git failed, which stops the run."""

    @property
    def failed(self) -> int:
        """Return how many of Renovate's branches have an update that failed."""
        return len({update.branch_name for update in self.lost})

    def fail(self, updates: Iterable[Update]) -> None:
        """Count *updates* as failed."""
        self.lost += updates

    def wait(self, updates: Iterable[Update], reason: str) -> None:
        """Hold *updates* back, to be tried again at the end of the run."""
        self.waiting += [Held(update, reason) for update in updates]

    def missing(self, part: Part) -> Update | None:
        """Return an update that *part* is rebased onto and that is not in the tree, if any."""
        absent = [*self.lost, *(held.update for held in self.waiting)]
        return next(
            (update.onto for update in part if any(update.onto is one for one in absent)),
            None,
        )


def perform(run: Run, groups: list[Group]) -> Outcome:
    """
    Apply each group in turn, as far as the run's mode says, and return what came of it.

    A group that cannot be applied is reported and passed over, and the groups after it are still
    applied. Each group is its own commit and its own set of files, so one of them failing says
    nothing about the rest, and losing the whole run to one stale dependency helps nobody.

    A git failure is the exception: it leaves that group staged, and the next commit would take it
    in under another message. The run stops there, and the groups not tried count as failed.
    """
    outcome = Outcome()
    for index, one in enumerate(groups):
        _attempt(run, one, outcome)
        if outcome.stopped:
            _stop(groups[index + 1 :], outcome)
            return outcome
    _retry(run, outcome)
    return outcome


def _stop(rest: list[Group], outcome: Outcome) -> None:
    """Say that the run stops before *rest*, and count them as failed."""
    if rest:
        err.print(f"renovate-apply: the run stops here. Groups not tried: {len(rest)}", style="red")
    outcome.fail(*one.updates for one in rest)


def _retry(run: Run, outcome: Outcome) -> None:
    """
    Try the updates that did not lock again, now that the other groups are in the tree.

    An update can need one from another branch: a plugin that allows the new major of its host, say.
    Each branch is tried on its own first, to stay one commit. What still does not lock is then
    tried across branches, because two updates can need each other.
    """
    moved = True
    while moved and outcome.waiting and not outcome.stopped:
        before = outcome.applied
        if before:
            _try_again(run, outcome, group([held.update for held in outcome.waiting]))
        unsolved = [held.update for held in outcome.waiting if held.reason == HELD_NO_SOLUTION]
        if outcome.applied == before and len({one.branch_name for one in unsolved}) > 1:
            _try_again(run, outcome, [gather(unsolved)])
        moved = outcome.applied > before


def _try_again(run: Run, outcome: Outcome, groups: list[Group]) -> None:
    """Take *groups* off the waiting list and try each again; what does not lock goes back on it."""
    for one in groups:
        if outcome.stopped:
            return
        outcome.waiting = [
            held for held in outcome.waiting if not any(held.update is mine for mine in one.updates)
        ]
        _attempt(run, one, outcome, again=True)


def _attempt(run: Run, one: Group, outcome: Outcome, *, again: bool = False) -> None:
    """
    Apply as much of one group as can be applied, and add what came of it to *outcome*.

    An update rebased onto one that was not applied is held back, since the text it looks for was
    never written. So is one that does not lock: the edit is sound, the dependency tree is not
    ready. When it is tried *again*, the reason has been printed already.

    An edit that cannot be made fails, and the rest of its group goes on.
    """
    parts: list[Part] = []
    for part in parts_of(one.updates):
        onto = outcome.missing(part)
        if onto is None:
            parts.append(part)
        else:
            outcome.wait(part, held_rebased(onto.branch_name))
    parts = _editable(run, one, parts, outcome)
    if not parts:
        return
    ready = _only(one, parts)
    try:
        try:
            changed = _perform_group(run, ready)
        except NoSolutionError as error:
            solution = _solve(run, ready, parts, error)
            if not again:
                _explain(message(ready, run.prefix)[0], solution, error)
            left = [*part for part, _ in solution.left]
            outcome.wait(left, HELD_NO_SOLUTION)
            kept = _only(ready, solution.kept)
            changed = bool(kept.updates) and _perform_group(run, kept)
    except RenovateApplyError as error:
        err.print(f"renovate-apply: {error}", style="red")
        outcome.stopped = isinstance(error, GitError)
        outcome.fail(ready.updates)
    else:
        outcome.applied += changed


def _editable(run: Run, one: Group, parts: list[Part], outcome: Outcome) -> list[Part]:
    """Return the parts whose edits can be made together, and fail the others."""
    sound: list[Part] = []
    for part in parts:
        error = _edit_error(run, one, [*sound, part])
        if error is None:
            sound.append(part)
            continue
        err.print(f"renovate-apply: {error}", style="red")
        fine = [update for update in part if _edit_error(run, one, [*sound, (update,)]) is None]
        if fine:
            names = ", ".join(dict.fromkeys(update.dep_name for update in fine))
            err.print(f"renovate-apply: left out with it, to move together: {names}", style="red")
        outcome.fail(part)
    return sound


def _edit_error(run: Run, one: Group, parts: Sequence[Part]) -> ReplaceError | None:
    """Return why the edits of *parts* cannot be made, trying them without writing a file."""
    try:
        apply_group(run.root, _only(one, parts), drafts=dict(run.drafts or {}))
    except ReplaceError as error:
        return error
    return None


def _explain(subject: str, solution: Solution, error: NoSolutionError) -> None:
    """Say which updates of a group do not lock, with the package manager's reason for each."""
    if solution.kept:
        names = ", ".join(dict.fromkeys(one.dep_name for part, _ in solution.left for one in part))
        reasons = "\n".join(dict.fromkeys(str(reason) for _, reason in solution.left))
        said = f"does not lock, so it goes in without {names}. {reasons}"
    else:
        said = f"does not lock, undone. {error}"
    err.print(f"renovate-apply: {subject} {said}", style="yellow")


def _solve(run: Run, one: Group, parts: list[Part], whole: NoSolutionError) -> Solution:
    """
    Find the parts of a group that lock together, leaving every file as it was.

    *whole* is what the package manager said about all of them.
    """
    root, tracked = run.root, partial(is_tracked, run.root)
    movable = [
        part
        for part in parts
        if refreshed_with(root, [update.package_file for update in part], tracked=tracked)
    ]
    fixed = [part for part in parts if not any(part is other for other in movable)]
    lock_files = refreshed_with(root, one.package_files, tracked=tracked)
    originals = snapshot(root, (*one.package_files, *lock_files))

    def attempt(chosen: Sequence[Part]) -> NoSolutionError | None:
        some = _only(one, chosen)
        try:
            apply_group(root, some)
            _refresh(run, some, one.package_files)
        except NoSolutionError as error:
            return error
        finally:
            restore(root, originals)
        return None

    if len(movable) > 1:
        unsolved = attempt(())
        if unsolved is not None:
            # The manifest does not lock as it is, so no update is to blame and no part can lock.
            return Solution([], [(part, unsolved) for part in parts])
    return solve(fixed, movable, attempt, whole)


def _only(one: Group, parts: Sequence[Part]) -> Group:
    """Return the group of *parts*, in the order *one* has their updates."""
    chosen = {id(update) for part in parts for update in part}
    return gather([update for update in one.updates if id(update) in chosen])


def _perform_group(run: Run, one: Group) -> bool:
    """Apply one group as the run's mode says, and return False when it had nothing to change."""
    root, mode = run.root, run.mode
    paragraphs = message(one, run.prefix)
    originals = snapshot(root, one.package_files)
    apply_group(root, one, drafts=run.drafts)
    if mode is Mode.DRY_RUN:
        _announce("would apply  ", one, paragraphs[0])
        return True
    # The lock file is refreshed before the commit, so the manifest and the lock file that matches
    # it are one commit, which is how Renovate's own pull request carries them.
    locks = _relock(run, one, originals) if run.lock else ()
    after = snapshot(root, one.package_files)
    changed = [*(name for name, text in after.items() if text != originals[name]), *locks]
    if not changed:
        # A lock file that did not match its manifest is put right by the first group to refresh
        # it, which can leave a later group that only asked for that same fix with nothing to add.
        _announce("unchanged  ", one, paragraphs[0])
        out.print(f"    {NOTHING_LEFT}", style="yellow")
        return False
    _announce("applied  ", one, paragraphs[0], locks)
    if mode is Mode.STAGE:
        stage(root, changed)
    elif mode is Mode.COMMIT:
        commit(root, changed, paragraphs)
    return True


def _announce(verb: str, one: Group, subject: str, locks: tuple[str, ...] = ()) -> None:
    """Print what happened to one group: its subject, each move, and each refreshed lock file."""
    out.print(verb, style="dim", end="")
    out.print(subject, style="bold")
    for line in body(one).splitlines():
        out.print(f"    {line}")
    for refreshed in locks:
        out.print(f"    {refreshed}  refreshed", style="dim")


def _relock(run: Run, one: Group, originals: dict[str, str]) -> tuple[str, ...]:
    """
    Refresh the lock files beside the edited manifests, or put the manifests back.

    A manifest left edited after its lock failed is one the next ``git commit`` refuses, through the
    repository's own lock file hook, long after this run has ended.
    """
    try:
        return _refresh(run, one, one.package_files)
    except LockError:
        restore(run.root, originals)
        raise


def _refresh(run: Run, one: Group, package_files: Sequence[str]) -> tuple[str, ...]:
    """Refresh the lock files beside *package_files* for the updates of *one*."""
    lock_updates = [update for update in one.updates if update.is_lockfile_update]
    moved = [update for update in one.updates if not update.is_lockfile_update]
    # Renovate only sees lock files in the repository; an ignored one is no part of the commit.
    tracked = partial(is_tracked, run.root)
    return refresh(run.root, package_files, lock_updates, moved=moved, tracked=tracked)
