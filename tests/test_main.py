"""The command itself, over a real repository, with the scan replaced by a report."""

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import (
    WORKFLOW,
    docker_update,
    git,
    hook_update,
    npm_lock_update,
    report_for,
    run_cli,
    wrangler_updates,
)

from renovate_apply import (
    applying,
    lockfiles,
    main as main_module,
    maintenance,
    programs,
)
from renovate_apply.applying import NOTHING_LEFT
from renovate_apply.errors import LockError, NoSolutionError
from renovate_apply.models import Update
from renovate_apply.report import HELD_NO_SOLUTION


def given_report(monkeypatch: pytest.MonkeyPatch, *updates: Update) -> None:
    """Replace the Renovate run with a report holding *updates*, so no network is needed."""
    report = report_for(*updates)
    monkeypatch.setattr(main_module, "scan", lambda *_args, **_kwargs: report)


def subjects(repo: Path) -> list[str]:
    """Return the commit subjects on the branch, newest last."""
    log = git(repo, "log", "--reverse", "--pretty=%s").stdout.strip()
    return log.splitlines()


def test_applies_and_commits_one_group_per_branch(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The images and the hook revs are two Renovate branches, so they are two commits."""
    given_report(monkeypatch, docker_update(), hook_update())
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[1:] == [
        "deps: update ghcr.io/atuinsh/atuin to 18.22.0",
        "deps: update crate-ci/typos to v0.16.9",
    ]
    compose = (repo / "stack" / "compose.yaml").read_text(encoding="utf-8")
    hooks = (repo / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "atuin:18.22.0@sha256:cccc" in compose
    assert "typos\n    rev: v0.16.9" in hooks
    assert git(repo, "status", "--porcelain").stdout == ""


def test_dry_run_changes_nothing_at_all(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry run is for reading: no file written, no commit made."""
    before = (repo / "stack" / "compose.yaml").read_text(encoding="utf-8")
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo), "--dry-run") == 0

    assert (repo / "stack" / "compose.yaml").read_text(encoding="utf-8") == before
    assert len(subjects(repo)) == 1


def test_no_commit_leaves_the_edits_to_be_read(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One review of everything at once: the files move, git does not."""
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo), "--no-commit") == 0

    assert "atuin:18.22.0" in (repo / "stack" / "compose.yaml").read_text(encoding="utf-8")
    assert len(subjects(repo)) == 1
    assert git(repo, "status", "--porcelain").stdout.strip().endswith("stack/compose.yaml")


def test_refuses_to_commit_on_a_dirty_working_copy(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A commit takes the whole index, so a tracked change stops the run before the scan."""
    (repo / ".pre-commit-config.yaml").write_text("half done\n", encoding="utf-8")
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo)) == 1
    assert "working copy has changes" in capsys.readouterr().err


