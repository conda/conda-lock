import logging
import os
import subprocess
import sys
import time

from collections.abc import Callable
from pathlib import Path
from typing import IO

import pytest

from ensureconda import CondaExecutable
from packaging.version import Version

from conda_lock import invoke_conda
from conda_lock.invoke_conda import (
    _ensureconda,
    _invoke_conda,
    describe_executable,
    determine_conda_executable,
    is_mamba,
    is_micromamba,
)


FAKE_CONDA = Path(__file__).parent / "test-invoke-conda" / "fake_conda.py"


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX only")
@pytest.mark.parametrize(
    "exception_type", [RuntimeError, KeyboardInterrupt, pytest.fail.Exception]
)
@pytest.mark.parametrize(
    ("child", "grandchild"),
    [
        ("default", "default"),
        ("ignore", "ignore"),
        ("exit", "ignore"),  # The parent exits before the pipes close.
    ],
)
def test_invoke_conda_stops_child_tree_on_exception(
    tmp_path, monkeypatch, child, grandchild, exception_type
):
    monkeypatch.setenv("FAKE_CONDA_CHILD", child)
    monkeypatch.setenv("FAKE_CONDA_GRANDCHILD", grandchild)
    monkeypatch.setattr(invoke_conda, "_TERMINATE_GRACE_SECONDS", 0.5)
    interruption = exception_type("interrupted")

    def fail_once_the_grandchild_is_running(stderr: IO[str]) -> list[str]:
        assert stderr.readline() == "ready\n"
        raise interruption

    monkeypatch.setattr(
        invoke_conda, "_stderr_to_log", fail_once_the_grandchild_is_running
    )

    start = time.monotonic()
    with pytest.raises(exception_type, match="interrupted") as exc_info:
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=[FAKE_CONDA, "create"],
        )
    assert exc_info.value is interruption
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "raises_permission_error"),
    [
        (0, "Z\nZ+\n", "", False),
        (1, "", "", False),
        (0, "S\n", "", True),
        (0, "Z\nS\n", "", True),
        (1, "", "ps failed", True),
        (2, "", "", True),
    ],
)
def test_macos_zombie_process_group(
    monkeypatch, returncode, stdout, stderr, raises_permission_error
):
    permission_error = PermissionError("cannot signal group")

    def deny_signal(pgid, sig):
        raise permission_error

    monkeypatch.setattr(invoke_conda.os, "killpg", deny_signal, raising=False)
    monkeypatch.setattr(invoke_conda.sys, "platform", "darwin")
    monkeypatch.setattr(
        invoke_conda.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, returncode, stdout, stderr
        ),
    )

    if raises_permission_error:
        with pytest.raises(PermissionError) as exc_info:
            invoke_conda._signal_process_group(123, 0)
        assert exc_info.value is permission_error
    else:
        assert invoke_conda._signal_process_group(123, 0) is False


@pytest.mark.parametrize(
    ("name", "version_output", "flavor", "version"),
    [
        ("conda", "conda 24.11.3", "conda", "24.11.3"),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", "mamba", "1.5.12"),
        ("mamba", "2.9.0", "mamba", "2.9.0"),
        ("micromamba", "2.10.0", "micromamba", "2.10.0"),
        # Other names are recognized by what --version prints.
        ("mm", "2.10.0", "micromamba", "2.10.0"),
        ("micromamba-linux-64", "2.10.0", "micromamba", "2.10.0"),
        ("py-solver", "mamba 1.5.12\nconda 24.11.3", "mamba", "1.5.12"),
        ("conda-24", "conda 24.11.3", "conda", "24.11.3"),
    ],
)
def test_describe_executable(
    fake_executable: Callable[[str, str], Path],
    name: str,
    version_output: str,
    flavor: str,
    version: str,
) -> None:
    executable = fake_executable(name, version_output)
    described = describe_executable(executable)
    assert (described.path, described.flavor, described.version) == (
        executable,
        flavor,
        Version(version),
    )
    assert is_micromamba(executable) == (flavor == "micromamba")
    assert is_mamba(str(executable)) == (flavor == "mamba")


