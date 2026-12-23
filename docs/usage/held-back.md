---
icon: lucide/pause
---

# What is held back

Nothing is applied quietly past a hold, and nothing is dropped quietly either. Whatever is held is
listed at the end of the run with its reason:

```console
Held back:
  ghcr.io/atuinsh/atuin -> 19.0.0 (major, use --major to include it)
  python -> 3.15 (skipped by configuration)
```

The reasons follow.

## Majors

An update Renovate calls `major` waits until you pass `--major`.

This is about a blind spot, not about majors being scary. Renovate can be configured to send some
updates to the dependency dashboard for approval by hand, with `dependencyDashboardApproval`. It
resolves that per package, and the report does not carry the answer. Holding every major is the only
reading that cannot contradict your configuration.

```bash
rnv --major
```

## Updates Renovate would not open yet

An update still waiting out `minimumReleaseAge` carries `pendingChecks` in the report. Renovate
would not open a pull request for it yet, so this does not apply it yet either.

Renovate does not make a security fix wait: its `vulnerabilityAlerts` configuration sets no
`minimumReleaseAge`. So a security fix is not pending in the report, and this tool applies it.

## Renames

When Renovate wants to replace a dependency with a different one, the report carries a `newName`.
That is not a version bump, and this tool does not write it. Do it by hand.

## Lock file updates

Sometimes the range in the manifest already allows the new version. An npm `^2.49.0` covers
`2.49.1`, so nothing in `package.json` changes and only the lock file beside it moves. A transitive
dependency, which the manifest does not list, moves the same way. Renovate marks these
`isLockfileUpdate`.

