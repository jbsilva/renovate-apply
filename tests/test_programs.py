"""Running other programs: found by full path, given no input, and read whatever they print."""

import shutil
import subprocess
import sys

import pytest

from renovate_apply import programs


def test_run_starts_the_program_by_its_full_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows finds npm.cmd by its path, not by the name npm."""
    seen: list[list[str]] = []

    def record(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(shutil, "which", lambda name: f"C:/node/{name}.cmd")
    monkeypatch.setattr(subprocess, "run", record)
    programs.run(["npm", "install"])
    assert seen == [["C:/node/npm.cmd", "install"]]


def test_run_reads_output_that_is_not_utf_8() -> None:
    """A build tool can print any bytes, and its message is still worth showing."""
    script = r"import sys; sys.stderr.buffer.write(b'No solution \xff found')"
    assert programs.run([sys.executable, "-c", script]).stderr.startswith("No solution ")


def test_run_gives_the_program_no_input() -> None:
    """A question that nobody can see must not make the run wait forever."""
    script = "import sys; print(repr(sys.stdin.read()))"
    assert programs.run([sys.executable, "-c", script]).stdout.strip() == "''"
