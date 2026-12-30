import json
import logging
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import threading
import time

from collections.abc import Iterator, Sequence
from functools import lru_cache
from logging import getLogger
from typing import IO, Any, Literal, TypeAlias

from ensureconda import CondaExecutable, ensure, identify, which
from ensureconda.api import determine_conda_version, determine_mamba_version
from packaging.version import Version

from conda_lock.models.channel import Channel
from conda_lock.tempdir_manager import mkdtemp_with_cleanup


logger = getLogger(__name__)

PathLike: TypeAlias = str | pathlib.Path

CONDA_PKGS_DIRS: str | None = None
MAMBA_ROOT_PREFIX: str | None = None

_TERMINATE_GRACE_SECONDS = 5.0

# Versions below these floors fail across lock, update, or install (conda < 4.7
# lacks virtual_system; micromamba 0.5-0.7 either locks wrong-subdir packages or
# fails --update). mamba has no standalone floor (0.18.2 works), except that
# mamba <= 1.5.3 cannot run conda >= 23.11 (#577).
MINIMUM_VERSIONS: dict[str, Version] = {
    "micromamba": Version("0.8"),
    "conda": Version("4.7"),
    "conda_standalone": Version("4.7"),
}

_IDENTIFIED: dict[str, CondaExecutable] = {}


def _incompatible_mamba_conda(executable: CondaExecutable) -> Version | None:
    """Return the paired conda version if mamba < 1.5.4 cannot run it (#577)."""
    if (
        executable.flavor != "mamba"
        or executable.version is None
        or executable.version >= Version("1.5.4")
    ):
        return None
    try:
        conda_version = determine_conda_version(executable.path)
    except (ValueError, UnicodeDecodeError):
        return None
    return conda_version if conda_version >= Version("23.11") else None


def _ensureconda(
    mamba: bool = False,
    micromamba: bool = False,
    conda: bool = False,
    conda_exe: bool = False,
) -> pathlib.Path | None:
    targets = [
        f"{flavor}>={MINIMUM_VERSIONS[flavor]}"
        if flavor in MINIMUM_VERSIONS
        else flavor
        for flavor, wanted in [
            ("mamba", mamba),
            ("micromamba", micromamba),
            ("conda", conda),
            ("conda_standalone", conda_exe),
        ]
        if wanted
    ]
    found = ensure(targets, install="per-target")
    if found is not None and found.flavor == "mamba":
        skip_reason: str | None = None
        try:
            bad_conda = _incompatible_mamba_conda(found)
            if bad_conda is not None:
                skip_reason = f"incompatible with conda {bad_conda}"
        except (subprocess.SubprocessError, OSError) as error:
            skip_reason = str(error)
        if skip_reason is not None:
            logger.warning("Skipping %s: %s", found.path, skip_reason)
            targets = ["mamba>=1.5.4" if t == "mamba" else t for t in targets]
            found = ensure(targets, install="per-target")
    if found is None:
        return None
    _IDENTIFIED[os.fspath(found.path)] = found
    return found.path


def _find_executable(conda_executable: PathLike) -> PathLike:
    """Find the executable the user asked for: a path, or a command on PATH."""
    resolved = which(conda_executable)
    if resolved is None:
        try:
            resolved = identify(conda_executable).path
        except FileNotFoundError as error:
            raise RuntimeError(
                f"Could not find the conda executable {os.fspath(conda_executable)!r}"
            ) from error
    return os.fspath(resolved) if isinstance(conda_executable, str) else resolved


def determine_conda_executable(
    conda_executable: PathLike | None, mamba: bool, micromamba: bool
) -> PathLike:
    """Find the executable to run.

    If conda_executable is given, use it or fail. Otherwise search for mamba
    and micromamba as requested, then for conda, installing micromamba or
    conda-standalone if nothing else is found.
    """
    candidate: PathLike | None
    if conda_executable is not None:
        candidate = _find_executable(conda_executable)
    else:
        candidate = _ensureconda(
            mamba=mamba, micromamba=micromamba, conda=True, conda_exe=True
        )
        if candidate is None:
            raise RuntimeError("Could not find conda (or compatible) executable")
    executable = describe_executable(candidate)
    if conda_executable is not None:
        _require_supported_version(executable)
    if (
        executable.flavor == "micromamba"
        and executable.version is not None
        and executable.version < Version("0.17")
    ):
        mamba_root_prefix()
    logger.debug("Found %s %s at %s", executable.flavor, executable.version, candidate)
    return candidate


