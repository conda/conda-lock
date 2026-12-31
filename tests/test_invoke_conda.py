import logging
import os
import subprocess
import sys
import time

from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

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


def _replacement_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "conda_lock.invoke_conda"
        and record.levelno == logging.WARNING
        and "UTF-8" in record.getMessage()
    ]


@pytest.mark.parametrize(
    (
        "stdout_bytes",
        "stderr_bytes",
        "expected_stdout",
        "expected_stderr",
        "expected_warnings",
    ),
    [
        (
            b"clean stdout\n",
            b"clean stderr\n",
            ("clean stdout",),
            ("clean stderr",),
            0,
        ),
        (
            b"start\xff end\n",
            b"clean stderr\n",
            ("start\ufffd end",),
            ("clean stderr",),
            1,
        ),
        (
            b"clean stdout\n",
            b"failed\xfe here\n",
            ("clean stdout",),
            ("failed\ufffd here",),
            1,
        ),
        (
            b"start\xff end\nsecond\xfe line\n",
            b"failed\xfe here\nsecond\xff err\n",
            ("start\ufffd end", "second\ufffd line"),
            ("failed\ufffd here", "second\ufffd err"),
            1,
        ),
    ],
    ids=["clean-streams", "stdout-only", "stderr-only", "both-streams-warn-once"],
)
def test_non_utf8_output_preserves_command_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    stdout_bytes: bytes,
    stderr_bytes: bytes,
    expected_stdout: tuple[str, ...],
    expected_stderr: tuple[str, ...],
    expected_warnings: int,
) -> None:
    script = (
        "import sys; "
        f"sys.stdout.buffer.write({stdout_bytes!r}); sys.stdout.buffer.flush(); "
        f"sys.stderr.buffer.write({stderr_bytes!r}); sys.stderr.buffer.flush(); "
        "sys.exit(7)"
    )
    with (
        caplog.at_level(logging.WARNING, logger="conda_lock.invoke_conda"),
        pytest.raises(subprocess.CalledProcessError) as exc_info,
    ):
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", script],
            check_call=True,
        )

    assert exc_info.value.returncode == 7
    for line in expected_stdout:
        assert line in exc_info.value.stdout
    for line in expected_stderr:
        assert line in exc_info.value.stderr
    assert len(_replacement_warnings(caplog)) == expected_warnings


def test_non_utf8_stdout_drains_large_output_without_hanging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Exceed OS pipe buffer sizes after an early invalid byte on stdout while
    # stderr remains open, verifying the stdout reader thread keeps draining.
    script = (
        "import sys; "
        r"sys.stdout.buffer.write(b'bad\xff header\n'); "
        r"chunk = b'x' * 1024 + b'\n'; "
        "sys.stdout.buffer.writelines(chunk for _ in range(512)); "
        r"sys.stdout.buffer.write(b'tail marker\n'); "
        "sys.stdout.buffer.flush(); "
        r"sys.stderr.buffer.write(b'stderr after large stdout\n'); "
        "sys.exit(7)"
    )
    with (
        caplog.at_level(logging.WARNING, logger="conda_lock.invoke_conda"),
        pytest.raises(subprocess.CalledProcessError) as exc_info,
    ):
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", script],
            check_call=True,
        )

    assert exc_info.value.returncode == 7
    assert "bad\ufffd header" in exc_info.value.stdout
    assert "tail marker" in exc_info.value.stdout
    assert "stderr after large stdout" in exc_info.value.stderr
    assert len(_replacement_warnings(caplog)) == 1


