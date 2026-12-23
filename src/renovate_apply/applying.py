"""
Apply the groups of a run: make the edits, refresh the lock files, commit, and go on.

A run applies everything it can. An update that cannot be applied leaves its group, and the rest of
the group goes in. What did not lock is tried again once the other groups are in the tree.
"""

from dataclasses import dataclass, field, replace
from enum import Enum
lazy from collections.abc import Iterable, Mapping, Sequence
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
from renovate_apply.git import commit, stage
from renovate_apply.lockfiles import decided_by, refresh, refreshed_with
from renovate_apply.messages import body, message
from renovate_apply.models import Held
from renovate_apply.report import (
    HELD_NO_SOLUTION,
    gather,
    group,
    held_collision,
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
        self.fruitless[_ids(one.updates)] = one, files

    def left_on(self, one: Group) -> Mapping[str, bytes] | None:
        """Return what the files held when no update of *one* could be added, if it was tried."""
        known = self.fruitless.get(_ids(one.updates))
        return None if known is None else known[1]

    def fail(self, updates: Iterable[Update]) -> None:
        """Count *updates* as failed."""
        self.lost += updates

    def wait(self, updates: Iterable[Update], reason: str) -> None:
        """Hold *updates* back, to be tried again at the end of the run."""
        self.waiting += [Held(update, reason) for update in updates]

    def take(self, updates: Iterable[Update]) -> None:
        """Take *updates* off the waiting list, to try them."""
        mine = _ids(updates)
        self.waiting = [held for held in self.waiting if id(held.update) not in mine]

    def missing(self, part: Part) -> Update | None:
        """Return an update that *part* is rebased onto and that is not in the tree, if any."""
        absent = _ids([*self.lost, *(held.update for held in self.held)])
        return next((update.onto for update in part if id(update.onto) in absent), None)

    def unsolved(self) -> list[Update]:
        """Return the waiting updates that did not lock, without the ones waiting for another."""
        return [held.update for held in self.waiting if held.reason == HELD_NO_SOLUTION]


def perform(run: Run, groups: list[Group]) -> Outcome:
    """
    Apply each group in turn, as far as the run's mode says, and return what came of it.

    An update that cannot be applied is reported and passed over. The rest of its group and the
    groups after it are still applied: losing the whole run to one stale dependency helps nobody.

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
    tried across branches, because two updates can need each other, and last without the step before
    it on the same line.
    """
    moved = True
    while moved and outcome.waiting and not outcome.stopped:
        before = outcome.applied
        for one in group([held.update for held in outcome.waiting]):
            _try_again(run, one, outcome)
        unsolved = outcome.unsolved()
        if outcome.applied == before and len({one.branch_name for one in unsolved}) > 1:
            _try_again(run, gather(unsolved), outcome)
        if outcome.applied == before:
            _step_over(run, outcome)
        moved = outcome.applied > before


def _try_again(run: Run, one: Group, outcome: Outcome) -> None:
    """Take a waiting group off the list and try it; what still cannot be applied goes back on."""
    if not outcome.stopped:
        outcome.take(one.updates)
        _attempt(run, one, outcome)


def _step_over(run: Run, outcome: Outcome) -> None:
    """
    Try a later step of a line from what the line holds, when the steps before it did not lock.

    The furthest step is tried first, and the first one that locks leaves the others behind. Each
    branch is tried on its own, then together with what waits on the other branches.
    """
    branches = group([held.update for held in outcome.waiting])
    for joint in (False, True):
        for one in reversed(branches):
            before = outcome.applied
            # The try before this one can have failed some of them for good.
            waiting = _ids(held.update for held in outcome.waiting)
            mine = [update for update in one.updates if id(update) in waiting]
            steps, skipped = _steps(mine, outcome, joint=joint)
            if skipped and not outcome.stopped:
                _try_steps(run, steps, skipped, outcome)
            if outcome.applied > before:
                return


def _steps(
    updates: Sequence[Update], outcome: Outcome, *, joint: bool
) -> tuple[list[tuple[Update, Update]], list[Update]]:
    """
    Return each of *updates* with how it reads without the steps before it, and those steps.

    When *joint*, the furthest step of every other line that waits is added.
    """
    past = [*(held.update for held in outcome.waiting), *outcome.unusable]
    skipped: list[Update] = []
    steps = [(update, _without(update, past, skipped)) for update in updates]
    if joint:
        lines = {_line(update) for update in updates}
        others = [held.update for held in outcome.waiting if _line(held.update) not in lines]
        more: list[Update] = []
        read = [(update, _without(update, past, more)) for update in others]
        steps += [(update, step) for update, step in read if id(update) not in _ids(more)]
        skipped += more
    return steps, skipped


def _try_steps(
    run: Run,
    steps: list[tuple[Update, Update]],
    skipped: list[Update],
    outcome: Outcome,
) -> None:
    """Try *steps*, then put what was not applied back as the update it was."""
    mine = {id(held.update): held for held in outcome.waiting}
    outcome.take(update for update, _ in steps)
    _attempt(run, gather([step for _, step in steps]), outcome)
    left = _ids(held.update for held in outcome.waiting)
    lost = _ids(outcome.lost)
    original = {id(step): update for update, step in steps}
    outcome.lost = [original.get(id(one), one) for one in outcome.lost]
    outcome.unusable = [original.get(id(one), one) for one in outcome.unusable]
    for update, step in steps:
        if id(step) in left:
            # Back to waiting for the step before it, which may still be applied.
            outcome.take([step])
            outcome.waiting.append(mine[id(update)])
        elif id(step) not in lost:
            past = [one for one in skipped if _line(one) == _line(step) and id(one) in mine]
            outcome.take(past)
            outcome.overtaken += [Held(one, held_collision(step)) for one in _each_once(past)]


def _without(update: Update, past: Sequence[Update], skipped: list[Update]) -> Update:
    """
    Return *update* as it reads without the steps before it that are in *past*.

    The steps left out are added to *skipped*. A step that another manager writes is not left out:
    its text is not the text this manager looks for.
    """
    while (
        (onto := update.onto) is not None
        and id(onto) in _ids(past)
        and _line(onto) == _line(update)
    ):
        skipped.append(onto)
        update = replace(
            update,
            current_value=onto.current_value,
            current_digest=onto.current_digest,
            replace_string=onto.replace_string,
            onto=onto.onto,
        )
    return update


def _line(update: Update) -> tuple[object, ...]:
    """Return which line of a file this is a step of, as one manager found it."""
    return update.manager, update.package_file, update.dep_name, update.dep_index


def _attempt(run: Run, one: Group, outcome: Outcome) -> None:
    """
    Apply as much of one group as can be applied, and add what came of it to *outcome*.

    An update rebased onto one that was not applied is held back, since the text it looks for was
    never written. So is one that does not lock: the edit is sound, the dependency tree is not
    ready. An edit that cannot be made fails, and the rest of its group goes on.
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
    tried = outcome.left_on(ready)
    if tried is not None and tried == _deciding(run, ready):
        outcome.wait(ready.updates, HELD_NO_SOLUTION)
        return
    try:
        try:
            changed = _perform_group(run, ready)
        except LockError as error:
            solution = _solve(run, ready, parts, error)
            _explain(run, ready, solution, outcome)
            kept = _only(ready, solution.kept)
            changed = bool(kept.updates) and _perform_group(run, kept)
            unsolved = [part for part, why in solution.left if isinstance(why, NoSolutionError)]
            if unsolved:
                left = _only(ready, unsolved)
                outcome.remember(left, _deciding(run, left))
    except RenovateApplyError as error:
        err.print(f"renovate-apply: {error}", style="red")
        outcome.stopped = isinstance(error, GitError)
        lost = _ids(held.update for held in outcome.waiting) | _ids(outcome.lost)
        outcome.fail(update for update in ready.updates if id(update) not in lost)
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


def _explain(run: Run, one: Group, solution: Solution, outcome: Outcome) -> None:
    """
    Hold back what does not lock, fail what the package manager could not process, and say why.

    A reason printed before is not printed again.
    """
    subject = message(one, run.prefix)[0]
    held = [(part, why) for part, why in solution.left if isinstance(why, NoSolutionError)]
    failed = [(part, why) for part, why in solution.left if not isinstance(why, NoSolutionError)]
    outcome.wait((*part for part, _ in held), HELD_NO_SOLUTION)
    outcome.fail(*part for part, _ in failed)
    outcome.unusable += (*part for part, _ in failed)
    new = {
        (update.package_file, update.dep_name, update.target) for part, _ in held for update in part
    }
    if new - outcome.explained:
        said = f"so it goes in without {_names(held)}" if solution.kept else "undone"
        reasons = _reasons(held)
        err.print(f"renovate-apply: {subject} does not lock, {said}. {reasons}", style="yellow")
        outcome.explained |= new
    if failed:
        err.print(
            f"renovate-apply: {subject}: could not lock {_names(failed)}. {_reasons(failed)}",
            style="red",
        )


def _names(left: Sequence[tuple[Part, LockError]]) -> str:
    """Return the names of the updates left out, each once."""
    return ", ".join(dict.fromkeys(update.dep_name for part, _ in left for update in part))


def _reasons(left: Sequence[tuple[Part, LockError]]) -> str:
    """Return what the package manager said about the updates left out, each reason once."""
    return "\n".join(dict.fromkeys(str(reason) for _, reason in left))


def _solve(run: Run, one: Group, parts: list[Part], whole: LockError) -> Solution:
    """
    Find the parts of a group that lock, one lock file at a time, leaving every file as it was.

    *whole* is what the package manager said about all of them. A part that no lock file depends on
    is always kept.
    """
    kept: list[Part] = []
    left: list[tuple[Part, LockError]] = []
    fixed, clusters = _by_lock_file(run, parts)
    for cluster in clusters:
        found = _solve_cluster(run, one, cluster, whole if len(clusters) == 1 else None)
        kept += found.kept
        left += found.left
    return Solution([*fixed, *kept], left)


def _by_lock_file(run: Run, parts: list[Part]) -> tuple[list[Part], list[list[Part]]]:
    """Return the parts that no lock file depends on, and the others, together if they share one."""
    fixed: list[Part] = []
    clusters: list[tuple[set[str], list[Part]]] = []
    for part in parts:
        lock_files = set(_lock_files(run, [update.package_file for update in part]))
        if not lock_files:
            fixed.append(part)
            continue
        shared = [cluster for cluster in clusters if cluster[0] & lock_files]
        clusters = [cluster for cluster in clusters if not cluster[0] & lock_files]
        merged = [*some for _, some in shared]
        clusters.append((lock_files.union(*(files for files, _ in shared)), [*merged, part]))
    return fixed, [some for _, some in clusters]


def _solve_cluster(run: Run, one: Group, parts: list[Part], whole: LockError | None) -> Solution:
    """Find which of *parts*, which share a lock file, lock together."""
    all_of_them = _only(one, parts)
    originals = _state(run, all_of_them)

    def attempt(chosen: Sequence[Part]) -> LockError | None:
        some = _only(one, chosen)
        try:
            apply_group(run.root, some)
            _refresh(run, some, some.package_files or all_of_them.package_files)
        except LockError as error:
            return error
        finally:
            restore(run.root, originals)
        return None

    error = whole or attempt(parts)
    if error is None:
        return Solution(parts, [])
    if len(parts) == 1:
        return Solution([], [(parts[0], error)])
    before = attempt(())
    if not any(isinstance(one, NoSolutionError) for one in (error, before)) and before is not None:
        # The package manager does not run at all, so asking it about each update tells nothing.
        return Solution([], [(part, error) for part in parts])
    return solve(parts, attempt, error, combine=before is None)


def _state(run: Run, one: Group) -> dict[str, str]:
    """Return what the package files of a group and their lock files hold now."""
    return snapshot(run.root, (*one.package_files, *_lock_files(run, one.package_files)))


def _deciding(run: Run, one: Group) -> dict[str, bytes]:
    """Return what every file that decides whether a group locks holds now."""
    if not run.lock:
        return {}
    files = decided_by(run.root, one.package_files, known=run.lock_files)
    return {file: (run.root / file).read_bytes() for file in files}


def _lock_files(run: Run, package_files: Sequence[str]) -> tuple[str, ...]:
    """Return the lock files that a change to *package_files* refreshes."""
    if not run.lock:
        return ()
    found = refreshed_with(run.root, package_files, known=run.lock_files)
    # Renovate only sees lock files in the repository; an ignored one is no part of the commit.
    return tuple(lock_file for lock_file in found if lock_file in run.lock_files)


def _only(one: Group, parts: Sequence[Part]) -> Group:
    """Return the group of *parts*, in the order *one* has their updates."""
    chosen = _ids(*part for part in parts)
    return gather([update for update in one.updates if id(update) in chosen])


def _each_once(updates: Iterable[Update]) -> list[Update]:
    """Return *updates* without repeats of the same one, in order."""
    return list({id(update): update for update in updates}.values())


def _ids(updates: Iterable[Update]) -> frozenset[int]:
    """Return which updates these are: two lines can hold equal ones."""
    return frozenset(map(id, updates))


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
    repository's own lock file hook, long after this run has ended. Ctrl-C puts them back too.
    """
    try:
        return _refresh(run, one, one.package_files)
    except BaseException:
        restore(run.root, originals)
        raise


def _refresh(run: Run, one: Group, package_files: Sequence[str]) -> tuple[str, ...]:
    """Refresh the lock files beside *package_files* for the updates of *one*."""
    lock_updates = [update for update in one.updates if update.is_lockfile_update]
    moved = [update for update in one.updates if not update.is_lockfile_update]
    return refresh(
        run.root,
        package_files,
        lock_updates,
        moved=moved,
        tracked=run.lock_files.__contains__,
        known=run.lock_files,
    )
