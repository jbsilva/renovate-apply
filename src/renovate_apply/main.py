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
from pathlib import Path
from typing import Annotated, NamedTuple

from cyclopts import App, Parameter

from renovate_apply import __version__
from renovate_apply.config import repository_defaults
from renovate_apply.errors import RenovateApplyError
from renovate_apply.files import repeats_of
from renovate_apply.git import require_clean, require_repository, tracked_named
from renovate_apply.lockers import lock_file_names
from renovate_apply.maintenance import Maintenance, maintain_lock_files
from renovate_apply.messages import DEFAULT_PREFIX
from renovate_apply.models import Held
from renovate_apply.performing import perform
from renovate_apply.report import (
    chain_branches,
    group,
    held_collision,
    held_repeat,
    package_files,
    problems,
    read_updates,
    split,
    split_collisions,
)
from renovate_apply.run import Mode, Run, err, out
from renovate_apply.scan import scan
lazy from renovate_apply.models import Group


app = App(
    name="renovate-apply",
    version=__version__,
    help=__doc__,
    # Per-repository defaults live under [tool.renovate-apply] in the pyproject.toml of the
    # repository being updated, so a project that writes "build(deps):" never has to say so twice.
    config=repository_defaults(),
)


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
        plan = _plan(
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
    drafts: dict[str, str] | None = {} if mode is Mode.DRY_RUN else None
    run = Run(root, prefix, mode, lock=lock, lock_files=plan.lock_files, drafts=drafts)
    outcome = perform(run, plan.groups)
    total, failed, applied = len(plan.groups), outcome.failed, outcome.applied
    if lock_maintenance and lock and not outcome.stopped:
        result = maintain_lock_files(run, plan.package_files)
        total += result is not Maintenance.NOTHING
        applied += result is Maintenance.APPLIED
        failed += result is Maintenance.FAILED
    _report_held([*plan.held, *outcome.held])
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


class _Plan(NamedTuple):
    """What to do with what the scan found."""

    groups: list[Group]
    held: list[Held]
    package_files: list[tuple[str, str]]
    """Every package file Renovate found, after the manager that found it."""

    lock_files: tuple[str, ...]
    """Every lock file that git tracks and this run may refresh."""


def _plan(  # noqa: PLR0913 - one argument per switch the command was given
    root: Path,
    *,
    major: bool,
    lock: bool,
    committing: bool,
    skip: list[str],
    renovate_version: str | None,
    token: str | None,
) -> _Plan:
    """Check the working copy, run the scan, and return what to do with what came back."""
    require_repository(root)
    if committing:
        require_clean(root)
    lock_files = tracked_named(root, lock_file_names()) if lock else ()

    err.print(f"renovate-apply: scanning {root} ...", style="dim")
    report = scan(root, version=renovate_version, token=token)
    if committing:
        require_clean(root)  # again: the scan takes long enough for somebody to go on working
    for problem in problems(report):
        err.print(f"renovate-apply: renovate reported: {problem}", style="yellow")

    updates, collisions = split_collisions(read_updates(report))
    to_apply, held = split(
        updates, with_major=major, skip=skip, lock=lock, tracked=lock_files.__contains__
    )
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
    return _Plan(group(rebased, order), held, package_files(report), lock_files)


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