def test_non_utf8_hidden_debug_stdout_warns_only_when_shown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad_stdout_ok = r"import sys; sys.stdout.buffer.write(b'hidden\xff\n')"
    bad_stderr_ok = r"import sys; sys.stderr.buffer.write(b'shown\xfe\n')"
    bad_stdout_fail = (
        r"import sys; sys.stdout.buffer.write(b'replayed\xff\n'); sys.exit(1)"
    )

    with caplog.at_level(logging.INFO):
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", bad_stdout_ok],
            check_call=True,
            stdout_level=logging.DEBUG,
        )
        assert _replacement_warnings(caplog) == []

        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", bad_stderr_ok],
            check_call=True,
            stdout_level=logging.DEBUG,
        )
        assert len(_replacement_warnings(caplog)) == 1
        caplog.clear()

        with pytest.raises(subprocess.CalledProcessError):
            _invoke_conda(
                sys.executable,
                prefix=str(tmp_path / "env"),
                name=None,
                command_args=["-c", bad_stdout_fail],
                check_call=True,
                stdout_level=logging.DEBUG,
            )
        assert any(
            record.name == "root"
            and record.levelno == logging.INFO
            and record.getMessage() == "replayed\ufffd"
            for record in caplog.records
        )
        assert len(_replacement_warnings(caplog)) == 1
        caplog.clear()

    with caplog.at_level(logging.DEBUG):
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", bad_stdout_ok],
            check_call=True,
            stdout_level=logging.DEBUG,
        )
        assert len(_replacement_warnings(caplog)) == 1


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


