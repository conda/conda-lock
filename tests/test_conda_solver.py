import json
import subprocess

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conda_lock import conda_solver, invoke_conda
from conda_lock.invoke_conda import describe_executable
from conda_lock.lookup import DEFAULT_MAPPING_URL
from conda_lock.models.channel import Channel
from conda_lock.models.lock_spec import VersionedDependency


def test_solve_conda_merges_duplicate_dependency_specs(monkeypatch) -> None:
    for depends in [
        ["python", "python >=3.10"],
        ["python >=3.10", "python"],
    ]:

        def solve_specs_for_arch(*args, **kwargs):
            return {
                "actions": {
                    "FETCH": [
                        {
                            "name": "python",
                            "version": "3.13.0",
                            "depends": [],
                            "url": "https://conda.anaconda.org/conda-forge/linux-64/python-3.13.0-0.conda",
                            "md5": "1",
                        },
                        {
                            "name": "babel",
                            "version": "2.18.0",
                            "depends": depends,
                            "url": "https://conda.anaconda.org/conda-forge/noarch/babel-2.18.0-pyhcf101f3_1.conda",
                            "md5": "2",
                        },
                    ],
                },
            }

        monkeypatch.setattr(conda_solver, "solve_specs_for_arch", solve_specs_for_arch)

        monkeypatch.setattr(
            conda_solver,
            "verified_channel_records",
            lambda conda, platform, records, **kwargs: {r["name"]: r for r in records},
        )
        planned = conda_solver.solve_conda(
            conda="micromamba",
            specs={
                "babel": VersionedDependency(
                    name="babel",
                    version="",
                    manager="conda",
                    category="main",
                    extras=[],
                ),
            },
            locked={},
            update=[],
            platform="linux-64",
            channels=[Channel.from_string("conda-forge")],
            mapping_url=DEFAULT_MAPPING_URL,
        )

        assert planned["babel"].dependencies["python"] == ">=3.10"


@pytest.mark.parametrize(
    ("name", "version_output", "subcommand", "pins"),
    [
        ("conda", "conda 24.11.3", "install", False),
        ("micromamba", "2.10.0", "update", False),
        # micromamba under another name used to be run like conda.
        ("mm", "2.10.0", "update", False),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", "update", True),
        ("mamba", "2.9.0", "update", True),
        # mamba 1 under a custom name is recognized by --version; mamba 2
        # under a custom name prints micromamba's format and needs no pinning.
        ("py-solver", "mamba 1.5.12\nconda 24.11.3", "update", True),
        ("mamba2", "2.10.0", "update", False),
    ],
)
def test_update_specs_for_arch_runs_the_command_of_the_flavor(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str,
    subcommand: str,
    pins: bool,
) -> None:
    executable = fake_executable(name, version_output)
    describe_executable(executable)  # before subprocess is replaced

    class Solved(Exception):
        pass

    commands = []
    pinned = []

    def run(cmd: list[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        commands.append(cmd)
        prefix = Path(cmd[cmd.index("-p") + 1])
        pinned.append((prefix / "conda-meta" / "pinned").exists())
        raise Solved

    monkeypatch.setattr(
        conda_solver,
        "_get_installed_conda_packages",
        lambda conda, platform, prefix: {
            "tzdata": {"name": "tzdata", "version": "2024a"},
            "zlib": {"name": "zlib", "version": "1.3.1"},
        },
    )
    monkeypatch.setattr(conda_solver.subprocess, "run", run)
    # Skip the verification of the locked packages against the channel.
    monkeypatch.setattr(
        conda_solver, "verified_channel_records", lambda *args, **kwargs: None
    )

    with pytest.raises(Solved):
        conda_solver.update_specs_for_arch(
            conda=executable,
            specs=["tzdata"],
            locked={},
            update=["tzdata"],
            platform="linux-64",
            channels=[Channel.from_string("conda-forge")],
        )

    [command] = commands
    assert command[:2] == [str(executable), subcommand]
    assert command[-1] == "tzdata"
    # Only mamba needs the other packages pinned.
    assert pinned == [pins]


@pytest.mark.parametrize(
    ("name", "version_output", "arguments"),
    [
        ("conda", "conda 24.11.3", ["info", "--json"]),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", ["info", "--json"]),
        ("micromamba", "2.10.0", ["config", "--json", "list", "pkgs_dirs"]),
        ("mm", "2.10.0", ["config", "--json", "list", "pkgs_dirs"]),
    ],
)
def test_get_pkgs_dirs_runs_the_command_of_the_flavor(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str,
    arguments: list[str],
) -> None:
    executable = fake_executable(name, version_output)
    describe_executable(executable)  # before subprocess is replaced
    commands = []

    def check_output(cmd: list[str], **kwargs: Any) -> bytes:
        commands.append(cmd)
        return json.dumps({"pkgs_dirs": ["/pkgs"]}).encode()

    monkeypatch.setattr(invoke_conda.subprocess, "check_output", check_output)
    assert invoke_conda.get_pkgs_dirs(conda=executable, platform="linux-64") == [
        Path("/pkgs")
    ]
    assert commands == [[str(executable), *arguments]]


@pytest.mark.parametrize(
    ("name", "version_output", "accepts_the_option"),
    [
        ("conda", "conda 24.11.3", True),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", True),
        # mamba 2 and micromamba reject --no-default-packages.
        ("mamba", "2.9.0", False),
        ("micromamba", "2.10.0", False),
        ("mm", "2.10.0", False),
    ],
)
def test_solve_specs_for_arch_disables_default_packages_where_they_exist(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str,
    accepts_the_option: bool,
) -> None:
    executable = fake_executable(name, version_output)
    describe_executable(executable)  # before subprocess is replaced

    class Solved(Exception):
        pass

    commands = []

    def run(cmd: list[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        commands.append(cmd)
        raise Solved

    monkeypatch.setattr(conda_solver.subprocess, "run", run)
    with pytest.raises(Solved):
        conda_solver.solve_specs_for_arch(
            conda=executable,
            channels=[Channel.from_string("conda-forge")],
            specs=["zlib"],
            platform="linux-64",
        )

    [command] = commands
    assert ("--no-default-packages" in command) == accepts_the_option
