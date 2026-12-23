"""Finding the updates of a group that lock: what moves together, and what is left out."""

from collections.abc import Callable, Sequence

import pytest
from helpers import docker_update, hook_update, npm_lock_update

from renovate_apply.errors import LockError, NoSolutionError
from renovate_apply.models import Update
from renovate_apply.solving import Part, Solution, parts_of, solve


def _package(name: str, **overrides: object) -> Update:
    """Return an update of one line of pyproject.toml."""
    fields: dict[str, object] = {
        "manager": "pep621",
        "package_file": "pyproject.toml",
        "dep_name": name,
        "lock_files": ("uv.lock",),
        "is_lockfile_update": False,
    }
    fields.update(overrides)
    return npm_lock_update(**fields)


def _solve(names: str, locks: Callable[[set[str]], bool]) -> tuple[list[str], list[str], int]:
    """Solve for one part per letter of *names*, and count the runs of the package manager."""
    runs = 0

    def attempt(parts: Sequence[Part]) -> LockError | None:
        nonlocal runs
        runs += 1
        chosen = {update.dep_name for part in parts for update in part}
        return None if locks(chosen) else NoSolutionError("".join(sorted(chosen)))

    parts = [(_package(name),) for name in names]
    solution: Solution = solve(parts, attempt, NoSolutionError("whole"))
    kept = [part[0].dep_name for part in solution.kept]
    return kept, [part[0].dep_name for part, _ in solution.left], runs


@pytest.mark.parametrize("culprit", list("abcdefghijk"))
def test_one_conflict_leaves_out_only_itself(culprit: str) -> None:
    """Wherever the conflicting update sits, every other one is kept, in the report's order."""
    kept, left, runs = _solve("abcdefghijk", lambda chosen: culprit not in chosen)
    assert kept == [name for name in "abcdefghijk" if name != culprit]
    assert left == [culprit]
    assert runs <= 9


def test_two_updates_that_exclude_each_other_keep_the_first() -> None:
    """Either one locks alone, so the report's order decides."""
    kept, left, _ = _solve("abcd", lambda chosen: not {"b", "d"} <= chosen)
    assert (kept, left) == (["a", "b", "c"], ["d"])


@pytest.mark.parametrize("names", ["a x b z", "x a b z", "a z b x", "a x z b"])
def test_two_updates_that_need_each_other_are_kept_together(names: str) -> None:
    """Neither a nor b locks alone, and x and z never do, so only the pair can be found."""

    def locks(chosen: set[str]) -> bool:
        return not chosen & {"x", "z"} and ("a" in chosen) == ("b" in chosen)

    kept, left, _ = _solve(names.replace(" ", ""), locks)
    assert sorted(kept) == ["a", "b"]
    assert sorted(left) == ["x", "z"]


def test_a_family_named_in_the_errors_is_kept_together() -> None:
    """Three updates that need each other, among two that never lock: no pair would find them."""
    names = ["ng-core", "x", "ng-common", "y", "ng-router"]
    family = {"ng-core", "ng-common", "ng-router"}

    def attempt(parts: Sequence[Part]) -> LockError | None:
        chosen = {update.dep_name for part in parts for update in part}
        if chosen & {"x", "y"}:
            return NoSolutionError("capped")
        absent = sorted(family - chosen) if chosen else []
        return NoSolutionError(f"needs {absent[0]}==2") if absent else None

    solution = solve([(_package(name),) for name in names], attempt, NoSolutionError("whole"))
    assert {part[0].dep_name for part in solution.kept} == family


def test_many_updates_that_never_lock_are_not_tried_in_pairs() -> None:
    """Each try is a run of the package manager, so the search stays linear."""
    kept, left, runs = _solve("abcdefghijklmnopqrst", lambda _chosen: False)
    assert (kept, len(left)) == ([], 20)
    assert runs < 80


def test_an_update_that_needs_a_later_one_is_kept() -> None:
    """The first pass meets a before the c it needs, so what fails is tried again."""
    kept, left, _ = _solve(
        "abcd", lambda chosen: "d" not in chosen and ("a" not in chosen or "c" in chosen)
    )
    assert (kept, left) == (["a", "b", "c"], ["d"])