def test_determine_conda_executable_reuses_ensure_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ensure() probes --version once and seeds describe_executable()'s cache."""
    counter = tmp_path / "count.txt"
    script = tmp_path / "count_mm.py"
    script.write_text(
        "import pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\n"
        "print('2.10.0')\n"
    )
    if sys.platform == "win32":
        executable = tmp_path / "micromamba.bat"
        executable.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\n')
    else:
        executable = tmp_path / "micromamba"
        executable.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        executable.chmod(0o755)

    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("PATH", str(executable.parent))

    selected = determine_conda_executable(None, mamba=False, micromamba=True)
    assert Path(selected) == executable
    assert is_micromamba(selected)
    assert describe_executable(selected).version == Version("2.10.0")
    assert counter.read_text() == "1"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows command lookup searches the working directory by default",
)
def test_bare_name_does_not_probe_working_directory(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd_dir = tmp_path / "project"
    cwd_dir.mkdir()
    marker = tmp_path / "cwd_executed"
    cwd_trap = cwd_dir / "my-solver"
    cwd_trap.write_text(f'#!/bin/sh\n: > "{marker}"\necho 2.10.0\n')
    cwd_trap.chmod(0o755)

    monkeypatch.chdir(cwd_dir)
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    with pytest.raises(FileNotFoundError):
        describe_executable("my-solver")
    assert not marker.exists()

    path_conda = fake_executable("conda", "conda 24.11.3")
    monkeypatch.setenv("PATH", str(path_conda.parent))
    # Neither a same-named file in cwd nor a missing bare name is executed or
    # silently ignored in favor of another solver.
    for missing_bare in ["my-solver", "missing-solver"]:
        with pytest.raises(RuntimeError, match="Could not find the conda executable"):
            determine_conda_executable(missing_bare, mamba=False, micromamba=False)
        assert not marker.exists()

    path_solver = fake_executable("my-solver", "2.10.0")
    monkeypatch.setenv("PATH", str(path_solver.parent))
    selected = determine_conda_executable("my-solver", mamba=False, micromamba=False)
    assert Path(selected) == path_solver
    assert describe_executable(selected).flavor == "micromamba"
    assert not marker.exists()


def test_explicit_directory_does_not_fall_back_to_discovery(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from click.testing import CliRunner

    from conda_lock.conda_lock import main

    fallback_conda = fake_executable("conda", "conda 24.11.3")
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("PATH", str(fallback_conda.parent))

    project_dir = tmp_path / "project"
    subdir = project_dir / "dir-solver"
    subdir.mkdir(parents=True)
    env_yml = project_dir / "environment.yml"
    env_yml.write_text("channels:\n  - conda-forge\ndependencies:\n  - tzdata\n")
    lockfile = project_dir / "conda-lock.yml"
    monkeypatch.chdir(project_dir)

    for directory_arg in [
        "dir-solver",
        os.curdir,
        os.path.join(os.curdir, "dir-solver"),
        str(subdir),
    ]:
        with pytest.raises(RuntimeError, match="Could not find the conda executable"):
            determine_conda_executable(directory_arg, mamba=False, micromamba=False)

    result = CliRunner().invoke(
        main,
        [
            "lock",
            "-f",
            str(env_yml),
            "--conda",
            str(subdir),
            "--lockfile",
            str(lockfile),
        ],
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, RuntimeError)
    assert not lockfile.exists()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows locks the current working directory"
)
def test_describe_executable_absolute_path_with_deleted_cwd(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
) -> None:
    executable = fake_executable("mm", "2.10.0")
    vanished = tmp_path / "vanished"
    vanished.mkdir()
    original_cwd = Path.cwd()
    os.chdir(vanished)
    try:
        try:
            vanished.rmdir()
        except OSError:
            pytest.skip("filesystem does not allow removing the working directory")
        described = describe_executable(executable)
        assert (described.path, described.flavor, described.version) == (
            executable,
            "micromamba",
            Version("2.10.0"),
        )
    finally:
        os.chdir(original_cwd)


@pytest.mark.parametrize("name", ["conda", "custom-conda-wrapper"])
def test_conda_exe_conda_or_wrapper_is_selected_by_version_probe(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    executable = fake_executable(name, "conda 24.11.3")
    monkeypatch.setenv("CONDA_EXE", str(executable))
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    assert _ensureconda(conda=True) == executable
    selected = determine_conda_executable(None, mamba=False, micromamba=False)
    assert Path(selected) == executable
    assert describe_executable(selected).flavor == "conda"


@pytest.mark.parametrize(
    ("name", "version_output", "flavor"),
    [
        ("conda", "2.10.0", "micromamba"),
        ("micromamba", "2.10.0", "micromamba"),
        ("mm", "2.10.0", "micromamba"),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", "mamba"),
    ],
)
def test_conda_exe_with_mamba_or_micromamba_matches_its_probed_flavor(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str,
    flavor: str,
) -> None:
    executable = fake_executable(name, version_output)
    monkeypatch.setenv("CONDA_EXE", str(executable))
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    assert _ensureconda(conda=True) is None
    assert (
        _ensureconda(
            mamba=(flavor == "mamba"),
            micromamba=(flavor == "micromamba"),
        )
        == executable
    )

    selected = determine_conda_executable(executable, mamba=False, micromamba=False)
    assert Path(selected) == executable
    assert describe_executable(selected).flavor == flavor


def test_invoke_conda_closes_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pytest replaces fd 0 with /dev/null by default; record Popen's stdin
    # argument and put readable data on fd 0 so this test fails under normal
    # pytest capture if stdin=subprocess.DEVNULL is removed.
    seen_stdin: list[object] = []
    real_popen = invoke_conda.subprocess.Popen

    def recording_popen(*args: Any, **kwargs: Any) -> Any:
        seen_stdin.append(kwargs.get("stdin"))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(invoke_conda.subprocess, "Popen", recording_popen)

    read_fd, write_fd = os.pipe()
    saved_stdin = os.dup(0)
    try:
        os.write(write_fd, b"y\n")
        os.close(write_fd)
        write_fd = -1
        os.dup2(read_fd, 0)
        program = "import sys; sys.exit(0 if sys.stdin.read() == '' else 2)"
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", program],
            check_call=True,
        )
        assert os.read(0, 2) == b"y\n"
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(read_fd)
        if write_fd != -1:
            os.close(write_fd)
    assert seen_stdin == [subprocess.DEVNULL]


def test_invoke_conda_logs_stdout_at_the_requested_level(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    program = "import sys; print('to stdout'); print('to stderr', file=sys.stderr)"
    failing_program = f"{program}; sys.exit(1)"

    def root_records() -> list[tuple[str, int]]:
        found = [
            (record.getMessage(), record.levelno)
            for record in caplog.records
            if record.name == "root"  # what the program printed
        ]
        caplog.clear()
        return found

    with caplog.at_level(logging.DEBUG):
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", program],
        )
        assert dict(root_records()) == {
            "to stdout": logging.INFO,
            "to stderr": logging.ERROR,
        }
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", program],
            stdout_level=logging.DEBUG,
        )
        assert dict(root_records()) == {
            "to stdout": logging.DEBUG,
            "to stderr": logging.ERROR,
        }
        # When DEBUG is already enabled, a failure does not emit stdout twice.
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", failing_program],
            stdout_level=logging.DEBUG,
        )
        assert sorted(root_records()) == [
            ("to stderr", logging.ERROR),
            ("to stdout", logging.DEBUG),
        ]

    with caplog.at_level(logging.INFO):
        _invoke_conda(
            sys.executable,
            prefix=str(tmp_path / "env"),
            name=None,
            command_args=["-c", program],
            stdout_level=logging.DEBUG,
        )
        assert dict(root_records()) == {"to stderr": logging.ERROR}
        # When the command exits nonzero, collected stdout diagnostics (such as
        # libmamba's overwrite-refusal prompt) are surfaced at INFO.
        with pytest.raises(subprocess.CalledProcessError):
            _invoke_conda(
                sys.executable,
                prefix=str(tmp_path / "env"),
                name=None,
                command_args=["-c", failing_program],
                check_call=True,
                stdout_level=logging.DEBUG,
            )
        assert dict(root_records()) == {
            "to stdout": logging.INFO,
            "to stderr": logging.ERROR,
        }