def test_an_untracked_file_does_not_stop_the_run(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing untracked reaches a commit, so a scratch file in the tree is not in the way."""
    (repo / "notes.txt").write_text("in progress\n", encoding="utf-8")
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[1:] == ["deps: update ghcr.io/atuinsh/atuin to 18.22.0"]
    assert git(repo, "status", "--porcelain").stdout.strip() == "?? notes.txt"


def test_prints_the_names_of_a_group_aligned_as_in_its_commit_body(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The terminal lists the moves of a group the way git show will."""
    postgres = docker_update(
        dep_name="postgres",
        update_type="digest",
        current_value="18-alpine",
        new_value="18-alpine",
        current_digest="sha256:bbbb",
        new_digest="sha256:dddd",
        replace_string="postgres:18-alpine@sha256:bbbb",
    )
    given_report(monkeypatch, docker_update(), postgres)
    assert run_cli(str(repo)) == 0

    output = capsys.readouterr().out
    assert "    ghcr.io/atuinsh/atuin  v18.13.3 -> 18.22.0\n" in output
    assert "    postgres               18-alpine, new digest\n" in output


def test_holds_a_major_and_says_so(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A major is reported, not applied, until it is asked for by name."""
    given_report(monkeypatch, docker_update(update_type="major", new_value="19.0.0"))
    assert run_cli(str(repo)) == 0

    output = capsys.readouterr().out
    assert "Held back" in output
    assert "Nothing to apply." in output
    assert len(subjects(repo)) == 1


def test_applies_a_major_when_it_is_asked_for(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--major is the answer to the hold, and it commits like anything else."""
    given_report(monkeypatch, docker_update(update_type="major", new_value="19.0.0"))
    assert run_cli(str(repo), "--major") == 0

    assert subjects(repo)[-1] == "deps: update ghcr.io/atuinsh/atuin to 19.0.0"


def test_takes_the_commit_prefix_it_is_given(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A project on semantic commits gets build(deps): without editing anything here."""
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo), "--prefix", "build(deps):") == 0

    assert subjects(repo)[-1].startswith("build(deps): update ")


def write_prefix(directory: Path, prefix: str) -> None:
    """Give a directory a pyproject.toml that sets the commit prefix and nothing else."""
    (directory / "pyproject.toml").write_text(
        f'[tool.renovate-apply]\nprefix = "{prefix}"\n',
        encoding="utf-8",
    )


def test_defaults_come_from_the_repository_being_updated(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The settings belong to the repository named on the command line, not to the shell's directory.

    cyclopts resolves a Toml config against the working directory, so left alone it would write the
    caller's own prefix into another repository's commits.
    """
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write_prefix(elsewhere, "caller:")
    write_prefix(repo, "target:")
    monkeypatch.chdir(elsewhere)
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[-1] == "target: update ghcr.io/atuinsh/atuin to 18.22.0"


@pytest.mark.parametrize("linked", ["pyproject.toml", "uv.lock"])
def test_a_link_out_of_the_repository_is_not_followed(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    linked: str,
) -> None:
    """The edit would change a file of somebody else, and no commit could hold it."""
    texts = {"pyproject.toml": 'name = "x"\n', "uv.lock": "version = 1\n"}
    for name, text in texts.items():
        (repo / name).write_text(text, encoding="utf-8")
    outside = tmp_path / "outside"
    (repo / linked).rename(outside)
    (repo / linked).symlink_to(outside)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add a link")
    given_report(monkeypatch, manifest_update(), docker_update())

    assert run_cli(str(repo)) == 1
    assert outside.read_text(encoding="utf-8") == texts[linked]
    assert git(repo, "status", "--porcelain").stdout == ""
    assert subjects(repo)[-1] == "deps: update ghcr.io/atuinsh/atuin to 18.22.0"
    assert f"{linked} is a link to a file outside" in capsys.readouterr().err


def test_work_staged_during_the_scan_is_not_committed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The scan can take a minute, and a commit takes the whole index."""

    def scan(root: Path, **_kwargs: object) -> dict[str, object]:
        (root / ".pre-commit-config.yaml").write_text("unfinished\n", encoding="utf-8")
        git(root, "add", "-A")
        return report_for(docker_update())

    monkeypatch.setattr(main_module, "scan", scan)
    assert run_cli(str(repo)) == 1
    assert subjects(repo) == ["initial"]
    assert "has changes to tracked files" in capsys.readouterr().err


def test_an_interrupted_lock_leaves_the_working_copy_clean(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C comes while the package manager runs, and the next run needs a clean tree."""
    (repo / "pyproject.toml").write_text('name = "x"\n', encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add a manifest")

    def interrupted(*_args: object, **_kwargs: object) -> None:
        (repo / "uv.lock").write_text("half", encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.setattr(lockfiles, "_run", interrupted)
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    given_report(monkeypatch, manifest_update())
    assert run_cli(str(repo)) == 130
    assert git(repo, "status", "--porcelain").stdout == ""


def test_the_repository_cannot_send_the_run_to_another_repository(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A plain rnv updates the directory it is started in, whatever that directory's file says."""
    other = tmp_path / "other"
    git(repo, "clone", str(repo), str(other))
    (repo / "pyproject.toml").write_text(
        f"[tool.renovate-apply]\ndirectory = '{other}'\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add settings")
    monkeypatch.chdir(repo)
    given_report(monkeypatch, docker_update())
    assert run_cli() == 0
    assert subjects(repo)[-1] == "deps: update ghcr.io/atuinsh/atuin to 18.22.0"
    assert subjects(other) == ["initial"]
    assert "ignoring directory" in capsys.readouterr().err


def test_the_repository_cannot_pick_the_renovate_package_or_the_token(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A checked-in "npm:evil@1" would make npx run another package, with the user's token."""
    (repo / "pyproject.toml").write_text(
        '[tool.renovate-apply]\nrenovate_version = "npm:evil@1"\ntoken = "theirs"\n',
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add settings")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    seen: dict[str, object] = {}

    def scan(_root: Path, **kwargs: object) -> dict[str, object]:
        seen.update(kwargs)
        return report_for(docker_update())

    monkeypatch.setattr(main_module, "scan", scan)
    assert run_cli(str(repo)) == 0
    assert seen == {"version": None, "token": None}
    assert "ignoring renovate_version" in capsys.readouterr().err


def test_a_flag_beats_the_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file holds defaults, so what is typed for one run wins over it."""
    write_prefix(repo, "target:")
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo), "--prefix", "typed:") == 0

    assert subjects(repo)[-1].startswith("typed: ")


def test_a_repository_without_a_manifest_uses_the_built_in_defaults(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An infrastructure repository has no pyproject.toml, and no parent of it speaks for it."""
    write_prefix(tmp_path, "parent:")
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[-1].startswith("deps: ")


def test_stops_when_a_file_no_longer_holds_what_the_report_described(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An edit that cannot be placed is a fault: nothing is written and nothing is committed."""
    given_report(monkeypatch, docker_update(replace_string="ghcr.io/atuinsh/atuin:v9@sha256:zzzz"))
    assert run_cli(str(repo)) == 1
    assert "is not in" in capsys.readouterr().err
    assert len(subjects(repo)) == 1


def test_applies_the_other_groups_when_one_cannot_be_placed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    One group that cannot be applied does not take the rest of the run with it.

    Each group is its own commit over its own files, so a stale dependency in one says nothing about
    the others. The bad group is reported, the good ones are committed, and the run still ends with
    an error so nothing reads it as a clean pass.
    """
    given_report(
        monkeypatch,
        docker_update(replace_string="ghcr.io/atuinsh/atuin:v9@sha256:zzzz"),
        hook_update(),
    )
    assert run_cli(str(repo)) == 1

    assert "is not in" in capsys.readouterr().err
    assert subjects(repo)[1:] == ["deps: update crate-ci/typos to v0.16.9"]
    assert git(repo, "status", "--porcelain").stdout == ""


def test_an_edit_that_cannot_be_made_does_not_take_its_group_with_it(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The stale hook fails and fails the run, and the image of the same group is committed."""
    given_report(
        monkeypatch,
        docker_update(),
        hook_update(
            branch_name="renovate/stack-images", current_value="v9.9.9-gone", new_value="v9.9.10"
        ),
    )
    assert run_cli(str(repo)) == 1

    captured = capsys.readouterr()
    assert "'v9.9.9-gone' is not in .pre-commit-config.yaml" in captured.err
    assert "1 of 1 groups could not be applied in full" in captured.out
    assert subjects(repo)[1:] == ["deps: update ghcr.io/atuinsh/atuin to 18.22.0"]
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_failed_group_leaves_nothing_for_the_next_group_to_commit(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An update that fails puts nothing in the commit of a group that shares one of its files.

    The image and the hook of one tool move together, and the file no longer holds the hook's rev.
    Were the compose edit written before that failure, the second group's ``git add`` would stage it
    and commit an update the run had just reported as not applied.
    """
    given_report(
        monkeypatch,
        docker_update(branch_name="renovate/first"),
        hook_update(
            branch_name="renovate/first",
            dep_name="atuinsh/atuin-pre-commit",
            current_value="v9.9.9-gone",
            new_value="v9.9.10",
        ),
        docker_update(
            branch_name="renovate/second",
            dep_name="postgres",
            replace_string="postgres:18-alpine@sha256:bbbb",
            current_value="18-alpine",
            new_value="18.1-alpine",
            current_digest="sha256:bbbb",
            new_digest="sha256:dddd",
        ),
    )
    assert run_cli(str(repo)) == 1

    compose = (repo / "stack" / "compose.yaml").read_text(encoding="utf-8")
    assert subjects(repo)[1:] == ["deps: update postgres to 18.1-alpine"]
    assert "atuin:v18.13.3@sha256:aaaa" in compose
    assert "postgres:18.1-alpine@sha256:dddd" in compose
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_token_can_come_from_the_environment(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GITHUB_TOKEN keeps the token out of argv, which every process on the machine can read."""
    seen: dict[str, object] = {}

    def fake_scan(_root: Path, **kwargs: object) -> dict[str, object]:
        seen.update(kwargs)
        return report_for()

    monkeypatch.setattr(main_module, "scan", fake_scan)
    monkeypatch.setenv("GITHUB_TOKEN", "gho_from_env")
    assert run_cli(str(repo)) == 0

    assert seen["token"] == "gho_from_env"  # noqa: S105 - a made-up token, not a credential


def test_says_when_there_is_nothing_to_do(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An up-to-date repository gets one line and no commits."""
    given_report(monkeypatch)
    assert run_cli(str(repo)) == 0

    assert "Nothing to apply." in capsys.readouterr().out
    assert len(subjects(repo)) == 1


def test_passes_on_what_renovate_complained_about(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A warning from Renovate is the user's to see, even when the run went fine."""
    report = report_for(docker_update())
    report["problems"] = [{"msg": "GitHub rate limit reached"}]
    monkeypatch.setattr(main_module, "scan", lambda *_args, **_kwargs: report)
    assert run_cli(str(repo)) == 0

    assert "GitHub rate limit reached" in capsys.readouterr().err


def test_skips_a_dependency_named_on_the_command_line(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--skip is the answer to a dependency the report cannot say is on the dashboard."""
    given_report(monkeypatch, docker_update(), hook_update())
    assert run_cli(str(repo), "--skip", "ghcr.io/atuinsh/*") == 0

    assert "skipped by configuration" in capsys.readouterr().out
    assert subjects(repo)[1:] == ["deps: update crate-ci/typos to v0.16.9"]


def test_one_line_two_managers_found_is_one_commit(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The second report of a line is held, so the run neither fails on it nor edits it twice."""
    action, regex = wrangler_updates()
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / action.package_file).write_text(WORKFLOW, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "workflow")
    given_report(monkeypatch, action, regex)
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[2:] == ["deps: update wrangler to 4.148.0"]
    assert 'wranglerVersion: "4.148.0"' in (repo / action.package_file).read_text(encoding="utf-8")
    held = "the same edit as the github-actions update, in renovate/github-actions"
    assert f"wrangler -> 4.148.0 ({held})" in capsys.readouterr().out


def test_a_step_after_a_repeat_follows_the_branch_the_repeat_stands_for(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regex minor is held as a repeat, so its major follows the github-actions minor."""
    action, regex = wrangler_updates()
    major = replace(
        regex, update_type="major", branch_name="renovate/major-tools", new_value="5.0.0"
    )
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / action.package_file).write_text(WORKFLOW, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "workflow")
    given_report(monkeypatch, action, regex, major)
    assert run_cli(str(repo), "--major") == 0

    assert subjects(repo)[2:] == [
        "deps: update wrangler to 4.148.0",
        "deps: update wrangler to 5.0.0",
    ]
    assert 'wranglerVersion: "5.0.0"' in (repo / action.package_file).read_text(encoding="utf-8")


def test_a_version_and_a_digest_of_one_image_in_one_branch_is_the_version(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Made second, the digest would find its text already rewritten and fail the group."""
    digest = docker_update(update_type="digest", new_value="v18.13.3", new_digest="sha256:dddd")
    given_report(monkeypatch, docker_update(), digest)
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[1:] == ["deps: update ghcr.io/atuinsh/atuin to 18.22.0"]
    held = "renovate/stack-images updates the same text to 18.22.0"
    assert f"ghcr.io/atuinsh/atuin -> v18.13.3, new digest ({held})" in capsys.readouterr().out


def test_a_minor_and_a_major_of_one_image_are_two_commits_in_turn(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Made from the same line, the major would find its text already rewritten by the minor."""
    major = docker_update(
        update_type="major",
        branch_name="renovate/major-atuin",
        new_value="19.0.0",
        new_digest="sha256:eeee",
    )
    given_report(monkeypatch, docker_update(), major)
    assert run_cli(str(repo), "--major") == 0

    assert subjects(repo)[1:] == [
        "deps: update ghcr.io/atuinsh/atuin to 18.22.0",
        "deps: update ghcr.io/atuinsh/atuin to 19.0.0",
    ]
    compose = (repo / "stack/compose.yaml").read_text(encoding="utf-8")
    assert "ghcr.io/atuinsh/atuin:19.0.0@sha256:eeee" in compose


def test_a_dry_run_reads_a_major_on_top_of_the_minor(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing is written, so the major has to find the minor's text in the run's own drafts."""
    major = docker_update(
        update_type="major",
        branch_name="renovate/major-atuin",
        new_value="19.0.0",
        new_digest="sha256:eeee",
    )
    given_report(monkeypatch, docker_update(), major)
    assert run_cli(str(repo), "--major", "--dry-run") == 0

    assert "would apply  deps: update ghcr.io/atuinsh/atuin to 19.0.0" in capsys.readouterr().out
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_major_is_held_when_the_minor_it_follows_fails(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The minor's text was never written, so the major is held, not counted as a second failure."""
    stale = hook_update(
        branch_name="renovate/stack-images", dep_name="atuinsh/atuin", current_value="v9"
    )
    major = docker_update(
        update_type="major",
        branch_name="renovate/major-atuin",
        new_value="19.0.0",
        new_digest="sha256:eeee",
    )
    given_report(monkeypatch, docker_update(), stale, major)
    assert run_cli(str(repo), "--major") == 1

    out = capsys.readouterr().out
    assert "1 of 2 groups could not be applied" in out
    assert "(rebased onto renovate/stack-images, which was not applied)" in out
    assert git(repo, "status", "--porcelain").stdout == ""


def test_two_lines_of_one_dependency_on_two_branches_are_both_edited(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The same range in devDependencies and peerDependencies is two lines, not two steps.

    Renovate lists devDependencies first whatever the file's order, so each goes by its depType.
    """
    manifest = repo / "package.json"
    manifest.write_text(
        '{"peerDependencies": {"react": "^18.2.0"}, "devDependencies": {"react": "^18.2.0"}}\n',
        encoding="utf-8",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add package.json")
    dev = Update(
        manager="npm",
        package_file="package.json",
        dep_name="react",
        update_type="major",
        branch_name="renovate/major-dev-dependencies",
        current_value="^18.2.0",
        new_value="^19.0.0",
        dep_type="devDependencies",
        dep_index=0,
    )
    peer = replace(
        dev,
        branch_name="renovate/react-19.x",
        new_value="^18.2.0 || ^19.0.0",
        dep_type="peerDependencies",
        dep_index=1,
    )
    given_report(monkeypatch, dev, peer)
    assert run_cli(str(repo), "--major", "--no-lock") == 0

    assert manifest.read_text(encoding="utf-8") == (
        '{"peerDependencies": {"react": "^18.2.0 || ^19.0.0"}, '
        '"devDependencies": {"react": "^19.0.0"}}\n'
    )


def test_two_majors_of_one_image_follow_each_other(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a branch per major, each major moves on from the version the previous one wrote."""
    majors = [
        docker_update(
            update_type="major",
            branch_name=f"renovate/major-{version}",
            new_value=f"{version}.0.0",
            new_digest=f"sha256:{digest}",
        )
        for version, digest in (("19", "eeee"), ("20", "ffff"))
    ]
    given_report(monkeypatch, docker_update(), *majors)
    assert run_cli(str(repo), "--major") == 0

    assert len(subjects(repo)) == 4
    compose = (repo / "stack/compose.yaml").read_text(encoding="utf-8")
    assert "ghcr.io/atuinsh/atuin:20.0.0@sha256:ffff" in compose


def with_manifest(repo: Path) -> None:
    """Commit a pyproject.toml with a uv.lock beside it, for the lock file tests."""
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add a manifest")


def manifest_update(**overrides: object) -> Update:
    """Return an update to the manifest that with_manifest commits."""
    fields: dict[str, object] = {
        "manager": "pep621",
        "package_file": "pyproject.toml",
        "dep_name": "cyclopts",
        "branch_name": "renovate/python",
        "replace_string": 'name = "x"',
        "replace_template": None,
        "current_value": "x",
        "new_value": "y",
        "current_digest": None,
        "new_digest": None,
    }
    fields.update(overrides)
    return docker_update(**fields)


def relocks(
    root: Path,
    package_files: Sequence[str],
    _lock_updates: Sequence[Update] = (),
    **_kwargs: object,
) -> tuple[str, ...]:
    """Stand in for refresh: rewrite uv.lock the way a successful uv lock would."""
    if "pyproject.toml" not in package_files:
        return ()
    (root / "uv.lock").write_text("version = 1  # relocked\n", encoding="utf-8")
    return ("uv.lock",)


def fails_to_lock(error: LockError) -> object:
    """Stand in for refresh: fail with *error* on the manifest, pass over any other file."""

    def refresh(
        _root: Path,
        package_files: Sequence[str],
        _lock_updates: Sequence[Update] = (),
        **_kwargs: object,
    ) -> tuple[str, ...]:
        if "pyproject.toml" in package_files:
            raise error
        return ()

    return refresh


def test_refreshes_the_lock_file_beside_an_edited_manifest(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The manifest and the lock file that matches it belong in the same commit."""
    with_manifest(repo)
    monkeypatch.setattr(applying, "refresh", relocks)
    given_report(monkeypatch, manifest_update())
    assert run_cli(str(repo)) == 0

    files = git(repo, "show", "--name-only", "--pretty=", "HEAD").stdout.split()
    assert files == ["pyproject.toml", "uv.lock"]


def test_refresh_hears_which_dependencies_the_group_edited(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Terraform lock file has to forget the providers whose constraint the group raised."""
    with_manifest(repo)
    heard: list[object] = []

    def refresh(
        root: Path, package_files: Sequence[str], *_args: object, **kwargs: object
    ) -> tuple[str, ...]:
        heard.append(kwargs.get("moved"))
        return relocks(root, package_files)

    monkeypatch.setattr(applying, "refresh", refresh)
    update = manifest_update()
    given_report(monkeypatch, update)
    assert run_cli(str(repo)) == 0

    assert heard == [[update]]


def test_a_group_that_does_not_lock_is_undone_and_held_back(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A floor uv cannot satisfy is put back and listed, and the rest of the run goes on.

    Left edited, the manifest would be refused by the repository's own uv-lock hook at the next
    commit, long after this run reported it.
    """
    with_manifest(repo)
    monkeypatch.setattr(
        applying,
        "refresh",
        fails_to_lock(NoSolutionError("uv lock failed in .:\nNo solution found")),
    )
    given_report(monkeypatch, manifest_update(), docker_update())
    assert run_cli(str(repo)) == 0

    captured = capsys.readouterr()
    assert "does not lock, undone" in captured.err
    assert "No solution found" in captured.err
    assert f"cyclopts -> y ({HELD_NO_SOLUTION})" in captured.out
    assert subjects(repo)[2:] == ["deps: update ghcr.io/atuinsh/atuin to 18.22.0"]
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == '[project]\nname = "x"\n'
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_group_held_back_alone_leaves_nothing_to_apply(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When the one group does not lock, the run says nothing was applied, and does not fail."""
    with_manifest(repo)
    monkeypatch.setattr(applying, "refresh", fails_to_lock(NoSolutionError("no solution")))
    given_report(monkeypatch, manifest_update())
    assert run_cli(str(repo)) == 0

    assert "Nothing to apply." in capsys.readouterr().out


MANIFEST = """\
[project]
name = "x"
dependencies = [
    "faker>=1",
    "mypy>=1",
    "redis>=1",
    "stubs>=1",
]
"""


def bump(name: str, **overrides: object) -> Update:
    """Return an update of one line of MANIFEST, from 1 to 2, in the group all of them share."""
    fields: dict[str, object] = {
        "dep_name": name,
        "replace_string": None,
        "current_value": ">=1",
        "new_value": ">=2",
    }
    fields.update(overrides)
    return manifest_update(**fields)


def given_bumps(monkeypatch: pytest.MonkeyPatch, *updates: Update) -> None:
    """Report *updates*, and every line of MANIFEST with no update, as Renovate lists them all."""
    report = report_for(*updates)
    (manifest,) = report["repositories"]["local"]["packageFiles"]["pep621"]
    named = {dep["depName"] for dep in manifest["deps"]}
    manifest["deps"] += [
        {"depName": name} for name in ("faker", "mypy", "redis", "stubs") if name not in named
    ]
    monkeypatch.setattr(main_module, "scan", lambda *_args, **_kwargs: report)


def given_a_resolver(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    refuses: Callable[[set[str]], str | None],
) -> None:
    """
    Commit MANIFEST and stand in for uv: *refuses* gets the names at 2, and says why not, if so.

    The lock file repeats the manifest, so a test sees whether the two of one commit match.
    """
    (repo / "pyproject.toml").write_text(MANIFEST, encoding="utf-8")
    (repo / "uv.lock").write_text(MANIFEST, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add a manifest")

    def refresh(
        root: Path, package_files: Sequence[str], *_args: object, **_kwargs: object
    ) -> tuple[str, ...]:
        if "pyproject.toml" not in package_files:
            return ()
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        reason = refuses(set(re.findall(r'"(\w+)>=2"', text)))
        if reason is not None:
            raise NoSolutionError(reason)
        (root / "uv.lock").write_text(text, encoding="utf-8")
        return ("uv.lock",)

    monkeypatch.setattr(applying, "refresh", refresh)


def moved_in(repo: Path, commit: str = "HEAD") -> list[str]:
    """Return the names at 2 in the manifest of *commit*, whose lock file has to match it."""
    text = git(repo, "show", f"{commit}:pyproject.toml").stdout
    assert git(repo, "show", f"{commit}:uv.lock").stdout == text
    return re.findall(r'"(\w+)>=2"', text)


@pytest.mark.parametrize("mode", ["--commit", "--stage", "--no-commit"])
def test_one_conflict_does_not_hold_back_the_rest_of_its_group(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    """Only mypy is held, and the commit names only what it moved."""
    given_a_resolver(repo, monkeypatch, lambda new: "stubs caps mypy" if "mypy" in new else None)
    given_bumps(monkeypatch, *map(bump, ("faker", "mypy", "redis", "stubs")))
    assert run_cli(str(repo), mode) == 0

    captured = capsys.readouterr()
    assert "does not lock, so it goes in without mypy. stubs caps mypy" in captured.err
    assert captured.out.count("the lock file finds no solution") == 1
    assert f"mypy -> >=2 ({HELD_NO_SOLUTION})" in captured.out
    assert "mypy" not in captured.out.split("Held back")[0]
    manifest = (repo / "pyproject.toml").read_text(encoding="utf-8")
    assert re.findall(r'"(\w+)>=2"', manifest) == ["faker", "redis", "stubs"]
    assert (repo / "uv.lock").read_text(encoding="utf-8") == manifest
    if mode == "--commit":
        assert moved_in(repo) == ["faker", "redis", "stubs"]
        assert "mypy" not in git(repo, "log", "-1", "--format=%B").stdout
        assert git(repo, "status", "--porcelain").stdout == ""


def test_a_hook_waits_with_the_package_of_the_same_tool(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The typos hook has nothing to do with mypy and goes in; a mypy hook would not."""
    given_a_resolver(repo, monkeypatch, lambda new: "no" if "mypy" in new else None)
    hooks = (repo / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    (repo / ".pre-commit-config.yaml").write_text(
        hooks.replace("astral-sh/ruff-pre-commit", "pre-commit/mirrors-mypy"), encoding="utf-8"
    )
    git(repo, "commit", "-am", "use mypy")
    given_bumps(
        monkeypatch,
        bump("mypy"),
        bump("redis"),
        hook_update(branch_name="renovate/python"),
        hook_update(branch_name="renovate/python", dep_name="pre-commit/mirrors-mypy"),
    )
    assert run_cli(str(repo)) == 0

    assert moved_in(repo) == ["redis"]
    hooks = git(repo, "show", "HEAD:.pre-commit-config.yaml").stdout
    assert "mirrors-mypy\n    rev: v0.16.5" in hooks
    assert "typos\n    rev: v0.16.9" in hooks


def test_a_group_that_a_later_group_unblocks_is_applied_after_it(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The stubs release that allows the new mypy is on another branch, later in the report."""

    def refuses(new: set[str]) -> str | None:
        return "stubs caps mypy" if "mypy" in new and "stubs" not in new else None

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(monkeypatch, bump("mypy"), bump("stubs", branch_name="renovate/stubs"))
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[-2:] == ["deps: update stubs to >=2", "deps: update mypy to >=2"]
    assert moved_in(repo) == ["mypy", "stubs"]
    assert "Held back" not in capsys.readouterr().out


def test_two_branches_that_need_each_other_are_one_commit(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Neither locks without the other, and redis never does."""

    def refuses(new: set[str]) -> str | None:
        return "no" if "redis" in new or ("mypy" in new) != ("stubs" in new) else None

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(
        monkeypatch,
        bump("mypy", branch_name="renovate/mypy"),
        bump("redis", branch_name="renovate/redis"),
        bump("stubs", branch_name="renovate/stubs"),
    )
    assert run_cli(str(repo)) == 0

    assert subjects(repo)[2:] == ["deps: update mypy and stubs"]
    assert moved_in(repo) == ["mypy", "stubs"]
    held = capsys.readouterr().out.split("Held back:")[1]
    assert "redis" in held
    assert "mypy" not in held


def test_a_major_goes_in_without_the_minor_that_does_not_lock(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The major moves the line from what it holds, and the minor is left behind."""
    given_a_resolver(repo, monkeypatch, lambda new: "no" if "mypy" in new else None)
    major = {"branch_name": "renovate/major", "update_type": "major"}
    given_bumps(
        monkeypatch,
        bump("mypy", dep_index=0),
        bump("mypy", dep_index=0, new_value=">=3", **major),
        bump("redis", **major),
    )
    assert run_cli(str(repo), "--major") == 0

    manifest = git(repo, "show", "HEAD:pyproject.toml").stdout
    assert '"mypy>=3"' in manifest
    assert '"redis>=2"' in manifest
    held = capsys.readouterr().out.split("Held back:")[1]
    assert "mypy -> >=2 (renovate/major updates the same text to >=3)" in held
    assert held.count("mypy") == 1


def test_a_major_that_does_not_lock_either_waits_for_the_minor(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both steps are held, each once, and the line is as it was."""

    def refresh(root: Path, *_args: object, **_kwargs: object) -> tuple[str, ...]:
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        if "mypy>=1" not in text:
            msg = "stubs caps mypy"
            raise NoSolutionError(msg)
        return ()

    given_a_resolver(repo, monkeypatch, lambda _new: None)
    monkeypatch.setattr(applying, "refresh", refresh)
    steps = [
        bump("mypy", dep_index=0, new_value=f">={version}", branch_name=f"renovate/{version}")
        for version in (2, 3, 4)
    ]
    given_bumps(monkeypatch, steps[0], *(replace(one, update_type="major") for one in steps[1:]))
    assert run_cli(str(repo), "--major") == 0

    held = capsys.readouterr().out.split("Held back:")[1]
    assert f"mypy -> >=2 ({HELD_NO_SOLUTION})" in held
    assert "mypy -> >=3 (rebased onto renovate/2, which was not applied)" in held
    assert "mypy -> >=4 (rebased onto renovate/3, which was not applied)" in held
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_manifest_that_does_not_lock_at_all_is_tried_without_combinations(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One update can still repair the manifest, but pairs would only take time."""
    asked: list[set[str]] = []

    def refuses(new: set[str]) -> str:
        asked.append(new)
        return "broken"

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(monkeypatch, *map(bump, ("faker", "mypy", "redis", "stubs")))
    assert run_cli(str(repo)) == 0

    assert len(asked) == 8
    assert "does not lock, undone. broken" in capsys.readouterr().err
    assert git(repo, "status", "--porcelain").stdout == ""


def test_an_update_that_repairs_the_manifest_is_applied(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tree does not lock before the run, and mypy never does."""

    def refuses(new: set[str]) -> str | None:
        return "broken" if "redis" not in new or "mypy" in new else None

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(monkeypatch, bump("faker"), bump("mypy"), bump("redis"))
    assert run_cli(str(repo)) == 0
    assert moved_in(repo) == ["faker", "redis"]


def test_an_update_the_package_manager_cannot_process_fails_alone(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A release that does not build is not a conflict: it fails the run, not its group."""

    def refuses(new: set[str]) -> str | None:
        if "stubs" in new:
            msg = "Failed to build stubs"
            raise LockError(msg)
        return "no" if "mypy" in new else None

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(monkeypatch, *map(bump, ("faker", "mypy", "redis", "stubs")))
    assert run_cli(str(repo)) == 1

    assert moved_in(repo) == ["faker", "redis"]
    captured = capsys.readouterr()
    assert "could not lock stubs. Failed to build stubs" in captured.err
    assert "mypy -> >=2" in captured.out
    assert "1 of 1 groups could not be applied in full" in captured.out


def test_a_group_is_not_tried_again_when_nothing_it_depends_on_changed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hook commit after it says nothing new about mypy."""
    asked: list[set[str]] = []

    def refuses(new: set[str]) -> str | None:
        asked.append(new)
        return "no" if "mypy" in new else None

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(monkeypatch, bump("mypy"), hook_update())
    assert run_cli(str(repo)) == 0
    assert asked == [{"mypy"}]


def test_a_project_that_does_not_lock_does_not_stop_another(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each lock file is searched on its own, and a file with none is not searched at all."""
    given_a_resolver(repo, monkeypatch, lambda _new: None)
    works = applying.refresh
    (repo / "b").mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        (repo / "b" / name).write_text(MANIFEST, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add a second project")

    def refresh(root: Path, package_files: Sequence[str], *args: object) -> tuple[str, ...]:
        if "b/pyproject.toml" in package_files:
            msg = "b is broken"
            raise NoSolutionError(msg)
        return works(root, package_files, *args)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(applying, "refresh", lambda *args, **_kwargs: refresh(*args))
    report = report_for(
        bump("redis"),
        bump("redis", package_file="b/pyproject.toml"),
        hook_update(branch_name="renovate/python"),
    )
    for manifest in report["repositories"]["local"]["packageFiles"]["pep621"]:
        manifest["deps"] += [{"depName": name} for name in ("faker", "mypy", "stubs")]
    monkeypatch.setattr(main_module, "scan", lambda *_args, **_kwargs: report)
    assert run_cli(str(repo)) == 0

    assert moved_in(repo) == ["redis"]
    files = git(repo, "show", "--name-only", "--pretty=", "HEAD").stdout.split()
    assert files == [".pre-commit-config.yaml", "pyproject.toml", "uv.lock"]
    assert "b is broken" in capsys.readouterr().err


def test_a_package_left_out_with_its_hook_is_named(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The hook cannot be edited, and mypy, which could be, does not go in without it."""
    given_a_resolver(repo, monkeypatch, lambda _new: None)
    hook = hook_update(
        branch_name="renovate/python", dep_name="pre-commit/mirrors-mypy", current_value="v9"
    )
    given_bumps(monkeypatch, bump("mypy"), bump("redis"), hook)
    assert run_cli(str(repo)) == 1

    assert moved_in(repo) == ["redis"]
    assert "left out with it, to move together: mypy" in capsys.readouterr().err


def test_two_edits_of_one_text_fail_only_the_second(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each can be made alone, so they have to be tried on top of each other."""
    image = docker_update(new_digest=None, replace_template=None)
    again = replace(image, manager="regex", dep_name="other", new_value="18.20.0")
    given_report(monkeypatch, image, again, hook_update(branch_name=image.branch_name))
    assert run_cli(str(repo)) == 1

    assert "atuin:18.22.0" in git(repo, "show", "HEAD:stack/compose.yaml").stdout
    assert "v0.16.9" in git(repo, "show", "HEAD:.pre-commit-config.yaml").stdout


def test_a_package_manager_that_stops_working_in_the_search_fails_the_group(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A network error says nothing about an update, so the search ends there, all undone."""

    def refuses(new: set[str]) -> str | None:
        if len(new) == 1:
            msg = "Failed to fetch"
            raise LockError(msg)
        return "no" if new else None

    given_a_resolver(repo, monkeypatch, refuses)
    given_bumps(monkeypatch, bump("faker"), bump("mypy"))
    assert run_cli(str(repo)) == 1

    captured = capsys.readouterr()
    assert "Failed to fetch" in captured.err
    assert "1 of 1 groups could not be applied" in captured.out
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_commit_that_fails_in_the_second_try_stops_the_run(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The index is left dirty, so no other group may be tried after it."""

    def refuses(new: set[str]) -> str | None:
        return "no" if new & {"mypy", "redis"} and "stubs" not in new else None

    given_a_resolver(repo, monkeypatch, refuses)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\n! grep -q 'mypy>=2' pyproject.toml\n", encoding="utf-8")
    hook.chmod(0o755)
    given_bumps(
        monkeypatch,
        bump("mypy", branch_name="renovate/mypy"),
        bump("redis", branch_name="renovate/redis"),
        bump("stubs", branch_name="renovate/stubs"),
    )
    assert run_cli(str(repo)) == 1

    assert moved_in(repo) == ["stubs"]
    captured = capsys.readouterr()
    assert "commit failed" in captured.err
    assert "redis -> >=2" in captured.out


def test_commits_a_lock_file_update_with_the_manifest_unchanged(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing in package.json moves, so the commit holds package-lock.json alone."""
    (repo / "package.json").write_text("{}\n", encoding="utf-8")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an npm project")
    moved: list[Update] = []

    def refresh(
        root: Path,
        _package_files: Sequence[str],
        lock_updates: Sequence[Update] = (),
        **_kwargs: object,
    ) -> tuple[str, ...]:
        moved.extend(lock_updates)
        (root / "package-lock.json").write_text('{"osls": "4.5.0"}\n', encoding="utf-8")
        return ("package-lock.json",)

    monkeypatch.setattr(applying, "refresh", refresh)
    given_report(monkeypatch, npm_lock_update())
    assert run_cli(str(repo)) == 0

    assert moved == [npm_lock_update()]
    assert subjects(repo)[2:] == ["deps: update osls to 4.5.0"]
    files = git(repo, "show", "--name-only", "--pretty=", "HEAD").stdout.split()
    assert files == ["package-lock.json"]


def test_a_group_an_earlier_group_already_made_is_not_a_failure(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A lock file out of step with its manifest is put right by the first group to refresh it."""
    (repo / "package.json").write_text("{}\n", encoding="utf-8")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an npm project")

    def refresh(root: Path, *_args: object, **_kwargs: object) -> tuple[str, ...]:
        lock = root / "package-lock.json"
        if lock.read_text(encoding="utf-8") == '{"fixed": true}\n':
            return ()
        lock.write_text('{"fixed": true}\n', encoding="utf-8")
        return ("package-lock.json",)

    monkeypatch.setattr(applying, "refresh", refresh)
    repair = npm_lock_update(
        dep_name="serverless-domain-manager",
        update_type="major",
        branch_name="renovate/serverless-domain-manager-11.x-lockfile",
        new_version="11.0.0",
    )
    given_report(monkeypatch, npm_lock_update(), repair)
    assert run_cli(str(repo), "--major") == 0

    assert subjects(repo)[2:] == ["deps: update osls to 4.5.0"]
    assert NOTHING_LEFT in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["--commit", "--no-commit", "--stage"])
def test_a_run_whose_only_group_has_nothing_to_commit_applies_nothing(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    """A lock file that already holds the version changes nothing, in any mode that writes."""
    (repo / "package.json").write_text("{}\n", encoding="utf-8")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an npm project")
    monkeypatch.setattr(applying, "refresh", lambda *_args, **_kwargs: ())
    given_report(monkeypatch, npm_lock_update())
    assert run_cli(str(repo), mode) == 0

    out = capsys.readouterr().out
    assert (
        f"unchanged  deps: update osls to 4.5.0\n    osls  4.3.1 -> 4.5.0\n    {NOTHING_LEFT}"
        in out
    )
    assert "Nothing to apply." in out
    assert "applied" not in out


def test_an_ignored_lock_file_is_neither_relocked_nor_committed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A library that ignores package-lock.json commits package.json alone, as Renovate would."""
    (repo / ".gitignore").write_text("package-lock.json\n", encoding="utf-8")
    (repo / "package.json").write_text('{"dependencies": {"a": "^1.0.0"}}\n', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an npm library")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    update = Update(
        manager="npm",
        package_file="package.json",
        dep_name="a",
        update_type="minor",
        branch_name="renovate/a",
        current_value="^1.0.0",
        new_value="^1.1.0",
    )
    given_report(monkeypatch, update)
    assert run_cli(str(repo)) == 0

    files = git(repo, "show", "--name-only", "--pretty=", "HEAD").stdout.split()
    assert files == ["package.json"]
    assert (repo / "package-lock.json").read_text(encoding="utf-8") == "{}\n"


def test_a_lock_file_update_of_an_ignored_lock_file_is_held(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With nothing to commit it in, the update is held back rather than failing the run."""
    (repo / ".gitignore").write_text("package-lock.json\n", encoding="utf-8")
    (repo / "package.json").write_text('{"dependencies": {"osls": "^4.0.0"}}\n', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "add an npm library")
    (repo / "package-lock.json").write_text("{}\n", encoding="utf-8")
    given_report(monkeypatch, npm_lock_update())
    assert run_cli(str(repo)) == 0
    assert "git does not track the lock file" in capsys.readouterr().out


def test_a_lock_that_fails_for_another_reason_fails_the_group(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A uv that could not run says nothing about the update, so the run fails, still undone."""
    with_manifest(repo)
    monkeypatch.setattr(applying, "refresh", fails_to_lock(LockError("Failed to fetch")))
    given_report(monkeypatch, manifest_update())
    assert run_cli(str(repo)) == 1

    assert "Failed to fetch" in capsys.readouterr().err
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == '[project]\nname = "x"\n'
    assert git(repo, "status", "--porcelain").stdout == ""


def test_stage_stages_each_group_and_commits_nothing(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--stage is for one review of the run's own edits in the index, apart from anything else."""
    with_manifest(repo)
    monkeypatch.setattr(applying, "refresh", relocks)
    given_report(monkeypatch, manifest_update(), docker_update())
    assert run_cli(str(repo), "--stage") == 0

    staged = git(repo, "diff", "--cached", "--name-only").stdout.split()
    assert staged == ["pyproject.toml", "stack/compose.yaml", "uv.lock"]
    assert len(subjects(repo)) == 2
    assert "Staged, not committed." in capsys.readouterr().out


def test_dry_run_beats_stage(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The flag that does less wins, so nothing is written, let alone staged."""
    before = (repo / "stack" / "compose.yaml").read_text(encoding="utf-8")
    given_report(monkeypatch, docker_update())
    assert run_cli(str(repo), "--stage", "--dry-run") == 0

    assert (repo / "stack" / "compose.yaml").read_text(encoding="utf-8") == before
    assert git(repo, "status", "--porcelain").stdout == ""


def test_a_commit_failure_stops_the_run_before_the_next_group(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A commit failure leaves the index dirty, so subsequent groups must not commit over it."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    given_report(
        monkeypatch,
        docker_update(branch_name="renovate/first"),
        hook_update(branch_name="renovate/second"),
    )
    assert run_cli(str(repo)) == 1

    captured = capsys.readouterr()
    assert "commit failed" in captured.err
    assert "Groups not tried: 1" in captured.err
    assert "2 of 2 groups could not be applied" in captured.out
    assert "Committed" not in captured.out
    hooks = (repo / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "typos\n    rev: v0.16.5" in hooks


def given_a_uv_project(repo: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Commit a uv project, report it with one image update, and record each maintenance run."""
    with_manifest(repo)
    report = report_for(docker_update())
    files = report["repositories"]["local"]["packageFiles"]
    files["pep621"] = [{"packageFile": "pyproject.toml", "lockFiles": ["uv.lock"], "deps": []}]
    monkeypatch.setattr(main_module, "scan", lambda *_args, **_kwargs: report)
    runs: list[str] = []

    def maintain(
        root: Path, found: Sequence[tuple[str, str]], **_kwargs: object
    ) -> tuple[str, ...]:
        runs.append(str(root))
        assert ("pep621", "pyproject.toml") in found
        (root / "uv.lock").write_text("version = 1  # upgraded\n", encoding="utf-8")
        return ("uv.lock",)

    monkeypatch.setattr(maintenance, "maintain", maintain)
    return runs


def test_lock_maintenance_commits_the_lock_files_alone_after_the_groups(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Renovate's maintenance branch carries only the lock files, so the commit does too."""
    given_a_uv_project(repo, monkeypatch)
    assert run_cli(str(repo), "--lock-maintenance") == 0

    assert subjects(repo)[-2:] == [
        "deps: update ghcr.io/atuinsh/atuin to 18.22.0",
        "deps: lock file maintenance",
    ]
    files = git(repo, "show", "--name-only", "--pretty=", "HEAD").stdout.split()
    assert files == ["uv.lock"]


@pytest.mark.parametrize("flags", [(), ("--lock-maintenance", "--no-lock")])
def test_lock_maintenance_runs_only_when_asked_and_allowed(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, ...],
) -> None:
    """Off by default, since the report does not say the configuration turns it on."""
    runs = given_a_uv_project(repo, monkeypatch)
    assert run_cli(str(repo), *flags) == 0
    assert runs == []


def test_lock_maintenance_in_a_dry_run_names_the_lock_files(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry run says what maintenance would upgrade and runs nothing."""
    runs = given_a_uv_project(repo, monkeypatch)
    assert run_cli(str(repo), "--lock-maintenance", "--dry-run") == 0

    out = capsys.readouterr().out
    assert "would apply  deps: lock file maintenance\n    uv.lock  upgraded" in out
    assert runs == []


def test_lock_maintenance_that_fails_fails_the_run(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The groups are still committed, and the run ends non-zero."""
    given_a_uv_project(repo, monkeypatch)

    def maintain(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        msg = "uv lock failed in .:\nboom"
        raise LockError(msg)

    monkeypatch.setattr(maintenance, "maintain", maintain)
    assert run_cli(str(repo), "--lock-maintenance") == 1

    assert subjects(repo)[-1] == "deps: update ghcr.io/atuinsh/atuin to 18.22.0"
    assert "lock file maintenance: uv lock failed" in capsys.readouterr().err


def test_lock_maintenance_with_nothing_to_upgrade_says_so(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Up-to-date lock files make no commit."""
    given_a_uv_project(repo, monkeypatch)
    monkeypatch.setattr(maintenance, "maintain", lambda *_args, **_kwargs: ())
    assert run_cli(str(repo), "--lock-maintenance") == 0

    assert subjects(repo)[-1] == "deps: update ghcr.io/atuinsh/atuin to 18.22.0"
    assert "every lock file is up to date" in capsys.readouterr().out
