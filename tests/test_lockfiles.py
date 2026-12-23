"""Refreshing the lock file that sits beside an edited manifest."""

import subprocess
from pathlib import Path

import pytest
from helpers import npm_lock_update, provider_update

from renovate_apply import programs
from renovate_apply.errors import LockError, NoSolutionError
from renovate_apply.lockers import NPM, OPENTOFU, TERRAFORM, UV, owner_of
from renovate_apply.lockfiles import (
    can_move_in_lock,
    decided_by,
    maintain,
    maintenance_targets,
    refresh,
    refreshed_with,
)


def relocked(argv: list[str], cwd: object) -> subprocess.CompletedProcess[str]:
    """Write the lock file the way a successful run of the package manager in *argv* would."""
    assert isinstance(cwd, Path)
    lock_file = {"uv": "uv.lock", "npm": "package-lock.json"}[argv[0]]
    (cwd / lock_file).write_text(f"relocked by {' '.join(argv)}\n", encoding="utf-8")
    return subprocess.CompletedProcess(argv, 0, "", "")


def uv_run(recorder: list[Path]) -> object:
    """Return a stand-in for programs.run that records where uv was asked to run."""

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        cwd = kwargs.get("cwd")
        assert isinstance(cwd, Path)
        recorder.append(cwd)
        return relocked(argv, cwd)

    return run


def test_refresh_relocks_a_manifest_that_has_a_lock_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raised floor in pyproject.toml is only half the change; uv.lock is the other half."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls: list[Path] = []
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", uv_run(calls))

    assert refresh(tmp_path, ["pyproject.toml"]) == ("uv.lock",)
    assert calls == [tmp_path]


def test_refresh_finds_the_lock_file_of_a_nested_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manifest in a subdirectory is relocked there, not at the repository root."""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "app" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    calls: list[Path] = []
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", uv_run(calls))

    assert refresh(tmp_path, ["app/pyproject.toml"]) == ("app/uv.lock",)
    assert calls == [tmp_path / "app"]


def test_refresh_does_nothing_without_a_lock_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A project that does not lock has nothing to refresh, and uv is never run."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    calls: list[Path] = []
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", uv_run(calls))

    assert refresh(tmp_path, ["pyproject.toml"]) == ()
    assert calls == []


def test_refresh_ignores_files_that_are_not_manifests(tmp_path: Path) -> None:
    """A compose file or a workflow has no lock file behind it."""
    assert refresh(tmp_path, ["stack/compose.yaml", ".github/workflows/ci.yml"]) == ()


def test_refresh_says_what_to_do_when_uv_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committing a manifest whose lock file was left behind would break `uv sync --locked`."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(programs, "installed", lambda _name: False)

    with pytest.raises(LockError, match="--no-lock"):
        refresh(tmp_path, ["pyproject.toml"])


def test_refresh_reports_what_uv_said_when_it_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolvable bump stops the run with uv's own explanation."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        programs,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 1, "", "No solution found"),
    )

    with pytest.raises(NoSolutionError, match="No solution found"):
        refresh(tmp_path, ["pyproject.toml"])


def test_refresh_tells_a_broken_uv_from_an_unsolvable_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A network failure says nothing about the update, so it is a plain failure, not a hold."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        programs,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 2, "", "Failed to fetch"),
    )

    with pytest.raises(LockError, match="Failed to fetch") as raised:
        refresh(tmp_path, ["pyproject.toml"])
    assert not isinstance(raised.value, NoSolutionError)


def test_refresh_puts_back_a_lock_file_it_already_refreshed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group over two projects that fails on the second leaves the first one's lock as it was."""
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        (tmp_path / name / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        cwd = kwargs.get("cwd")
        assert isinstance(cwd, Path)
        if cwd.name == "second":
            return subprocess.CompletedProcess(argv, 1, "", "No solution found")
        (cwd / "uv.lock").write_text("version = 1  # relocked\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)

    with pytest.raises(NoSolutionError):
        refresh(tmp_path, ["first/pyproject.toml", "second/pyproject.toml"])
    assert (tmp_path / "first" / "uv.lock").read_text(encoding="utf-8") == "version = 1\n"


def with_npm_project(root: Path) -> None:
    """Write a package.json with a package-lock.json beside it."""
    (root / "package.json").write_text("{}\n", encoding="utf-8")
    (root / "package-lock.json").write_text("{}\n", encoding="utf-8")


def test_refresh_relocks_a_package_json_with_npm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new version in package.json leaves package-lock.json behind until npm writes it."""
    with_npm_project(tmp_path)
    commands: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return relocked(argv, kwargs.get("cwd"))

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)

    assert refresh(tmp_path, ["package.json"]) == ("package-lock.json",)
    # The second run is the one that refuses a peer conflict.
    assert commands == [list(NPM.argv)] * 2


def test_refresh_leaves_out_a_lock_file_that_did_not_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock file that already matched its manifest has nothing to add to a commit."""
    with_npm_project(tmp_path)
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, "", "")
    )

    assert refresh(tmp_path, ["package.json"]) == ()


