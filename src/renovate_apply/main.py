"""
``renovate-apply``: make the updates Renovate finds, here, without a pull request.

Renovate can read a working copy. ``renovate --platform=local`` finds every pending update and
reports it. It cannot write one: the local platform turns the run into a lookup-only dry run as it
starts, so the run ends after the lookup, before the step that edits a file. No flag turns that off.

This is the other half. It runs that scan, reads the JSON report, and makes the replacement the
report describes for each update, which is the same text and the same template Renovate's own
managers use. Then it commits, one commit per group, grouped the way the repository's Renovate
configuration groups a pull request.

Nothing is pushed and nothing is deployed. Read the diff, then push.
"""

import sys
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Annotated
lazy from collections.abc import Iterable, Sequence

from cyclopts import App, Parameter
from rich.console import Console

from renovate_apply import __version__
from renovate_apply.config import repository_defaults
from renovate_apply.errors import (
    GitError,
    LockError,
    NoSolutionError,
    RenovateApplyError,
    ReplaceError,
)
from renovate_apply.files import apply_group, repeats_of, restore, snapshot
from renovate_apply.git import commit, is_tracked, require_clean, require_repository, stage
from renovate_apply.lockfiles import maintain, maintenance_targets, refresh, refreshed_with
from renovate_apply.messages import DEFAULT_PREFIX, body, message
from renovate_apply.models import Held
from renovate_apply.report import (
    HELD_NO_SOLUTION,
    chain_branches,
    gather,
    group,
    held_collision,
    held_rebased,
    held_repeat,
    package_files,
    problems,
    read_updates,
    split,
    split_collisions,
)
from renovate_apply.scan import scan
from renovate_apply.solving import Solution, parts_of, solve
lazy from renovate_apply.models import Group, Update
lazy from renovate_apply.solving import Part


app = App(
    name="renovate-apply",
    version=__version__,
    help=__doc__,
    # Per-repository defaults live under [tool.renovate-apply] in the pyproject.toml of the
    # repository being updated, so a project that writes "build(deps):" never has to say so twice.
    config=repository_defaults(),
)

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


@app.default
def apply_updates(  # noqa: PLR0913 - every argument is one switch of a single flat command
    directory: Path = Path(),
    *,
    dry_run: bool = False,
    # Named --commit so cyclopts derives the negative as --no-commit, which is what is typed.
    commit_each: Annotated[bool, Parameter(name="--commit")] = True,
    stage_each: Annotated[bool, Parameter(name="--stage")] = False,
    major: bool = False,
    lock: bool = True,
    lock_maintenance: bool = False,
    skip: list[str] | None = None,
    prefix: str = DEFAULT_PREFIX,
    renovate_version: str | None = None,
    # An env var so there is a way in that is not argv, which every process on the machine can read.
    token: Annotated[str | None, Parameter(env_var="GITHUB_TOKEN")] = None,
) -> None:
    """
    Apply the updates Renovate finds, one commit per group.

    Parameters
    ----------
    directory
        The top of the repository to update. Defaults to the current directory.
    dry_run
        Say what would change and write nothing.
    commit_each
        Commit each group as it is applied. ``--no-commit`` writes the files and stops, for one
        review of everything at once.
    stage_each
        Stage each group as it is applied, and commit nothing. Implies ``--no-commit``, and leaves
        the run's own edits in ``git diff --cached``, apart from anything else in the tree.
    major
        Include major updates, which are held back by default.
    lock
        Refresh the lock file beside an edited manifest, ``uv.lock`` for ``pyproject.toml`` and
        ``package-lock.json`` for ``package.json``, and commit the two together. A group the package
        manager finds no solution for is undone and held back.
        ``--no-lock`` leaves the lock file to you.
    lock_maintenance
        After the groups, move every dependency in each lock file to the newest version its
        manifest allows, in one more commit, as Renovate's lock file maintenance does. The report
        does not say whether the repository's configuration turns it on, so this asks.
    skip
        Hold a dependency back by name, as a glob, repeatable. This is how a repository keeps a
        dependency that its Renovate configuration sends to the dependency dashboard, which the
        report gives no way to see.
    prefix
        The first word of every commit subject. Match it to the repository's Renovate
        configuration: ``deps:`` for commitMessagePrefix, ``build(deps):`` for semantic commits.
    renovate_version
        The npm version of Renovate to run. Without this, a ``renovate`` already on PATH is used,
        and otherwise npx fetches the latest.
    token
        A GitHub token. ``GITHUB_TOKEN`` in the environment says the same thing without putting the
        token in argv or in the shell history. Without either, ``gh auth token`` is asked, and a run
        with no token at all is rate limited on everything it looks up on GitHub.
    """
    root = directory.resolve()
    mode = _mode(dry_run=dry_run, commit_each=commit_each, stage_each=stage_each)
    try:
        groups, held, found = _plan(
            root,
            major=major,
            lock=lock,
            committing=mode is Mode.COMMIT,
            skip=skip or [],
            renovate_version=renovate_version,
            token=token,
        )
    except RenovateApplyError as error:
        err.print(f"renovate-apply: {error}", style="red")
        raise SystemExit(1) from error
    run = _Run(root, prefix, mode, lock=lock, drafts={} if mode is Mode.DRY_RUN else None)
    outcome = _perform(run, groups)
    total, failed, applied = len(groups), outcome.failed, outcome.applied
    if lock_maintenance and lock and not outcome.stopped:
        result = _maintain(run, found)
        total += result is not _Maintenance.NOTHING
        applied += result is _Maintenance.APPLIED
        failed += result is _Maintenance.FAILED
    _report_held([*held, *outcome.waiting])
    _report_outcome(total=total, failed=failed, applied=applied, mode=mode)
    if failed:
        raise SystemExit(1)