@pytest.fixture
def no_automatic_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    def ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("ensureconda must not be asked for another executable")

    monkeypatch.setattr(invoke_conda, "ensure", ensure)


@pytest.mark.parametrize(
    "requested",
    [
        "",
        "conda-lock-test-typo",  # no such command
        os.path.join("typo", "micromamba"),  # no such file
        ".",
        "a-directory",
        os.path.join(".", "a-directory"),
    ],
)
def test_determine_conda_executable_fails_if_the_requested_one_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_automatic_selection: None,
    requested: str,
) -> None:
    (tmp_path / "a-directory").mkdir()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="Could not find the conda executable") as e:
        determine_conda_executable(requested, mamba=True, micromamba=True)
    assert repr(requested) in str(e.value)


def test_determine_conda_executable_finds_the_requested_command_on_path(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    no_automatic_selection: None,
) -> None:
    executable = fake_executable("conda-lock-test-conda", "conda 24.11.3")
    monkeypatch.setenv("PATH", str(executable.parent), prepend=os.pathsep)
    found = determine_conda_executable(
        "conda-lock-test-conda", mamba=False, micromamba=False
    )
    assert Path(found) == executable


def test_determine_conda_executable_finds_the_requested_path_without_extension(
    fake_executable: Callable[[str, str], Path], no_automatic_selection: None
) -> None:
    # On Windows the stand-in is a .bat file; elsewhere it has no extension.
    executable = fake_executable("mm", "2.10.0")
    found = determine_conda_executable(
        str(executable.with_suffix("")), mamba=False, micromamba=False
    )
    assert Path(found) == executable


def test_determine_conda_executable_returns_the_requested_path(
    fake_executable: Callable[[str, str], Path], no_automatic_selection: None
) -> None:
    executable = fake_executable("mm", "2.10.0")
    assert determine_conda_executable(executable, mamba=True, micromamba=False) == (
        executable
    )
    assert determine_conda_executable(
        str(executable), mamba=False, micromamba=False
    ) == str(executable)


@pytest.mark.skipif(sys.platform == "win32", reason="every file is executable")
def test_determine_conda_executable_fails_if_the_requested_file_cannot_run(
    tmp_path: Path, no_automatic_selection: None
) -> None:
    not_executable = tmp_path / "micromamba"
    not_executable.write_text("#!/bin/sh\necho 2.10.0\n")
    with pytest.raises(PermissionError, match="Not an executable file"):
        determine_conda_executable(not_executable, mamba=False, micromamba=False)


def test_determine_conda_executable_fails_if_nothing_is_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(invoke_conda, "ensure", lambda targets, **kwargs: None)
    with pytest.raises(RuntimeError, match="Could not find conda"):
        determine_conda_executable(None, mamba=True, micromamba=True)


@pytest.mark.parametrize(
    ("name", "version_output", "exit_code"),
    [
        ("conda", "conda 4.6.14", 0),
        ("conda", "conda 0.0.0.dev0+placeholder", 0),
        ("micromamba", "0.7.14", 0),
        ("micromamba", "2.9.0rc0", 0),
        ("mamba", "mamba 1.5.3\nconda 23.11.0", 0),
        ("micromamba", "The following argument was not expected", 109),
        ("conda", None, None),  # broken launch
    ],
)
def test_automatic_discovery_skips_outdated_or_broken_executables(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str | None,
    exit_code: int | None,
) -> None:
    if version_output is None:
        bad_dir = tmp_path / "broken-bin"
        bad_dir.mkdir()
        if sys.platform == "win32":
            bad = bad_dir / f"{name}.exe"
            bad.write_text("not a PE binary\n")
        else:
            bad = bad_dir / name
            bad.write_text("#!/nonexistent/conda-lock-test-interpreter\n")
            bad.chmod(0o755)
    else:
        bad = fake_executable(name, version_output)
        if exit_code:
            exit_line = (
                f"exit /b {exit_code}"
                if sys.platform == "win32"
                else f"exit {exit_code}"
            )
            bad.write_text(bad.read_text() + exit_line + "\n")

    fallback = (
        fake_executable("micromamba", "2.10.0")
        if name == "micromamba"
        else fake_executable("conda", "conda 24.11.3")
    )
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(bad.parent), str(fallback.parent)]))

    selected = determine_conda_executable(
        None, mamba=True, micromamba=(name == "micromamba")
    )
    assert Path(selected) == fallback