def test_refresh_fails_a_lock_file_update_with_no_lock_file_on_disk(tmp_path: Path) -> None:
    """Counted as applied, the update would be reported as moved with nothing written."""
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(LockError, match="no lock file beside it"):
        refresh(tmp_path, ["package.json"], [npm_lock_update()])


def test_refresh_leaves_alone_a_lock_file_git_does_not_track(tmp_path: Path) -> None:
    """An ignored package-lock.json is not the repository's, so npm does not run for it."""
    with_npm_project(tmp_path)
    assert refresh(tmp_path, ["package.json"], tracked=lambda _path: False) == ()


def test_refresh_never_lets_npm_install_or_run_scripts() -> None:
    """Only the lock file is written: a dependency's install script has no business running here."""
    assert {"--package-lock-only", "--ignore-scripts"} <= set(NPM.argv)


def test_refresh_relocks_uv_and_npm_projects_of_one_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each manifest goes to its own package manager, in its own directory."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (tmp_path / "web").mkdir()
    with_npm_project(tmp_path / "web")
    calls: list[tuple[str, Path]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        cwd = kwargs.get("cwd")
        assert isinstance(cwd, Path)
        calls.append((argv[0], cwd))
        return relocked(argv, cwd)

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)

    files = refresh(tmp_path, ["pyproject.toml", "web/package.json"])
    assert files == ("uv.lock", "web/package-lock.json")
    assert calls == [("uv", tmp_path), ("npm", tmp_path / "web"), ("npm", tmp_path / "web")]


def test_refresh_does_nothing_for_a_package_json_without_a_lock_file(tmp_path: Path) -> None:
    """A package.json that is never locked, or locked by another tool, is left to its owner."""
    (tmp_path / "package.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "yarn.lock").write_text("\n", encoding="utf-8")
    assert refresh(tmp_path, ["package.json"]) == ()


def test_refresh_says_what_to_do_when_npm_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The message names npm, not uv, and the way around it."""
    with_npm_project(tmp_path)
    monkeypatch.setattr(programs, "installed", lambda _name: False)

    with pytest.raises(LockError, match=r"npm is not on PATH.*--no-lock"):
        refresh(tmp_path, ["package.json"])


def test_refresh_holds_a_package_json_npm_cannot_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer dependency conflict is npm's "no solution", so the group is held, not failed."""
    with_npm_project(tmp_path)
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        programs,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv, 1, "", "npm error code ERESOLVE\nnpm error ERESOLVE unable to resolve"
        ),
    )

    with pytest.raises(NoSolutionError, match="npm install failed in"):
        refresh(tmp_path, ["package.json"])


