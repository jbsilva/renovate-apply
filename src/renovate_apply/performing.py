"""
Take the groups of a run in turn, then try again what did not lock.

An update can need one from another branch, or be stuck behind a smaller step of its own line. Both
are only known once every group has had its turn.
"""

from dataclasses import replace
lazy from collections.abc import Iterable, Sequence

from renovate_apply.applying import attempt
from renovate_apply.models import Held
from renovate_apply.report import gather, group, held_collision
from renovate_apply.run import err, ids
lazy from renovate_apply.models import Group, Update
lazy from renovate_apply.run import Outcome, Run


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
        attempt(run, one, outcome)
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
        attempt(run, one, outcome)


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
            waiting = ids(held.update for held in outcome.waiting)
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
        steps += [(update, step) for update, step in read if id(update) not in ids(more)]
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
    attempt(run, gather([step for _, step in steps]), outcome)
    left = ids(held.update for held in outcome.waiting)
    lost = ids(outcome.lost)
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
        (onto := update.onto) is not None and id(onto) in ids(past) and _line(onto) == _line(update)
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


def _each_once(updates: Iterable[Update]) -> list[Update]:
    """Return *updates* without repeats of the same one, in order."""
    return list({id(update): update for update in updates}.values())