def _mode(*, dry_run: bool, commit_each: bool, stage_each: bool) -> Mode:
    """Turn the three flags into one mode; the flag that does less wins."""
    if dry_run:
        return Mode.DRY_RUN
    if stage_each:
        return Mode.STAGE
    return Mode.COMMIT if commit_each else Mode.WRITE


def _plan(  # noqa: PLR0913 - one argument per switch the command was given
    root: Path,
    *,
    major: bool,
    lock: bool,
    committing: bool,
    skip: list[str],
    renovate_version: str | None,
    token: str | None,
) -> tuple[list[Group], list[Held], list[tuple[str, str]]]:
    """
    Check the working copy, run the scan, and return what to do with what came back.

    Returns the groups to apply, the updates held back, and every package file with its manager.
    """
    require_repository(root)
    if committing:
        require_clean(root)

    err.print(f"renovate-apply: scanning {root} ...", style="dim")
    report = scan(root, version=renovate_version, token=token)
    for problem in problems(report):
        err.print(f"renovate-apply: renovate reported: {problem}", style="yellow")

    updates, collisions = split_collisions(read_updates(report))
    tracked = partial(is_tracked, root)
    to_apply, held = split(updates, with_major=major, skip=skip, lock=lock, tracked=tracked)
    held += [Held(update, held_collision(first)) for update, first in collisions]
    repeats = repeats_of(root, to_apply)
    rebased, superseded, order = chain_branches(to_apply, repeats)
    # A repeat of a superseded update is reported with that collision, not as a repeat of it.
    collided = {id(update) for update, _ in superseded}
    held += [
        Held(update, held_repeat(first))
        for update, first in zip(to_apply, repeats, strict=True)
        if first is not None and id(update) not in collided
    ]
    held += [Held(update, held_collision(first)) for update, first in superseded]
    return group(rebased, order), held, package_files(report)


@dataclass(frozen=True, slots=True)
class _Run:
    """What every group of one run shares."""

    root: Path
    prefix: str
    mode: Mode
    lock: bool
    drafts: dict[str, str] | None
    """The texts a dry run would have written so far, by package file; None when it writes."""


@dataclass(slots=True)
class _Outcome:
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


def _perform(run: _Run, groups: list[Group]) -> _Outcome:
    """
    Apply each group in turn, as far as the run's mode says, and return what came of it.

    A group that cannot be applied is reported and passed over, and the groups after it are still
    applied. Each group is its own commit and its own set of files, so one of them failing says
    nothing about the rest, and losing the whole run to one stale dependency helps nobody.

    A git failure is the exception: it leaves that group staged, and the next commit would take it
    in under another message. The run stops there, and the groups not tried count as failed.
    """
    outcome = _Outcome()
    for index, one in enumerate(groups):
        _attempt(run, one, outcome)
        if outcome.stopped:
            _stop(groups[index + 1 :], outcome)
            return outcome
    _retry(run, outcome)
    return outcome


def _stop(rest: list[Group], outcome: _Outcome) -> None:
    """Say that the run stops before *rest*, and count them as failed."""
    if rest:
        err.print(f"renovate-apply: the run stops here. Groups not tried: {len(rest)}", style="red")
    outcome.fail(*one.updates for one in rest)