def test_refresh_fails_an_npm_run_that_only_warned_about_eresolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warning about a peer override is not the reason the run failed, so nothing is held."""
    with_npm_project(tmp_path)
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        programs,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv, 1, "", "npm warn ERESOLVE overriding peer dependency\nnpm error code E503"
        ),
    )

    with pytest.raises(LockError, match="E503") as raised:
        refresh(tmp_path, ["package.json"])
    assert not isinstance(raised.value, NoSolutionError)


def test_refresh_moves_a_lock_file_update_and_keeps_the_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Npm saves name@version into package.json, so it is put back and npm runs again to match."""
    with_npm_project(tmp_path)
    seen: list[tuple[list[str], str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append((argv, (tmp_path / "package.json").read_text(encoding="utf-8")))
        if argv[-1] == "osls@4.5.0":
            (tmp_path / "package.json").write_text('{"osls": "^4.5.0"}\n', encoding="utf-8")
        return relocked(argv, kwargs.get("cwd"))

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)

    assert refresh(tmp_path, ["package.json"], [npm_lock_update()]) == ("package-lock.json",)
    assert seen == [([*NPM.argv, "osls@4.5.0"], "{}\n"), (list(NPM.argv), "{}\n")]
    assert (tmp_path / "package.json").read_text(encoding="utf-8") == "{}\n"


def test_refresh_puts_the_manifest_back_when_a_lock_file_update_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed npm run that already rewrote package.json leaves it as it was."""
    with_npm_project(tmp_path)

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        (tmp_path / "package.json").write_text('{"osls": "^4.5.0"}\n', encoding="utf-8")
        return subprocess.CompletedProcess(argv, 1, "", "npm error code ETARGET")

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)

    with pytest.raises(LockError, match="ETARGET"):
        refresh(tmp_path, ["package.json"], [npm_lock_update()])
    assert (tmp_path / "package.json").read_text(encoding="utf-8") == "{}\n"


def test_refresh_pins_a_uv_lock_file_update_in_one_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uv locks the version Renovate found, by its package name, and leaves pyproject.toml alone."""
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    seen: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return relocked(argv, kwargs.get("cwd"))

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)
    update = npm_lock_update(
        manager="pep621",
        package_file="pyproject.toml",
        dep_name="PyJWT",
        package_name="pyjwt",
        new_version="2.15.0",
        lock_files=("uv.lock",),
    )

    assert refresh(tmp_path, ["pyproject.toml"], [update]) == ("uv.lock",)
    assert seen == [["uv", "lock", "--upgrade-package", "pyjwt==2.15.0"]]
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == "[project]\n"


def with_uv_project(root: Path) -> None:
    """Write a pyproject.toml with a uv.lock beside it."""
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")


def test_maintain_upgrades_each_lock_file_and_keeps_the_manifests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every dependency moves inside its range, so neither manifest changes."""
    with_uv_project(tmp_path)
    with_npm_project(tmp_path)
    seen: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[0] == "npm":
            (tmp_path / "package.json").write_text('{"saved": true}\n', encoding="utf-8")
        return relocked(argv, kwargs.get("cwd"))

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)
    found = [("pep621", "pyproject.toml"), ("npm", "package.json")]

    assert maintain(tmp_path, found) == ("uv.lock", "package-lock.json")
    assert seen == [list(UV.upgrade), list(NPM.upgrade)]
    assert seen[0] == ["uv", "lock", "--upgrade"]
    assert "--no-save" in seen[1]
    assert (tmp_path / "package.json").read_text(encoding="utf-8") == "{}\n"


def test_maintain_leaves_a_manifest_another_manager_found(tmp_path: Path) -> None:
    """A pyproject.toml that Poetry reads has no uv.lock for uv to upgrade."""
    with_uv_project(tmp_path)
    assert maintenance_targets(tmp_path, [("poetry", "pyproject.toml")]) == ()


def test_maintain_leaves_alone_a_lock_file_git_does_not_track(tmp_path: Path) -> None:
    """An ignored lock file is no part of any commit."""
    with_uv_project(tmp_path)
    found = [("pep621", "pyproject.toml")]
    assert maintenance_targets(tmp_path, found, tracked=lambda _path: False) == ()


def test_maintain_puts_every_lock_file_back_when_one_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock file already upgraded is not left behind by the next one failing."""
    with_uv_project(tmp_path)
    with_npm_project(tmp_path)

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[0] == "npm":
            return subprocess.CompletedProcess(argv, 1, "", "npm error code E404")
        return relocked(argv, kwargs.get("cwd"))

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)

    with pytest.raises(LockError, match="npm update failed"):
        maintain(tmp_path, [("pep621", "pyproject.toml"), ("npm", "package.json")])
    assert (tmp_path / "uv.lock").read_text(encoding="utf-8") == "version = 1\n"