def test_each_update_left_out_has_its_own_reason() -> None:
    """The reason is for that update on top of the ones kept, not for the whole group."""

    def attempt(parts: Sequence[Part]) -> LockError | None:
        chosen = "".join(update.dep_name for part in parts for update in part)
        return NoSolutionError(chosen) if set(chosen) & {"b", "d"} else None

    solution = solve([(_package(name),) for name in "abcd"], attempt, NoSolutionError("whole"))
    assert [str(reason) for _, reason in solution.left] == ["abc", "acd"]


def test_two_uses_of_one_dependency_are_one_part() -> None:
    """A manifest that asks for two versions of one package never locks."""
    first, other, second = _package("PyYAML"), _package("ruff"), _package("pyyaml")
    assert parts_of([first, other, second]) == [(first, second), (other,)]


def test_one_dependency_of_two_projects_is_two_parts() -> None:
    """Each project has its own lock file, so one of them may move without the other."""
    here, there = _package("ruff"), _package("ruff", package_file="docs/pyproject.toml")
    assert parts_of([here, there]) == [(here,), (there,)]


@pytest.mark.parametrize(
    "hook",
    ["astral-sh/ruff-pre-commit", "pre-commit/mirrors-ruff", "ruff/ruff-pre-commit-mirror"],
)
def test_a_package_and_the_hook_of_the_same_tool_are_one_part(hook: str) -> None:
    """A repository that groups the two wants one version of both."""
    package, other = _package("ruff"), _package("faker")
    twin = hook_update(dep_name=hook)
    assert parts_of([package, other, twin]) == [(package, twin), (other,)]


def test_an_update_can_join_two_parts() -> None:
    """The hook is the twin of the package in both projects, so all three move together."""
    here, there = _package("ruff"), _package("ruff", package_file="docs/pyproject.toml")
    twin = hook_update(dep_name="astral-sh/ruff-pre-commit")
    assert parts_of([here, there, twin]) == [(here, there, twin)]


def test_a_name_made_of_hook_words_matches_no_other() -> None:
    """The pre-commit package is not the twin of every hook."""
    package = _package("pre-commit")
    hooks = hook_update(dep_name="pre-commit/pre-commit")
    image = docker_update()
    assert parts_of([package, hooks, image]) == [(package,), (hooks,), (image,)]


@pytest.mark.parametrize(("version", "together"), [("==2.0.0", True), ("==8.2.0", False)])
def test_a_package_and_an_image_move_together_only_to_one_version(
    version: str, *, together: bool
) -> None:
    """The redis client is not the redis server, though both are called redis."""
    client = _package("redis", new_value=version, new_version=None)
    image = docker_update(dep_name="docker.io/redis", new_value="v2.0.0")
    expected = [(client, image)] if together else [(client,), (image,)]
    assert parts_of([client, image]) == expected


def test_a_family_is_found_by_the_names_the_package_manager_normalizes() -> None:
    """The file says foo_a, and uv says foo-a."""
    names = ["foo_a", *"abcdefghijk", "foo_b"]
    family = {"foo_a", "foo_b"}

    def attempt(parts: Sequence[Part]) -> LockError | None:
        chosen = {update.dep_name for part in parts for update in part}
        if chosen <= family and len(chosen) != 1:
            return None
        return NoSolutionError("foo-a==2 needs foo-b==2" if chosen & family else "capped")

    solution = solve([(_package(name),) for name in names], attempt, NoSolutionError("whole"))
    assert {part[0].dep_name for part in solution.kept} == family


def test_a_name_inside_a_longer_name_is_not_named() -> None:
    """An error about @angular/core says nothing about core, which does not lock at all."""
    names = ["@angular/core", *"abcdefgh", "core", "@angular/common"]
    family = {"@angular/core", "@angular/common"}

    def attempt(parts: Sequence[Part]) -> LockError | None:
        chosen = {update.dep_name for part in parts for update in part}
        if chosen <= family and len(chosen) != 1:
            return None
        return NoSolutionError("peer @angular/common@2 from @angular/core@2. See the log.")

    solution = solve([(_package(name),) for name in names], attempt, NoSolutionError("whole"))
    assert {part[0].dep_name for part in solution.kept} == family