def _require_supported_version(executable: CondaExecutable) -> None:
    """Fail if an explicitly selected executable is known not to work."""
    if executable.version is None:
        return
    minimum = MINIMUM_VERSIONS.get(executable.flavor)
    if minimum is not None and executable.version < minimum:
        raise RuntimeError(
            f"{executable.flavor} {executable.version} at {executable.path} is too "
            f"old: conda-lock needs {executable.flavor} {minimum} or newer. "
            "Upgrade it, or select another executable with --conda."
        )
    bad_conda = _incompatible_mamba_conda(executable)
    if bad_conda is not None:
        raise RuntimeError(
            f"mamba {executable.version} at {executable.path} cannot run the conda "
            f"{bad_conda} it is installed with: conda 23.11 and newer need "
            "mamba 1.5.4 or newer. Upgrade it, or select another executable with "
            "--conda."
        )


def _identify(path: str) -> CondaExecutable:
    cached = _IDENTIFIED.get(path)
    if cached is not None:
        return cached
    try:
        identified = identify(path)
    except ValueError:
        # Neither the file name nor the output of --version says what this is.
        logger.warning("Could not recognize %s; treating it as conda", path)
        identified = CondaExecutable(pathlib.Path(path), "conda", None)
    _IDENTIFIED[path] = identified
    return identified


def describe_executable(conda: PathLike) -> CondaExecutable:
    """Report the flavor and version of a conda, mamba or micromamba executable.

    ensureconda decides the flavor ("conda", "conda_standalone", "mamba" or
    "micromamba") from the output of ``--version`` and from the file name.
    mamba 2 under another name is reported as micromamba, which prints the
    same output. A program that it cannot recognize is treated as conda, with
    a warning.

    Results are cached by absolute path for the life of the process. The
    version is None if ``--version`` exits 0 without printing a version. Raise
    FileNotFoundError if the executable does not exist, is a directory, or is a
    bare command name absent from PATH; PermissionError if an explicit path is
    not executable; and OSError or subprocess.SubprocessError if ``--version``
    fails.
    """
    resolved = which(conda)
    if resolved is None:
        return identify(conda)
    return _identify(os.fspath(resolved))


def _invoke_conda(
    conda: PathLike,
    prefix: "str | None",
    name: "str | None",
    command_args: Sequence[PathLike],
    post_args: Sequence[PathLike] = [],
    check_call: bool = False,
    stdout_level: int = logging.INFO,
) -> "subprocess.Popen[str]":
    """
    Invoke external conda executable

    Parameters
    ----------
    conda :
        Path to conda, mamba, or micromamba
    prefix :
        Prefix of target env
    name :
        Name of target env
    command_args :
        Arguments to conda executable
    post_args :
        Optional arguments to append to command_args
    check_call :
        If True, raise CalledProcessError if conda returns != 0
    stdout_level :
        Level at which to log what conda prints to stdout on success

    """
    if prefix and name:
        raise ValueError("Provide either prefix, or name, but not both.")
    common_args = []
    if prefix:
        common_args.append("--prefix")
        common_args.append(prefix)
    elif name:
        common_args.append("--name")
        common_args.append(name)
    else:
        raise ValueError("Neither prefix, nor name provided.")
    conda_flags = os.environ.get("CONDA_FLAGS")
    if conda_flags:
        common_args.extend(shlex.split(conda_flags))

    cmd = [str(arg) for arg in [conda, *command_args, *common_args, *post_args]]
    logger.debug(f"Invoking command: {shlex.join(cmd)}")

    with subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,
        universal_newlines=True,
        encoding="utf-8",
        # Keep descendants in a process group we can interrupt together (POSIX).
        start_new_session=True,
    ) as p:
        try:
            stdout = []
            # Drain both pipes concurrently so a full pipe cannot deadlock the child.
            stdout_thread = None
            if p.stdout:

                def read_stdout() -> None:
                    assert p.stdout is not None
                    for line in _process_stdout(p.stdout):
                        logging.log(stdout_level, line)
                        stdout.append(line)

                stdout_thread = threading.Thread(target=read_stdout)
                stdout_thread.start()
            stderr: list[str] = []
            if p.stderr:
                stderr = _stderr_to_log(p.stderr)
            if stdout_thread:
                stdout_thread.join()

        except BaseException:
            # Include KeyboardInterrupt and pytest timeouts, then re-raise.
            # Stop descendants before Popen.__exit__ blocks on the stdout reader.
            _stop_process_tree(p)
            raise

    if (
        p.returncode != 0
        and stdout_level < logging.INFO
        and not logging.getLogger().isEnabledFor(stdout_level)
    ):
        for line in stdout:
            logging.info(line)

    if check_call and p.returncode != 0:
        raise subprocess.CalledProcessError(
            p.returncode,
            [str(conda), *command_args, *common_args, *post_args],
            output="\n".join(stdout),
            stderr="\n".join(stderr),
        )

    return p