def _provider_block(registry: str, name: str, version: str) -> str:
    return (
        f'provider "{registry}/{name}" {{\n  version     = "{version}"\n'
        f'  hashes = [\n    "h1:abc=",\n  ]\n}}\n'
    )


def with_terraform_project(root: Path, registry: str = "registry.opentofu.org") -> Path:
    """Write a configuration whose lock file holds two providers, as init writes it."""
    infra = root / "infra"
    infra.mkdir()
    (infra / "versions.tf").write_text("terraform {}\n", encoding="utf-8")
    lock = infra / ".terraform.lock.hcl"
    lock.write_text(
        "# This file is maintained automatically.\n\n"
        + _provider_block(registry, "cloudflare/cloudflare", "5.25.0")
        + "\n"
        + _provider_block(registry, "hashicorp/random", "3.5.1"),
        encoding="utf-8",
    )
    return lock


class InitRecorder:
    """A stand-in for programs.run that keeps what init saw, then locks anew."""

    def __init__(self) -> None:
        """Start with nothing seen."""
        self.argv: list[str] = []
        self.lock_seen = ""
        self.data_dir = ""

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record the argv, the scratch directory, and the lock file, then append to it."""
        cwd = kwargs["cwd"]
        env = kwargs["env"]
        assert isinstance(cwd, Path)
        assert isinstance(env, dict)
        self.argv = argv
        self.data_dir = env["TF_DATA_DIR"]
        lock = cwd / ".terraform.lock.hcl"
        self.lock_seen = lock.read_text(encoding="utf-8")
        lock.write_text(self.lock_seen + "relocked\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_refresh_relocks_only_the_provider_the_group_moves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The new constraint excludes the locked version, and init refuses such a lock.

    So the moved provider leaves the lock file before init, and the other one stays locked.
    """
    with_terraform_project(tmp_path)
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)

    changed = refresh(tmp_path, ["infra/versions.tf"], moved=[provider_update()])

    assert changed == ("infra/.terraform.lock.hcl",)
    assert init.argv == list(OPENTOFU.argv)
    assert init.argv[:2] == ["tofu", "init"]
    assert "-backend=false" in init.argv
    assert "cloudflare/cloudflare" not in init.lock_seen
    assert 'provider "registry.opentofu.org/hashicorp/random"' in init.lock_seen


def test_refresh_keeps_the_downloads_of_init_out_of_the_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Init installs providers and modules; TF_DATA_DIR sends them to a scratch directory."""
    with_terraform_project(tmp_path)
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)

    refresh(tmp_path, ["infra/versions.tf"], moved=[provider_update()])

    assert init.data_dir
    assert not Path(init.data_dir).is_relative_to(tmp_path)
    assert not Path(init.data_dir).exists()


def test_refresh_runs_terraform_for_a_terraform_lock_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock file's registry tells the two tools apart: they read the same .tf files."""
    with_terraform_project(tmp_path, registry="registry.terraform.io")
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)

    refresh(tmp_path, ["infra/versions.tf"], moved=[provider_update()])

    assert init.argv == list(TERRAFORM.argv)
    assert "cloudflare/cloudflare" not in init.lock_seen


def test_refresh_reads_a_provider_with_no_namespace_as_hashicorp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider with no source attribute comes from the hashicorp namespace."""
    with_terraform_project(tmp_path)
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)
    update = provider_update(dep_name="random", package_name=None)

    refresh(tmp_path, ["infra/versions.tf"], moved=[update])

    assert "hashicorp/random" not in init.lock_seen
    assert "cloudflare/cloudflare" in init.lock_seen


def test_refresh_keeps_every_provider_for_a_module_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A module is not in the lock file, but its new version can need another provider."""
    lock = with_terraform_project(tmp_path)
    before = lock.read_text(encoding="utf-8")
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)
    update = provider_update(
        dep_name="vpc", package_name="terraform-aws-modules/vpc/aws", dep_type="module"
    )

    refresh(tmp_path, ["infra/main.tf"], moved=[update])

    assert init.lock_seen == before