def test_describe_executable_treats_an_unrecognized_program_as_conda(
    fake_executable: Callable[[str, str], Path], caplog: pytest.LogCaptureFixture
) -> None:
    executable = fake_executable("wrapper", "usage: wrapper [options]")
    with caplog.at_level(logging.WARNING, logger="conda_lock.invoke_conda"):
        assert describe_executable(executable) == CondaExecutable(
            executable, "conda", None
        )
    assert f"Could not recognize {executable}; treating it as conda" in caplog.text


def test_describe_executable_finds_a_bare_name_on_path(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = fake_executable("conda-lock-test-mm", "2.10.0")
    monkeypatch.setenv("PATH", str(executable.parent), prepend=os.pathsep)
    # ensureconda alone would look for the name in the working directory.
    monkeypatch.chdir(tmp_path)
    assert describe_executable("conda-lock-test-mm") == CondaExecutable(
        executable, "micromamba", Version("2.10.0")
    )


def test_describe_executable_runs_the_program_once(
    fake_executable: Callable[[str, str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = fake_executable("mm", "2.10.0")
    real_identify = invoke_conda.identify
    calls = []

    def identify(path: str) -> CondaExecutable:
        calls.append(path)
        return real_identify(path)

    monkeypatch.setattr(invoke_conda, "identify", identify)
    assert is_micromamba(executable)
    assert not is_mamba(executable)
    assert describe_executable(str(executable)).version == Version("2.10.0")
    # Another spelling of the same file.
    monkeypatch.chdir(executable.parent)
    relative = os.path.join(os.curdir, executable.name)
    assert describe_executable(relative).version == Version("2.10.0")
    assert calls == [str(executable)]


def test_describe_executable_follows_the_working_directory(
    fake_executable: Callable[[str, str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    conda = fake_executable("solver", "conda 24.11.3")
    micromamba = fake_executable("solver", "2.10.0")
    relative = os.path.join(os.curdir, conda.name)

    monkeypatch.chdir(conda.parent)
    assert describe_executable(relative) == CondaExecutable(
        conda, "conda", Version("24.11.3")
    )
    # The same spelling now names another file.
    monkeypatch.chdir(micromamba.parent)
    assert describe_executable(relative) == CondaExecutable(
        micromamba, "micromamba", Version("2.10.0")
    )


def test_describe_executable_requires_a_program(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        describe_executable(tmp_path / "micromamba")
    with pytest.raises(FileNotFoundError):
        describe_executable(tmp_path)


@pytest.mark.parametrize("name", ["micromamba", "mm"])
def test_determine_conda_executable_ignores_the_flavor_of_the_target(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    """ensureconda reports micromamba as conda when CONDA_EXE names it.

    See https://github.com/conda-incubator/ensureconda/issues/182.
    """
    executable = fake_executable(name, "2.10.0")
    monkeypatch.setattr(
        invoke_conda,
        "ensure",
        lambda targets, **kwargs: CondaExecutable(executable, "conda", None),
    )
    selected = determine_conda_executable(None, mamba=False, micromamba=False)
    assert selected == executable
    assert is_micromamba(selected)


@pytest.mark.parametrize(
    ("name", "version_output", "flavor"),
    [
        ("micromamba", "2.10.0", "micromamba"),
        ("mm", "2.10.0", "micromamba"),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", "mamba"),
    ],
)
def test_executable_named_by_conda_exe_is_described_by_what_it_is(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str,
    flavor: str,
) -> None:
    executable = fake_executable(name, version_output)
    monkeypatch.setenv("CONDA_EXE", str(executable))
    monkeypatch.setenv("PATH", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    selected = _ensureconda(conda=True)
    # ensureconda may stop offering such a file to the conda target.
    if selected is not None:
        assert selected == executable
        assert describe_executable(selected).flavor == flavor
