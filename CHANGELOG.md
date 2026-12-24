# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-24

### Added

- Terraform and OpenTofu: `.terraform.lock.hcl` is relocked with the `.tf` file whose provider
  constraint changed, and `--lock-maintenance` upgrades it. Before, the commit kept the old version
  in the lock file, and `init` refused it.
- A replacement template can name `datasource`, `versioning`, `depType`, `manager`, `packageFile`,
  `updateType`, `newMajor`, `newMinor` and `newPatch`.

### Changed

- One update that does not lock no longer holds back the rest of its group. The updates that
  conflict are found and left out, then tried again after the last group, on their own and together
  with the ones left out of other groups.
- An update whose text is not in the file, or whose release does not build, no longer fails the rest
  of its group.
- An edit to a workspace member, a path dependency, or a local Terraform module refreshes the lock
  files that cover it, wherever they are.
- A major is applied without the minor before it on the same line, if only the minor does not lock.

### Fixed

- A file that holds only a version, such as `.python-version` or `.nvmrc`, is updated. Before, the
  edit stopped because no name comes before the version.
- npm: a peer dependency conflict is found before the commit. Before, npm accepted it with a
  warning, and `npm ci` refused the lock file.
- A failed `git ls-files` stops the run. Before, no lock file was refreshed.
- A custom manager with no `autoReplaceStringTemplate` could write a digest that does not exist: the
  version was also replaced inside the digest and inside the dependency's name.
- An update that moves a version and its digest fails when the file's text holds only one of them.
  Before, the new version was written beside the old digest.
- `directory` is no longer read from the repository's `pyproject.toml`: it could send the run to
  another repository.
- Windows: `npm`, `npx` and a `renovate` installed with npm are found. They are `.cmd` files there.
- Output that is not UTF-8 no longer stops the run in the middle of a group.
- Ctrl-C while a lock file is refreshed puts the manifest and the lock file back.
- Work that was staged or edited while Renovate scanned could be committed with the first group. The
  working copy is checked again after the scan.
- A `[tool.ruff]` table above the dependencies made ruff claim the version of every dependency below
  it: the update stopped, or it edited another dependency of the same version.
- An update was refused when its version was also in a settings table, such as `required-version` of
  `[tool.ruff]`.
- A dependency used twice was updated once when the same group made a line above it shorter.
- An edit went through a symbolic link to a file outside the repository.
- With `--major`, a new version could be written beside the digest that another branch had just
  pinned for the old version.
- TOML tables were not told apart in a file with Windows line endings.
- An update was refused when an exact version, such as `=1.0`, was also the end of a range
  (`>=1.0`).
- An update of an image was refused when the same image with a digest was in the file too.
- A line that two managers found was updated twice, and failed, when it was the second of two equal
  lines and one manager found only that one.
- With `--major`, two majors of one line that the report lists out of order no longer write a
  downgrade. The earlier one is held.
- The image of a GitHub action that is written as `docker://image:tag` is updated.
- A version was found inside a longer one: `7.2` in `7.2_alpine`, and `v1.0` in `dev1.0`.
- TOML table headers with spaces or single quotes, such as `[dev-dependencies.'serde']`, are
  recognized. Before, the version could be written in another table.
- The second of two equal versions after one name was skipped without a word.
- A line that a regex manager found too could be matched with another line of the same dependency,
  if a third dependency was at the same version.

## [0.2.0] - 2026-11-13

### Added

- npm: `package-lock.json` is relocked with its `package.json`. A workspace root lock file is not
  refreshed.
- Lock file updates, including transitive ones, are applied:
  `uv lock --upgrade-package name==version` for `uv.lock`, and `npm install name@version` for
  `package-lock.json`.
- With `--major`, each version step of a line is applied on top of the one before it, as after a
  Renovate rebase.
- A group that changes no file is reported as unchanged instead of failing the run.
- `--lock-maintenance` upgrades every `uv.lock` and `package-lock.json` in one more commit, as
  Renovate's lock file maintenance does.

### Changed

- The run must start at the top of the repository, where Renovate finds its configuration.
- An edit stops when the text it would change is in the file more often than the group edits it.
- `renovate-version` and `token` are no longer read from the repository's `pyproject.toml`.

### Fixed

- An edit could land in another dependency's line, such as `redis:7.2` in `bitnami/redis:7.2`.
- A gomod or npm digest update wrote the full hash where the file holds a short one.
- `{{packageName}}` rendered the dependency name, and template fields this tool does not know
  rendered as empty text. Templates that custom managers set on the package file were ignored.
- Only the first copy of a version in a `replaceString` moved.
- A regex manager's second copy of a line was held as a repeat and kept its old version.
- A failed write left a group half applied, and a file that is not UTF-8 stopped the run.
- Lock files that git does not track were relocked and committed.
- Paths with glob characters, such as `app/[id]`, also staged look-alike untracked files.
- An exported `GITHUB_COM_TOKEN` was replaced with an empty one when `gh` had none.
- Digest and pinned digest updates read as version moves.

### Removed

- The pending-hold bypass for `isVulnerabilityAlert`, which Renovate never reports.

## [0.1.1] - 2026-10-11

### Fixed

- A dependency with a new version and a new digest of its current version on the same branch no
  longer fails its group. As Renovate does, the first update is applied and the other is held.

## [0.1.0] - 2026-10-03

First release.

### Added

- `renovate-apply` (also `rnv`): run Renovate over the working copy, read the JSON report it writes,
  and make the edits it describes. One commit per Renovate branch, so a local run and a merged
  grouped pull request produce the same commits.
- The edit is Renovate's own auto-replace: the `replaceString` the manager found and the
  `autoReplaceStringTemplate` it would write back, with the same fallbacks for the managers that
  report one or neither. An update whose text is no longer in the file raises instead of guessing.
- `--dry-run` computes every edit and writes nothing. `--no-commit` writes the files and leaves them
  for one review.
- Majors are held back until `--major`, because the report does not say which of them a repository
  sends to the dependency dashboard for approval. Updates still waiting out `minimumReleaseAge` and
  dependency renames are held too, and everything held is listed with its reason.
- `--prefix` sets the first word of every commit subject, to match `commitMessagePrefix` or the
  semantic-commit type the repository's Renovate configuration uses.
- Any option can be set per repository under `[tool.renovate-apply]` in the `pyproject.toml` of the
  repository being updated, whichever directory the run was started from.
- `uv lock` runs after an edit to a `pyproject.toml` that has a `uv.lock` beside it, and both land
  in the same commit, so a repository whose CI installs with `--locked` stays installable.
  `--no-lock` turns it off.
- `--skip` holds a dependency back by name, as a glob, for the updates a repository sends to the
  dependency dashboard. The report does not say which those are, so naming them is the only way.
- The working copy must be clean before a run that commits, because a commit takes the whole index.
- Git hooks always run. A hook that refuses a commit stops the run and its output is reported.

[0.1.0]: https://github.com/jbsilva/renovate-apply/releases/tag/v0.1.0
[0.1.1]: https://github.com/jbsilva/renovate-apply/releases/tag/v0.1.1
[0.2.0]: https://github.com/jbsilva/renovate-apply/releases/tag/v0.2.0
[0.3.0]: https://github.com/jbsilva/renovate-apply/releases/tag/v0.3.0
[unreleased]: https://github.com/jbsilva/renovate-apply/compare/v0.3.0...HEAD