def test_refresh_relocks_beside_a_tofu_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenTofu also reads .tofu files, and Renovate's terraform manager finds them."""
    with_terraform_project(tmp_path)
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)
    update = provider_update(package_file="infra/versions.tofu")

    assert refresh(tmp_path, ["infra/versions.tofu"], moved=[update]) == (
        "infra/.terraform.lock.hcl",
    )
    assert "cloudflare/cloudflare" not in init.lock_seen


def test_refresh_puts_the_forgotten_provider_back_when_init_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A constraint that no release meets holds the group back, with the lock file as it was."""
    lock = with_terraform_project(tmp_path)
    before = lock.read_text(encoding="utf-8")
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        programs,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(
            argv,
            1,
            "",
            "Could not resolve provider cloudflare/cloudflare: no available releases match the\n"
            "given constraints ~> 99.0",
        ),
    )

    with pytest.raises(NoSolutionError, match="tofu init failed in infra"):
        refresh(tmp_path, ["infra/versions.tf"], moved=[provider_update()])
    assert lock.read_text(encoding="utf-8") == before


def test_refresh_says_what_to_do_when_tofu_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The message names the program the lock file needs, not Terraform when it is OpenTofu's."""
    with_terraform_project(tmp_path)
    monkeypatch.setattr(programs, "installed", lambda _name: False)

    with pytest.raises(LockError, match="tofu is not on PATH"):
        refresh(tmp_path, ["infra/versions.tf"], moved=[provider_update()])


def test_a_provider_that_moves_only_in_the_lock_file_is_held() -> None:
    """Neither init nor init -upgrade moves one provider to one version."""
    update = provider_update(is_lockfile_update=True, lock_files=("infra/.terraform.lock.hcl",))
    assert not can_move_in_lock(update)


def test_maintain_upgrades_every_provider_and_keeps_the_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Maintenance is init -upgrade: every provider moves to the newest its constraint allows."""
    lock = with_terraform_project(tmp_path)
    init = InitRecorder()
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", init)
    found = [("terraform", "infra/versions.tf"), ("terraform", "infra/main.tf")]

    assert maintenance_targets(tmp_path, found) == ("infra/.terraform.lock.hcl",)
    assert maintain(tmp_path, found) == ("infra/.terraform.lock.hcl",)
    assert init.argv == list(OPENTOFU.upgrade)
    assert init.argv[-1] == "-upgrade"
    assert lock.read_text(encoding="utf-8").endswith("relocked\n")
    assert (tmp_path / "infra" / "versions.tf").read_text(encoding="utf-8") == "terraform {}\n"


@pytest.mark.parametrize(
    ("said", "unsolved"),
    [
        ("npm error code ETARGET", True),
        ("error: No interpreter found for Python 3.99", True),
        ("which is incompatible with the project's Python requirement: `==3.13.*`", True),
        ("error: Failed to build `x==2`", False),
    ],
)
def test_refresh_tells_a_version_that_cannot_be_used_from_a_run_that_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: str,
    *,
    unsolved: bool,
) -> None:
    """Only the first kind is held back; the other fails the run."""
    manifest = "package.json" if "npm" in said else "pyproject.toml"
    (tmp_path / manifest).write_text("{}\n", encoding="utf-8")
    lock_file = "package-lock.json" if "npm" in said else "uv.lock"
    (tmp_path / lock_file).write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 1, "", said)
    )
    with pytest.raises(LockError) as raised:
        refresh(tmp_path, [manifest])
    assert isinstance(raised.value, NoSolutionError) is unsolved


@pytest.mark.parametrize(
    ("package_file", "lock_text", "found"),
    [
        ("packages/m/pyproject.toml", 'source = { editable = "packages/m" }', ("uv.lock",)),
        ("packages/m/pyproject.toml", 'source = { directory = "packages/mine" }', ()),
        ("docs/pyproject.toml", 'provides-extras = ["docs"]', ()),
        (".python-version", "", ("uv.lock",)),
        ("packages/m/.python-version", 'source = { editable = "packages/m" }', ()),
    ],
    ids=["member", "another member", "an extra of that name", "python", "python of a member"],
)
def test_refreshed_with_finds_the_lock_file_that_a_file_decides(
    tmp_path: Path,
    package_file: str,
    lock_text: str,
    found: tuple[str, ...],
) -> None:
    """A workspace member is locked at the root, and uv reads .python-version when it locks."""
    (tmp_path / "uv.lock").write_text(lock_text, encoding="utf-8")
    assert refreshed_with(tmp_path, [package_file], known=["uv.lock"]) == found


def test_refreshed_with_finds_the_projects_that_depend_on_one_by_path(tmp_path: Path) -> None:
    """The library has a lock file of its own, and the application's holds its dependencies too."""
    for name in ("app", "lib"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "uv.lock").write_text(
            'source = { directory = "../lib" }\n', encoding="utf-8"
        )
    known = ["app/uv.lock", "lib/uv.lock"]
    assert refreshed_with(tmp_path, ["lib/pyproject.toml"], known=known) == (
        "lib/uv.lock",
        "app/uv.lock",
    )
    assert refreshed_with(tmp_path, ["app/pyproject.toml"], known=known) == ("app/uv.lock",)