def _stop_process_tree(p: "subprocess.Popen[str]") -> None:
    """Interrupt the process group, then kill survivors after the grace period.

    SIGINT gives conda a chance to roll back. Descendants that leave the group
    are out of reach; on Windows, only the child is killed.
    """
    if sys.platform == "win32":
        p.kill()
        return
    deadline = time.monotonic() + _TERMINATE_GRACE_SECONDS
    if not _signal_process_group(p.pid, signal.SIGINT):
        return
    try:
        p.wait(timeout=_TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        _signal_process_group(p.pid, signal.SIGKILL)
        return
    # The child may exit while descendants still hold the pipes open.
    while _signal_process_group(p.pid, 0):
        if time.monotonic() >= deadline:
            _signal_process_group(p.pid, signal.SIGKILL)
            return
        time.sleep(0.05)


def _signal_process_group(pgid: int, sig: int) -> bool:
    """Send ``sig`` to the group; return False if it has already exited."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        if sys.platform != "darwin":
            raise
        # Darwin reports EPERM for groups containing only zombies.
        status = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-g", str(pgid)],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if (
            status.returncode not in (0, 1)
            or status.stderr
            or any(not state.startswith("Z") for state in status.stdout.split())
        ):
            raise
        return False
    return True


def _process_stdout(stdout: IO[str]) -> Iterator[str]:
    cache = set()
    extracting_packages = False
    leading_empty = True
    for logline in stdout:
        logline = logline.rstrip()
        if logline:
            leading_empty = False
        if logline == "Downloading and Extracting Packages":
            extracting_packages = True
        if not logline and (extracting_packages or leading_empty):
            continue
        if "%" in logline:
            logline = logline.split()[0]
            if logline not in cache:
                yield logline
                cache.add(logline)
        else:
            yield logline


def _stderr_to_log(stderr: IO[str]) -> list[str]:
    """Process and log stderr output from a subprocess with configurable log levels.

    This function processes stderr output line by line, applying different log levels
    based on the content and context of each line. The log level for non-warning lines
    can be configured via an environment variable.

    Rules for log levels:
    1. If CONDA_LOCK_SUBPROCESS_STDERR_LOG_LEVEL_OVERRIDE is set, all lines are logged
       at that level, regardless of content
    2. Otherwise:
       a. Lines starting with a known log level prefix are logged at that level:
          - mamba style: "debug    ", "info     ", "warning  ", etc.
          - conda style: "DEBUG conda.core", "INFO conda.fetch", etc.
       b. Indented lines (starting with spaces) inherit the previous line's log level
       c. All other lines are logged at the configured default level, which can be set via
          the `CONDA_LOCK_SUBPROCESS_STDERR_DEFAULT_LOG_LEVEL` environment variable
       d. If no default level is configured, non-warning lines are logged at ERROR level

    Example of warning detection and indentation inheritance:
        warning  libmamba [foo-1.2.3] The following files were already present
            - lib/python3.10/site-packages/package/__init__.py
        Some other message  # This resets to the default level
        DEBUG conda.gateways.subprocess:subprocess_call(86): ... # conda-style log

    Args:
        stderr: A file-like object containing the stderr output to process

    Returns:
        A list of the original lines, preserving trailing newlines

    Environment Variables:
        CONDA_LOCK_SUBPROCESS_STDERR_LOG_LEVEL_OVERRIDE: If set, all lines will be logged
            at this level, regardless of content. Must be a valid Python logging level
            name (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        CONDA_LOCK_SUBPROCESS_STDERR_DEFAULT_LOG_LEVEL: The log level to use for
            non-warning lines when no override is set. Must be a valid Python logging
            level name (DEBUG, INFO, WARNING, ERROR, CRITICAL). Defaults to ERROR if
            not set.
    """
    LOG_LEVEL_INDICATORS = {
        # The first 9 characters of the line are used to determine the log level
        # mamba
        "trace    ": logging.DEBUG,
        "debug    ": logging.DEBUG,
        "info     ": logging.INFO,
        "warning  ": logging.WARNING,
        "error    ": logging.ERROR,
        "critical ": logging.CRITICAL,
        # conda
        "DEBUG con": logging.DEBUG,
        "INFO cond": logging.INFO,
        "WARNING c": logging.WARNING,
        "ERROR con": logging.ERROR,
        "CRITICAL ": logging.CRITICAL,
    }

    lines = []
    # Check for override first
    override_level = os.environ.get("CONDA_LOCK_SUBPROCESS_STDERR_LOG_LEVEL_OVERRIDE")
    if override_level:
        log_level = getattr(logging, override_level)
        # When override is set, use it for all lines
        for line in stderr:
            logging.log(log_level, line.rstrip())
            lines.append(line)
        return lines

    # No override, proceed with normal log level detection
    default_log_level = getattr(
        logging,
        os.environ.get("CONDA_LOCK_SUBPROCESS_STDERR_DEFAULT_LOG_LEVEL", "ERROR"),
    )
    previous_level = default_log_level

    for line in stderr:
        # Determine the log level for this line
        possible_mamba_log_level = line[:9]
        if possible_mamba_log_level in LOG_LEVEL_INDICATORS:
            log_level = LOG_LEVEL_INDICATORS[possible_mamba_log_level]
        elif line.startswith("  "):
            # Indented lines inherit the previous level
            log_level = previous_level
        else:
            log_level = default_log_level

        # Log the line and store it
        logging.log(log_level, line.rstrip())
        lines.append(line)
        previous_level = log_level
    return lines


def conda_env_override(platform: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "CONDA_SUBDIR": platform,
            "CONDA_PKGS_DIRS": conda_pkgs_dir(),
            "CONDA_UNSATISFIABLE_HINTS_CHECK_DEPTH": "0",
            "CONDA_ADD_PIP_AS_PYTHON_DEPENDENCY": "False",
            "MAMBA_ADD_PIP_AS_PYTHON_DEPENDENCY": "False",
        }
    )
    return env


def _get_conda_flags(channels: Sequence[Channel], platform: str) -> list[str]:
    args = []
    conda_flags = os.environ.get("CONDA_FLAGS")
    if conda_flags:
        args.extend(shlex.split(conda_flags))
    args.extend(_get_channel_flags(channels, platform))
    return args


def _get_channel_flags(channels: Sequence[Channel], platform: str) -> list[str]:
    """Share channel credentials and platform aliases between solve and query."""
    args = []
    if channels:
        args.append("--override-channels")

    for channel in channels:
        args.extend(["--channel", channel.env_replaced_url()])
        if channel.url == "defaults" and platform in {"win-64", "win-32"}:
            # msys2 is a windows-only channel that conda automatically
            # injects if the host platform is Windows. If our host
            # platform is not Windows, we need to add it manually
            # when using micromamba.
            args.extend(["--channel", "msys2"])
    return args


def conda_pkgs_dir() -> str:
    global CONDA_PKGS_DIRS
    if CONDA_PKGS_DIRS is None:
        CONDA_PKGS_DIRS = mkdtemp_with_cleanup(prefix="conda-lock-pkgs-")
    return CONDA_PKGS_DIRS


def mamba_root_prefix() -> str:
    """Legacy root prefix used by micromamba"""
    global MAMBA_ROOT_PREFIX
    if MAMBA_ROOT_PREFIX is None:
        MAMBA_ROOT_PREFIX = mkdtemp_with_cleanup(prefix="conda-lock-mamba-root-")
        os.environ["MAMBA_ROOT_PREFIX"] = MAMBA_ROOT_PREFIX
    return MAMBA_ROOT_PREFIX


def reset_conda_pkgs_dir() -> None:
    """Clear the fake conda packages directory.  This is used only by testing"""
    global CONDA_PKGS_DIRS
    global MAMBA_ROOT_PREFIX
    CONDA_PKGS_DIRS = None
    MAMBA_ROOT_PREFIX = None
    if "CONDA_PKGS_DIRS" in os.environ:
        del os.environ["CONDA_PKGS_DIRS"]
    if "MAMBA_ROOT_PREFIX" in os.environ:
        del os.environ["MAMBA_ROOT_PREFIX"]


def is_micromamba(conda: PathLike) -> bool:
    return describe_executable(conda).flavor == "micromamba"


def is_mamba(conda: PathLike) -> bool:
    return describe_executable(conda).flavor == "mamba"


def extract_json_object(proc_stdout: str) -> str:
    """Trim subprocess stdout to the outermost ``{...}`` JSON object.

    Conda/mamba dryrun output sometimes wraps the JSON in solver
    chatter (TQDM progress, stray prints, banner lines). The JSON
    document is always a single object spanning from the first ``{``
    to the last ``}``; everything else is noise. Returns the input
    unchanged if no braces are present.

    >>> extract_json_object('0%|  | 0/1\\n{"actions": {}}\\ndone')
    '{"actions": {}}'
    >>> extract_json_object("no json here")
    'no json here'
    """
    try:
        return proc_stdout[proc_stdout.index("{") : proc_stdout.rindex("}") + 1]
    except ValueError:
        return proc_stdout


def get_pkgs_dirs(
    *,
    conda: PathLike,
    platform: str,
    method: Literal["config", "info"] | None = None,
) -> list[pathlib.Path]:
    """Extract the package cache directories from the conda configuration.

    This shells out to ``conda config`` (or ``conda info`` for
    older mamba) and parses the JSON output. Lives here next to
    the other ``invoke_conda`` helpers because it is fundamentally
    a CLI probe of the conda installation -- not part of the
    cache-record I/O abstraction in
    ``conda_lock.solver.repodata_cache``.
    """
    if method is None:
        method = "config" if is_micromamba(conda) else "info"
    if method == "config":
        # 'package cache' was added to 'micromamba info' in v1.4.6.
        args = [str(conda), "config", "--json", "list", "pkgs_dirs"]
    elif method == "info":
        args = [str(conda), "info", "--json"]
    env = conda_env_override(platform)
    output = subprocess.check_output(args, env=env).decode()
    json_object_str = extract_json_object(output)
    json_object: dict[str, Any] = json.loads(json_object_str)
    pkgs_dirs_list: list[str]
    if "pkgs_dirs" in json_object:
        pkgs_dirs_list = json_object["pkgs_dirs"]
    elif "package cache" in json_object:
        pkgs_dirs_list = json_object["package cache"]
    else:
        raise ValueError(
            f"Unable to extract pkgs_dirs from {json_object}. "
            "Please report this issue to the conda-lock developers."
        )
    pkgs_dirs = [pathlib.Path(d) for d in pkgs_dirs_list]
    return pkgs_dirs


@lru_cache(maxsize=32)
def mamba_binary_version(conda: PathLike) -> Version | None:
    """Best-effort version probe of a mamba/micromamba executable.

    Returns ``None`` when the executable is not mamba-family (e.g.
    conda) or when the probe fails for any reason. Callers use this
    to select query commands and known protocol normalization. An unknown
    version does not authorize normalization of malformed metadata;
    probe failures themselves return ``None`` rather than raising.

    Parsing is delegated to ensureconda's ``determine_mamba_version``
    (available since the pinned minimum, ensureconda 1.4.7), which
    handles mamba 1.x ("mamba 1.5.12\\nconda 24.11.3") and falls back
    to micromamba-style parsing for mamba 2.x / micromamba ("2.5.0").
    """
    exe_name = pathlib.Path(str(conda)).name.lower()
    if "mamba" not in exe_name:
        return None
    try:
        return determine_mamba_version(str(conda))
    except Exception:  # noqa: BLE001 -- leave unknown versions unnormalized
        return None
