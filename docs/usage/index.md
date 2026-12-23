---
icon: lucide/terminal
---

# Usage

One command, a handful of flags. The default run scans the current directory, applies what it finds,
and makes one commit per group.

```bash
rnv
```

## The modes

| Command           | What you get                                                                      |
| ----------------- | --------------------------------------------------------------------------------- |
| `rnv --dry-run`   | A list of what would change. Nothing is written.                                  |
| `rnv --no-commit` | The files are written. Nothing is committed. Read `git diff`.                     |
| `rnv --stage`     | The files are written and staged. Nothing is committed. Read `git diff --cached`. |
| `rnv`             | The files are written and committed, one commit per group.                        |

All of them compute every edit. A dry run is not a shallow check: if an edit cannot be placed, the
dry run says so, in the same words a real run would.

## Reading the output

```console
$ rnv
renovate-apply: scanning /home/you/infra ...
applied  deps: update the atuin images
    ghcr.io/atuinsh/atuin  v18.13.3 -> 18.22.0
    postgres               18-alpine, new digest

Held back:
  python -> 3.15 (skipped by configuration)

Committed. Nothing is pushed.
```

The bold line after `applied` is the commit subject. The lines under it are what moved, and they
become the commit body when a group holds more than one thing. Anything found but not applied is
listed under **Held back**, with the reason.

The last line tells you the state of the working copy: `Committed`, `Staged, not committed`,
`Written, not committed`, or `Nothing was written`.

## When a group cannot be applied

An update whose file no longer matches the report is reported and passed over. The rest of its group
and the groups after it are still applied and committed, and the run ends non-zero:

```console
renovate-apply: postgres: 'postgres:18-alpine' is not in stack/compose.yaml. Was it already updated?

1 of 2 groups could not be applied in full.
```

Nothing of that update is written. The
[updates that are never split](held-back.md#updates-that-do-not-lock), such as a package and its
pre-commit hook, fail together.

A failure before the first group stops the whole run: a scan that does not start, or a working copy
that is not clean.

A failed `git add` or `git commit` also stops the run. That group stays staged, and the next commit
takes it in under the wrong message. The groups after it are not tried and count as failed:

```console
renovate-apply: the commit failed, most likely a hook. The files are written and staged,
and nothing was undone:
...
renovate-apply: the run stops here. Groups not tried: 1

2 of 2 groups could not be applied in full.
```

## The working copy must be clean

A run that commits needs a clean tree first, because a commit takes the whole index:

```console
renovate-apply: the working copy has changes to tracked files, and a commit would take them too.
Commit or stash them first:
 M stack/compose.yaml
```

The check runs before the scan and again after it, because the scan leaves time to go on working.

Untracked files are fine and do not stop a run. The commit stages the files the run wrote, by name,
so nothing untracked can reach it.

## Next steps

- [Command reference](command-reference.md): every flag.
- [What is held back](held-back.md): the reasons an update is found but not applied.
