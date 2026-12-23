"""
Apply one group: make its edits, refresh the lock files, commit.

An update that cannot be applied leaves its group, and the rest of the group goes in.
"""

lazy from collections.abc import Sequence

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
from renovate_apply.report import HELD_NO_SOLUTION, gather, held_rebased
from renovate_apply.run import Mode, err, ids, out
from renovate_apply.solving import Solution, parts_of, solve
lazy from renovate_apply.models import Group
lazy from renovate_apply.run import Outcome, Run
lazy from renovate_apply.solving import Part


NOTHING_LEFT = "no file changed, so there is nothing to commit"


def attempt(run: Run, one: Group, outcome: Outcome) -> None:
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
        lost = ids(held.update for held in outcome.waiting) | ids(outcome.lost)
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
    chosen = ids(*part for part in parts)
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