@pytest.mark.parametrize(
    ("lock_text", "found"),
    [
        ('{"packages": {"": {}, "web/ui": {}, "node_modules/ui": {}}}', ("package-lock.json",)),
        ('{"packages": {"": {}, "node_modules/x/web/ui": {}}}', ()),
        ('{"dependencies": {"web/ui": {}}}', ()),
        ("[]", ()),
        ("not json", ()),
    ],
)
def test_refreshed_with_reads_the_members_of_an_npm_workspace(
    tmp_path: Path, lock_text: str, found: tuple[str, ...]
) -> None:
    """Only the packages map names a member by its directory."""
    (tmp_path / "package-lock.json").write_text(lock_text, encoding="utf-8")
    known = ["package-lock.json"]
    assert refreshed_with(tmp_path, ["web/ui/package.json"], known=known) == found


def test_refresh_relocks_a_terraform_root_whose_module_moved_a_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module is called through another one, and the root's lock forgets the old provider."""
    for directory, called in (("live", "../modules/a"), ("modules/a", "../b")):
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "main.tf").write_text(
            f'module "m" {{\n  source = "{called}"\n}}\n', encoding="utf-8"
        )
    lock = tmp_path / "live" / ".terraform.lock.hcl"
    lock.write_text(
        'provider "registry.terraform.io/cloudflare/cloudflare" {\n  version = "5.25.0"\n}\n',
        encoding="utf-8",
    )
    ran: list[object] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        ran.append(kwargs.get("cwd"))
        assert "cloudflare" not in lock.read_text(encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", run)
    update = provider_update(package_file="modules/b/versions.tf")
    known = ["live/.terraform.lock.hcl"]
    assert refresh(tmp_path, [update.package_file], moved=[update], known=known) == tuple(known)
    assert ran == [tmp_path / "live"]


def test_refresh_reads_a_reason_that_terraform_wrapped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale lock file is no failure of the tool: another update can put it right."""
    (tmp_path / ".terraform.lock.hcl").write_text("", encoding="utf-8")
    said = "locked provider 4.0.4 does not match\nconfigured version constraint 4.0.5"
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 1, "", said)
    )
    with pytest.raises(NoSolutionError):
        refresh(tmp_path, ["versions.tf"])


def test_decided_by_names_what_a_lock_file_depends_on(tmp_path: Path) -> None:
    """A change to any of them is a reason to try an update again."""
    for name in ("pyproject.toml", ".python-version", "uv.lock"):
        (tmp_path / name).write_text('source = { editable = "m" }\n', encoding="utf-8")
    assert decided_by(tmp_path, ["m/pyproject.toml"], known=["uv.lock"]) == [
        "m/pyproject.toml",
        "uv.lock",
        "pyproject.toml",
        ".python-version",
    ]


def test_refresh_relocks_a_workspace_once_at_its_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root and its member share one lock file, so one run in the root covers both."""
    (tmp_path / "uv.lock").write_text('source = { virtual = "packages/m" }\n', encoding="utf-8")
    calls: list[Path] = []
    monkeypatch.setattr(programs, "installed", lambda _name: True)
    monkeypatch.setattr(programs, "run", uv_run(calls))

    files = refresh(tmp_path, ["packages/m/pyproject.toml", "pyproject.toml"], known=["uv.lock"])
    assert files == ("uv.lock",)
    assert calls == [tmp_path]


def with_a_module(root: Path) -> None:
    """Write a Terraform configuration that calls one local module, and one outside the root."""
    (root / "module").mkdir()
    (root / ".terraform.lock.hcl").write_text("", encoding="utf-8")
    (root / "main.tf").write_text(
        'module "a" {\n  source = "./module"\n}\nmodule "b" {\n  source = "../outside"\n}\n',
        encoding="utf-8",
    )
    for name in ("providers.tf", "module/versions.tf"):
        (root / name).write_text("", encoding="utf-8")


def test_a_directory_named_like_a_configuration_file_is_not_read(tmp_path: Path) -> None:
    """Reading it raised, and the run ended in the middle of a group."""
    with_a_module(tmp_path)
    (tmp_path / "old.tf").mkdir()
    known = [".terraform.lock.hcl"]
    assert refreshed_with(tmp_path, ["module/versions.tf"], known=known) == tuple(known)


def test_decided_by_names_every_file_of_the_projects_a_lock_file_covers(tmp_path: Path) -> None:
    """A cap in a workspace member, or in another .tf file, can be what a later group lifts."""
    with_a_module(tmp_path)
    assert decided_by(tmp_path, ["main.tf"], known=[".terraform.lock.hcl"]) == [
        "main.tf",
        ".terraform.lock.hcl",
        "providers.tf",
        "module/versions.tf",
    ]
    (tmp_path / "app").mkdir()
    for name in ("pyproject.toml", "app/pyproject.toml"):
        (tmp_path / name).write_text("[project]\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text('source = { editable = "app" }\n', encoding="utf-8")
    assert decided_by(tmp_path, ["pyproject.toml"], known=["uv.lock"]) == [
        "pyproject.toml",
        "uv.lock",
        "app/pyproject.toml",
    ]


def test_a_broken_link_to_a_lock_file_covers_nothing(tmp_path: Path) -> None:
    """Reading it for the projects it covers raised, and the run ended with a traceback."""
    with_uv_project(tmp_path)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "uv.lock").symlink_to("gone")
    known = ["uv.lock", "other/uv.lock"]
    assert refreshed_with(tmp_path, ["pyproject.toml"], known=known) == ("uv.lock",)


def test_maintain_refuses_a_manifest_that_is_outside_the_repository(tmp_path: Path) -> None:
    """The package manager would write to it through the link."""
    root = tmp_path / "repo"
    root.mkdir()
    with_npm_project(root)
    (root / "package.json").rename(tmp_path / "package.json")
    (root / "package.json").symlink_to(tmp_path / "package.json")
    with pytest.raises(LockError, match=r"package\.json is a link to a file outside"):
        maintain(root, [("npm", "package.json")])


def test_only_files_in_the_repository_are_read(tmp_path: Path) -> None:
    """A directory named uv.lock raised, and a link was read wherever it led."""
    root = tmp_path / "repo"
    (root / "uv.lock").mkdir(parents=True)
    assert refreshed_with(root, ["pyproject.toml"]) == ()

    (tmp_path / "outside.tf").write_text("", encoding="utf-8")
    (root / "main.tf").symlink_to(tmp_path / "outside.tf")
    (root / "own.tf").write_text("", encoding="utf-8")
    assert TERRAFORM.files_in(root, "") == ["own.tf"]


def test_a_tofu_file_is_locked_with_opentofu_whatever_the_lock_file_says(tmp_path: Path) -> None:
    """Terraform does not read it, and a lock file with no provider names no registry."""
    lock = tmp_path / ".terraform.lock.hcl"
    lock.write_text("", encoding="utf-8")
    assert owner_of(lock, "main.tofu") is OPENTOFU
    assert owner_of(lock, "main.tf") is TERRAFORM