def _retry(run: _Run, outcome: _Outcome) -> None:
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


def _try_again(run: _Run, outcome: _Outcome, groups: list[Group]) -> None:
    """Take *groups* off the waiting list and try each again; what does not lock goes back on it."""
    for one in groups:
        if outcome.stopped:
            return
        outcome.waiting = [
            held for held in outcome.waiting if not any(held.update is mine for mine in one.updates)
        ]
        _attempt(run, one, outcome, again=True)


def _attempt(run: _Run, one: Group, outcome: _Outcome, *, again: bool = False) -> None:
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


def _editable(run: _Run, one: Group, parts: list[Part], outcome: _Outcome) -> list[Part]:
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


def _edit_error(run: _Run, one: Group, parts: Sequence[Part]) -> ReplaceError | None:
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


def _solve(run: _Run, one: Group, parts: list[Part], whole: NoSolutionError) -> Solution:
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


def _perform_group(run: _Run, one: Group) -> bool:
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


def _relock(run: _Run, one: Group, originals: dict[str, str]) -> tuple[str, ...]:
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


def _refresh(run: _Run, one: Group, package_files: Sequence[str]) -> tuple[str, ...]:
    """Refresh the lock files beside *package_files* for the updates of *one*."""
    lock_updates = [update for update in one.updates if update.is_lockfile_update]
    moved = [update for update in one.updates if not update.is_lockfile_update]
    # Renovate only sees lock files in the repository; an ignored one is no part of the commit.
    tracked = partial(is_tracked, run.root)
    return refresh(run.root, package_files, lock_updates, moved=moved, tracked=tracked)


class _Maintenance(Enum):
    """What lock file maintenance came to."""

    NOTHING = "no lock file to maintain"
    UNCHANGED = "every lock file is up to date"
    APPLIED = "applied"
    FAILED = "failed"


def _maintain(run: _Run, found: list[tuple[str, str]]) -> _Maintenance:
    """Run lock file maintenance as one more group, after the others, and say what came of it."""
    subject = f"{run.prefix} lock file maintenance".strip()
    tracked = partial(is_tracked, run.root)
    targets = maintenance_targets(run.root, found, tracked=tracked)
    if not targets:
        return _Maintenance.NOTHING
    if run.mode is Mode.DRY_RUN:
        _announce_maintenance("would apply  ", subject, targets)
        return _Maintenance.APPLIED
    try:
        changed = maintain(run.root, found, tracked=tracked)
        if not changed:
            _announce_maintenance("unchanged  ", subject, ())
            out.print(f"    {_Maintenance.UNCHANGED.value}", style="yellow")
            return _Maintenance.UNCHANGED
        _announce_maintenance("applied  ", subject, changed)
        if run.mode is Mode.STAGE:
            stage(run.root, changed)
        elif run.mode is Mode.COMMIT:
            commit(run.root, changed, [subject])
    except RenovateApplyError as error:
        err.print(f"renovate-apply: lock file maintenance: {error}", style="red")
        return _Maintenance.FAILED
    return _Maintenance.APPLIED


def _announce_maintenance(verb: str, subject: str, lock_files: tuple[str, ...]) -> None:
    """Print what lock file maintenance did, one lock file per line."""
    out.print(verb, style="dim", end="")
    out.print(subject, style="bold")
    for lock_file in lock_files:
        out.print(f"    {lock_file}  upgraded", style="dim")


def _report_held(held: list[Held]) -> None:
    """List what was found and deliberately left alone, each thing once."""
    if not held:
        return
    lines = dict.fromkeys(
        f"  {one.update.dep_name} -> {one.update.target} ({one.reason})" for one in held
    )
    out.print("\nHeld back:", style="bold")
    for line in lines:
        out.print(line)


def _report_outcome(*, total: int, failed: int, applied: int, mode: Mode) -> None:
    """Say what state the working copy is in now."""
    if failed:
        out.print(f"\n{failed} of {total} groups could not be applied in full.", style="red")
    if not applied:
        if not failed:
            out.print("Nothing to apply.")
        return
    out.print(f"\n{mode.value}", style="dim")


def main(argv: list[str] | None = None) -> None:
    """Console entry point: run the CLI over the given arguments, or over the real ones."""
    app(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":  # pragma: no cover - module entry point, not exercised by tests
    main()