There is no text to replace, so moving the lock file takes the package manager. For a `uv.lock`
beside the `pyproject.toml`, this tool runs uv, and for a `package-lock.json` beside the
`package.json`, it runs npm. See [Lock file updates](../how-it-works/commits.md#lock-file-updates).

Renovate's security fixes are lock file updates by default, because its `vulnerabilityAlerts` set
`rangeStrategy: "update-lockfile"`. To raise the floor in the manifest instead, set
`rangeStrategy: "bump"` inside `vulnerabilityAlerts` in your Renovate configuration.

An npm alias, such as `"foo": "npm:bar@^1.0.0"`, is also held. To move an alias, npm needs a command
that names both the alias and the package. This tool does not run that form.

Any other lock file update is held, for example one for a `yarn.lock` or a `.terraform.lock.hcl`,
with this reason:

```console
Held back:
  lodash -> 4.17.22 (a lock file update this tool cannot make, the manifest does not change)
```

If git does not track the lock file, for example because `.gitignore` lists it, the update is held.
A commit cannot carry that lock file:

```console
Held back:
  osls -> 4.5.0 (a lock file update, and git does not track the lock file)
```

`--no-lock` holds every lock file update, because the package manager does not run. The reason then
names the flag:

```console
Held back:
  osls -> 4.5.0 (a lock file update, which --no-lock leaves to you)
```

## Updates that do not lock

Sometimes the new floor in `pyproject.toml` conflicts with another dependency. For example, a
package you depend on caps `opentelemetry-sdk` below the version Renovate proposes. Then `uv lock`
finds no solution, and Renovate's own pull request would fail its lock file update. For npm, the
same case is a peer dependency conflict, which npm reports as `ERESOLVE`.

Only the updates that conflict are held. The tool runs the package manager with fewer and fewer
updates of the group until it knows which ones do not lock, and commits the others. The package
manager's explanation is printed, and the updates left out are listed with this reason:

```console
renovate-apply: deps: update python-development does not lock, so it goes in without mypy. uv lock failed in .:
error: No solution found when resolving dependencies
...
applied  deps: update python-development
    faker  >=40.69.0 -> >=40.83.0
    prek   >=0.6.0 -> >=0.6.2
    uv.lock  refreshed

Held back:
  mypy -> >=2.5.0 (the lock file finds no solution for it, see above)
```

Some updates of a group are never split:

- Two uses of one dependency in one directory.
- A package and the pre-commit hook of the same tool, such as `ruff` and
    `astral-sh/ruff-pre-commit`. If the package is held, the hook is held too.
- A package and an image of the same name that go to the same version.

If two updates exclude each other, the one that comes first in the report is applied.

After the last group, the updates that did not lock are tried again, because a later group can
remove the conflict. If two updates from different branches lock only together, for example a new
major and the plugin that supports it, they are applied in one commit that names both branches.

The search does not try every combination. It finds updates that need each other when the package
manager's error names them, when only one other update is in the way, or when there are few enough
left to try them in pairs.

If nothing in the group locks, the group is undone: every file it edited is put back as it was, the
lock file included. An update that does not lock does not fail the run. Run it again when the
dependency that blocks the update releases a version that allows it.

A version that the package manager cannot use for another reason counts as an update that does not
lock: a `.python-version` that `requires-python` excludes, or an npm version that `min-release-age`
refuses.

Each try is one run of the package manager, or two for npm. An update is not tried again if nothing
that decides whether it locks changed since the last try.

A dry run does not refresh lock files, so it lists such an update as one it would apply.

If the package manager fails for any other reason, for example a release that does not build, the
update that causes it fails, and the rest of its group is applied. If the package manager does not
run at all, for example without a network, the whole group fails and is undone.

## One line that two managers found

A custom regex manager in your Renovate configuration can match a line that a built-in manager also
reads. For example, a regex manager and the `github-actions` manager can both read the
`wranglerVersion` input of `cloudflare/wrangler-action`. Renovate then reports the line twice, on
two branches.

If both updates write the same new text, the first one is applied and the second one is held:

```console
Held back:
  wrangler -> 4.148.0 (the same edit as the github-actions update, in renovate/github-actions-(minor+patch))
```

If the two updates write different text, both are kept. The second one then fails, because the first
one changed the line.

## A new version and a new digest in one branch

A dependency pinned to a digest can have two updates on the same branch: a new version, and a new
digest of the version it has now. Both rewrite the same text, so only one of them can be applied.

Renovate keeps the first update of the branch and drops the other ("Ignoring upgrade collision").
This tool does the same, and lists the dropped one:

```console
Held back:
  docker -> 29.8.2-cli, new digest (renovate/stack-images updates the same text to 29.9.0-cli)
```

## One line that two branches update

With `--major`, one line can have two updates on two branches: the next minor and the next major.
For example, `serverless-domain-manager` at `10.3.1` can go to `10.5.1` and to `11.0.1`. Renovate
opens two pull requests. After you merge the minor one, Renovate rebases the major one onto it.

This tool does the same. The minor is committed first. Then the major is applied to the line that
the minor wrote, and it is committed as a second step:

```console
applied  deps: update serverless-domain-manager to 10.5.1
    serverless-domain-manager  10.3.1 -> 10.5.1
applied  deps: update serverless-domain-manager to 11.0.1
    serverless-domain-manager  10.5.1 -> 11.0.1
```

The other steps of one line follow each other in the same way. For example, Renovate opens one
branch for each major with `separateMultipleMajor`, and a patch branch before the minor branch with
`separateMinorPatch`. Each step is applied to the line that the step before it wrote.

A lock file update does not change the line in `package.json`, so it is not part of these steps.

If the minor does not lock, or its release does not build, the major is tried without it at the end
of the run: first on its own, then together with the other updates that wait. If the major locks,
the minor is the one that is left out, because the major went past it.

If the major does not lock either, or if the edit of the minor fails, the major is held too:

```console
Held back:
  serverless-domain-manager -> 11.0.1 (rebased onto renovate/non-major, which was not applied)
```

A step also follows a pin or a new digest of the line on another branch, because Renovate rebases it
in the same way after that merge. If the report has no digest for the version of that step, the step
is held: the line would pair the new version with the digest of the old one.

Any other pair of updates to one line on two branches has no order to follow. For example, the major
comes before the minor in the report, or the second update is a new digest of the current version.
The first update is applied, and the second is held:

```console
Held back:
  serverless-domain-manager -> 10.5.1 (renovate/major-serverless-domain-manager updates the same text to 11.0.1)
```

## Anything named in `--skip`

Your answer to the same blind spot as majors, for updates that are not majors:

```bash
rnv --skip python
```

A repository that keeps `requires-python` on the dependency dashboard writes this once in
`pyproject.toml` and stops being asked:

```toml
[tool.renovate-apply]
skip = ["python"]
```

!!! note

    `--skip` is matched here, against the report. It does not reach Renovate, so a skipped dependency is
    still looked up. It is held at the last moment, and listed.