def test_automatic_discovery_accepts_older_mamba_with_compatible_conda(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mamba = fake_executable("mamba", "mamba 1.5.3\nconda 23.10.0")
    fallback_conda = fake_executable("conda", "conda 24.11.3")
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.delenv("MAMBA_EXE", raising=False)
    monkeypatch.setenv("ENSURECONDA_DATA_DIR", str(tmp_path / "no-conda-here"))
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(mamba.parent), str(fallback_conda.parent)])
    )
    real_determine = invoke_conda.determine_conda_version
    conda_version_probes: list[object] = []

    def counting_determine(exe: Path) -> Version:
        conda_version_probes.append(exe)
        return real_determine(exe)

    monkeypatch.setattr(invoke_conda, "determine_conda_version", counting_determine)
    assert Path(determine_conda_executable(None, mamba=True, micromamba=False)) == mamba
    assert conda_version_probes == [mamba]


@pytest.mark.parametrize(
    ("name", "version_output", "problem"),
    [
        (
            "conda",
            "conda 4.6.14",
            "conda 4.6.14 at {path} is too old: conda-lock needs conda 4.7 or newer",
        ),
        ("conda", "conda 4.7.5", None),
        (
            "conda_standalone",
            "conda 4.6.14",
            "conda_standalone 4.6.14 at {path} is too old: conda-lock needs conda_standalone 4.7 or newer",
        ),
        (
            "micromamba",
            "0.7.14",
            "micromamba 0.7.14 at {path} is too old: conda-lock needs micromamba 0.8 or newer",
        ),
        ("mm", "0.7.14", "micromamba 0.7.14 at {path} is too old"),
        ("micromamba", "0.8.0", None),
        ("micromamba", "2.9.0rc0", None),
        ("mamba", "mamba 0.18.2\nconda 4.12.0", None),
        ("mamba", "mamba 1.5.3\nconda 23.10.0", None),
        ("mamba", "mamba 1.5.3\nconda not-a-version", None),
        (
            "mamba",
            "mamba 1.5.3\nconda 23.11.0",
            "mamba 1.5.3 at {path} cannot run the conda 23.11.0 it is installed with",
        ),
        ("mamba", "mamba 1.5.4\nconda 23.11.0", None),
        ("mamba", "2.0.0", None),
        ("conda", "conda 0.0.0.dev0+placeholder", None),
        ("micromamba", "not a version", None),
        ("wrapper", "usage: wrapper", None),
    ],
)
def test_explicit_conda_executable_rejects_versions_below_minimum(
    fake_executable: Callable[[str, str], Path],
    name: str,
    version_output: str,
    problem: str | None,
) -> None:
    executable = fake_executable(name, version_output)
    if problem is None:
        assert (
            determine_conda_executable(executable, mamba=True, micromamba=False)
            == executable
        )
    else:
        with pytest.raises(RuntimeError) as e:
            determine_conda_executable(executable, mamba=True, micromamba=False)
        assert problem.format(path=executable) in str(e.value)
        assert "Upgrade it, or select another executable with --conda." in str(e.value)


def test_explicit_conda_executable_propagates_failed_version_probe(
    fake_executable: Callable[[str, str], Path],
) -> None:
    executable = fake_executable(
        "micromamba", "The following argument was not expected"
    )
    exit_line = "exit /b 109" if sys.platform == "win32" else "exit 109"
    executable.write_text(executable.read_text() + exit_line + "\n")
    with pytest.raises(subprocess.CalledProcessError) as e:
        determine_conda_executable(executable, mamba=True, micromamba=False)
    assert e.value.returncode == 109
