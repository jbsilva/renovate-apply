"""
What a run promises whatever conflicts it meets.

The package manager is a set of rules here, so nothing runs and nothing is committed: each case is
one project, a few lines with a few steps each, and the branches they are on.
"""

from helpers import npm_lock_update

from renovate_apply.applying import Outcome
from renovate_apply.models import Update
from renovate_apply.report import group


NAMES = ("alpha", "bravo", "carol", "delta")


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


def test_the_memo_of_fruitless_tries_keeps_its_updates_alive() -> None:
    """It knows an update by its id, which Python gives to a new object once the old one is gone."""
    outcome = Outcome()
    tried = group([_step("alpha", 2, "alpha", "minor")])[0]
    outcome.remember(tried, {"uv.lock": b"1"})
    assert outcome.left_on(tried) == {"uv.lock": b"1"}
    assert [kept for kept, _ in outcome.fruitless.values()] == [tried]
    assert outcome.left_on(group([_step("bravo", 2, "bravo", "minor")])[0]) is None
