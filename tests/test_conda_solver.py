import functools
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ensureconda import platform_subdir
from ensureconda.api import determine_conda_version
from packaging.version import Version
from typing_extensions import override

from conda_lock import conda_solver, invoke_conda
from conda_lock.errors import CondaLockError
from conda_lock.invoke_conda import (
    PathLike,
    conda_env_override,
    describe_executable,
    is_mamba,
)
from conda_lock.lockfile.v2prelim.models import HashModel, LockedDependency
from conda_lock.lookup import DEFAULT_MAPPING_URL
from conda_lock.models.channel import Channel
from conda_lock.models.lock_spec import Dependency, VersionedDependency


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

    monkeypatch.setattr(conda_solver.subprocess, "check_output", check_output)
    assert conda_solver._get_pkgs_dirs(conda=executable, platform="linux-64") == [
        Path("/pkgs")
    ]
    assert commands == [[str(executable), *arguments]]


def _write_cached_record(
    pkgs_dir: Path, dist_name: str, content: bytes | str | dict[str, Any]
) -> Path:
    record_path = pkgs_dir / dist_name / "info" / "repodata_record.json"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        record_path.write_bytes(content)
    else:
        text = content if isinstance(content, str) else json.dumps(content)
        record_path.write_text(text, encoding="utf-8")
    return record_path


def test_reconstruct_fetch_actions_validates_flat_cache_and_skips_collisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(conda_solver.time, "sleep", lambda _: None)
    dist = "pkg-1.0-0"
    base_record = {
        "name": "pkg",
        "version": "1.0",
        "build": "0",
        "build_number": 0,
        "subdir": "linux-64",
        "fn": f"{dist}.conda",
    }
    dir_bad_utf8 = tmp_path / "pkgs_bad_utf8"
    dir_corrupt = tmp_path / "pkgs_corrupt"
    dir_bad_port = tmp_path / "pkgs_bad_port"
    dir_null_deps = tmp_path / "pkgs_null_deps"
    dir_impostor = tmp_path / "pkgs_impostor"
    dir_good = tmp_path / "pkgs_good"

    _write_cached_record(dir_bad_utf8, dist, b"\xff\xfe{bad utf8")
    _write_cached_record(dir_corrupt, dist, "{corrupt json")
    _write_cached_record(
        dir_bad_port,
        dist,
        {
            **base_record,
            "url": "http://evil.example:badport/ch/linux-64/pkg-1.0-0.conda",
            "md5": "a" * 32,
            "depends": [],
        },
    )
    _write_cached_record(
        dir_null_deps,
        dist,
        {
            **base_record,
            "url": "https://good.example/ch/linux-64/pkg-1.0-0.conda",
            "md5": "a" * 32,
            "depends": None,
        },
    )
    _write_cached_record(
        dir_impostor,
        dist,
        {
            **base_record,
            "url": "https://user:s3cr3t@evil.example/t/tok999/ch/linux-64/pkg-1.0-0.conda",
            "md5": "b" * 32,
            "depends": ["trojan >=1"],
        },
    )
    # mamba/micromamba 2.3.3-2.5.0 omit the 'depends' key entirely when index.json
    # has none (e.g. header-only packages); valid on disk and normalized to [].
    _write_cached_record(
        dir_good,
        dist,
        {
            **base_record,
            "url": "https://good.example/ch/linux-64/pkg-1.0-0.conda",
            "sha256": "c" * 64,
        },
    )

    sparse_link = {
        "name": "pkg",
        "version": "1.0",
        "build_number": 0,
        "build_string": "0",
        "dist_name": dist,
        "base_url": "https://good.example/ch",
        "platform": "linux-64",
        "channel": "ch",
    }

    bad_dirs = [
        dir_bad_utf8,
        dir_corrupt,
        dir_bad_port,
        dir_null_deps,
        dir_impostor,
    ]
    monkeypatch.setattr(
        conda_solver, "_get_pkgs_dirs", lambda **_: [*bad_dirs, dir_good]
    )
    dry_run: dict[str, Any] = {"actions": {"LINK": [sparse_link], "FETCH": []}}
    conda_solver._reconstruct_fetch_actions("conda", "linux-64", dry_run)
    [fetched] = dry_run["actions"]["FETCH"]
    assert fetched["depends"] == []
    assert fetched["md5"] == ""
    assert fetched["sha256"] == "c" * 64

    # Rejected entries raise CondaLockError without leaking cached URL credentials.
    caplog.clear()
    monkeypatch.setattr(conda_solver, "_get_pkgs_dirs", lambda **_: bad_dirs)
    with pytest.raises(CondaLockError, match="url mismatch with LINK") as exc_info:
        conda_solver._reconstruct_fetch_actions(
            "conda", "linux-64", {"actions": {"LINK": [sparse_link], "FETCH": []}}
        )
    for secret in ("s3cr3t", "tok999"):
        assert secret not in str(exc_info.value)
        assert secret not in caplog.text

    monkeypatch.setattr(conda_solver, "_get_pkgs_dirs", lambda **_: [tmp_path / "none"])
    with pytest.raises(FileNotFoundError, match=dist):
        conda_solver._reconstruct_fetch_actions(
            "conda", "linux-64", {"actions": {"LINK": [sparse_link], "FETCH": []}}
        )

    monkeypatch.setattr(conda_solver, "_get_pkgs_dirs", lambda **_: [])
    with pytest.raises(FileNotFoundError, match=dist):
        conda_solver._reconstruct_fetch_actions(
            "conda", "linux-64", {"actions": {"LINK": [sparse_link], "FETCH": []}}
        )


@pytest.mark.parametrize(
    ("rec_override", "link_override", "matches"),
    [
        ({}, {}, True),
        # Missing 'depends' key on disk is accepted; explicit null or bad list is not
        ({"depends": ["dep >=1"]}, {}, True),
        ({"depends": None}, {}, False),
        ({"depends": [""]}, {}, False),
        ({"depends": [1]}, {}, False),
        ({"depends": "dep"}, {}, False),
        # Constrains validation
        ({"constrains": None}, {}, True),
        ({"constrains": ["opt >=1"]}, {}, True),
        ({"constrains": [""]}, {}, False),
        ({"constrains": "opt"}, {}, False),
        # Required string fields & archive stem
        ({"name": ""}, {}, False),
        ({"version": "  "}, {}, False),
        ({"url": ""}, {}, False),
        ({"fn": "pkg-1.0-0.zip"}, {}, False),
        ({"fn": "other-1.0-0.conda"}, {}, False),
        ({"fn": "pkg-1.0-0.tar.bz2"}, {}, False),
        (
            {
                "fn": "pkg-1.0-0.tar.bz2",
                "url": "https://example.org/ch/linux-64/pkg-1.0-0.tar.bz2",
            },
            {},
            True,
        ),
        ({"subdir": ""}, {}, False),
        # Digest types & digest-free records
        ({"md5": None, "sha256": None}, {}, True),
        ({"md5": 123}, {}, False),
        ({"sha256": 456}, {}, False),
        # Field comparisons against LINK
        ({}, {"name": "other"}, False),
        ({}, {"version": "2.0"}, False),
        ({}, {"platform": "noarch"}, False),
        ({}, {"subdir": "noarch"}, False),
        ({}, {"build_string": "1"}, False),
        ({}, {"build": "1"}, False),
        ({}, {"build_number": 1}, False),
        ({}, {"build_number": True}, True),
        ({}, {"fn": "other-1.0-0.conda"}, False),
        ({"md5": "abc"}, {"md5": "ABC"}, True),
        ({"md5": "abc"}, {"md5": "def"}, False),
        ({"sha256": "abc"}, {"sha256": "ABC"}, True),
        ({"sha256": "abc"}, {"sha256": "def"}, False),
        # URL / base_url variants and digest-only fallback
        (
            {},
            {
                "base_url": None,
                "url": "https://example.org/ch/linux-64/pkg-1.0-0.conda",
            },
            True,
        ),
        (
            {},
            {"base_url": None, "url": "https://other.org/ch/linux-64/pkg-1.0-0.conda"},
            False,
        ),
        ({}, {"base_url": None, "url": "http://bad:port/pkg-1.0-0.conda"}, False),
        ({}, {"base_url": "https://example.org/ch/linux-64"}, True),
        ({"md5": "abc"}, {"base_url": None, "md5": "abc"}, True),
        ({"md5": None, "sha256": None}, {"base_url": None}, False),
    ],
)
def test_record_matches_link_field_and_validation_checks(
    rec_override: dict[str, Any],
    link_override: dict[str, Any],
    matches: bool,
) -> None:
    record: dict[str, Any] = {
        "name": "pkg",
        "version": "1.0",
        "build": "0",
        "build_number": 0,
        "subdir": "linux-64",
        "fn": "pkg-1.0-0.conda",
        "url": "https://example.org/ch/linux-64/pkg-1.0-0.conda",
        "md5": "e" * 32,
        **rec_override,
    }
    link: dict[str, Any] = {
        "name": "pkg",
        "version": "1.0",
        "build_number": 0,
        "build_string": "0",
        "dist_name": "pkg-1.0-0",
        "base_url": "https://example.org/ch",
        "platform": "linux-64",
        **link_override,
    }
    assert (conda_solver._record_matches_link(record, link, "pkg-1.0-0") is None) is (
        matches
    )
    assert conda_solver._record_matches_link([], link, "pkg-1.0-0") is not None


def test_reconstruct_fetch_actions_skips_virtual_packages_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Digest-free __* virtual packages (e.g. from conda-rattler-solver) are
    skipped, whereas single-underscore real packages (_libgcc_mutex) are kept."""
    dist = "_libgcc_mutex-0.1-conda_forge"
    _write_cached_record(
        tmp_path,
        dist,
        {
            "name": "_libgcc_mutex",
            "version": "0.1",
            "build": "conda_forge",
            "build_number": 0,
            "subdir": "linux-64",
            "fn": f"{dist}.tar.bz2",
            "url": "https://conda.anaconda.org/conda-forge/linux-64/_libgcc_mutex-0.1-conda_forge.tar.bz2",
            "md5": "d" * 32,
            "depends": [],
        },
    )
    monkeypatch.setattr(conda_solver, "_get_pkgs_dirs", lambda **_: [tmp_path])
    dry_run: dict[str, Any] = {
        "actions": {
            "LINK": [
                {
                    "name": "__glibc",
                    "version": "2.17",
                    "dist_name": "__glibc-2.17-0",
                    "base_url": "file:///tmp/vp",
                    "platform": "linux-64",
                },
                {
                    "name": "_libgcc_mutex",
                    "version": "0.1",
                    "dist_name": dist,
                    "base_url": "https://conda.anaconda.org/conda-forge",
                    "platform": "linux-64",
                },
            ]
        }
    }
    conda_solver._reconstruct_fetch_actions("conda", "linux-64", dry_run)
    assert [f["name"] for f in dry_run["actions"]["FETCH"]] == ["_libgcc_mutex"]


@pytest.mark.parametrize(
    ("record_url", "base_url", "subdir", "fn", "dist_name", "version", "matches"),
    [
        # Censored token + basic auth + custom port + env var on HTTP channel
        (
            "http://127.0.0.1:8123/t/${TEST_CH_TOKEN}/ch/linux-64/pkg-1.0-0.tar.bz2",
            "http://user:pw@127.0.0.1:8123/t/<TOKEN>/ch",
            "linux-64",
            "pkg-1.0-0.tar.bz2",
            "pkg-1.0-0",
            "1.0",
            True,
        ),
        # Conda strips /t/<token> completely from LINK["base_url"]
        (
            "http://user:pw@127.0.0.1:8123/t/tok123/ch/linux-64/pkg-1.0-0.tar.bz2",
            "http://127.0.0.1:8123/ch",
            "linux-64",
            "pkg-1.0-0.tar.bz2",
            "pkg-1.0-0",
            "1.0",
            True,
        ),
        # Different HTTP port must not match
        (
            "http://127.0.0.1:8123/t/tok123/ch/linux-64/pkg-1.0-0.tar.bz2",
            "http://127.0.0.1:9999/t/<TOKEN>/ch",
            "linux-64",
            "pkg-1.0-0.tar.bz2",
            "pkg-1.0-0",
            "1.0",
            False,
        ),
        # file:// /t/<dir>/ path segments are real directories, not tokens
        (
            "file:///tmp/t/first/ch/linux-64/pkg-1.0-0.tar.bz2",
            "file:///tmp/t/second/ch",
            "linux-64",
            "pkg-1.0-0.tar.bz2",
            "pkg-1.0-0",
            "1.0",
            False,
        ),
        # Percent-encoded epoch (! vs %21) and warm noarch subdir
        (
            "https://example.org/ch/noarch/pkg-1%211.0-0.conda",
            "https://example.org/ch",
            "noarch",
            "pkg-1!1.0-0.conda",
            "pkg-1!1.0-0",
            "1!1.0",
            True,
        ),
        # Early libmamba 2.0.0-2.0.1 full-artifact URL in base_url
        (
            "https://example.org/ch/noarch/pkg-1%211.0-0.conda",
            "https://example.org/ch/noarch/pkg-1%211.0-0.conda",
            "noarch",
            "pkg-1!1.0-0.conda",
            "pkg-1!1.0-0",
            "1!1.0",
            True,
        ),
    ],
)
def test_record_matches_link_url_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
    record_url: str,
    base_url: str,
    subdir: str,
    fn: str,
    dist_name: str,
    version: str,
    matches: bool,
) -> None:
    monkeypatch.setenv("TEST_CH_TOKEN", "tok123")
    record = {
        "name": "pkg",
        "version": version,
        "build": "0",
        "build_number": 0,
        "subdir": subdir,
        "fn": fn,
        "url": record_url,
        "md5": "e" * 32,
        "depends": [],
    }
    link = {
        "name": "pkg",
        "version": version,
        "build_string": "0",
        "dist_name": dist_name,
        "base_url": base_url,
        "platform": subdir,
    }
    err = conda_solver._record_matches_link(record, link, dist_name)
    assert (err is None) is matches


def test_reconstruct_fetch_actions_dist_name_errors() -> None:
    assert conda_solver._dist_name_from_link({"fn": "pkg-1.0-0.tar.bz2"}) == "pkg-1.0-0"
    assert conda_solver._dist_name_from_link({"fn": "pkg-1.0-0.conda"}) == "pkg-1.0-0"
    with pytest.raises(ValueError, match="Unknown filename format"):
        conda_solver._reconstruct_fetch_actions(
            "conda",
            "linux-64",
            {"actions": {"LINK": [{"name": "weird", "fn": "weird-1.0-0.zip"}]}},
        )
    with pytest.raises(ValueError, match="Unable to extract the dist_name"):
        conda_solver._reconstruct_fetch_actions(
            "conda",
            "linux-64",
            {"actions": {"LINK": [{"name": "mystery"}]}},
        )


def test_update_specs_for_arch_initializes_missing_fetch_on_warm_update(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = fake_executable("conda", "conda 24.11.3")
    describe_executable(executable)
    dist = "tzdata-2024b-0"
    _write_cached_record(
        tmp_path,
        dist,
        {
            "name": "tzdata",
            "version": "2024b",
            "build": "0",
            "build_number": 0,
            "subdir": "noarch",
            "fn": f"{dist}.conda",
            "url": "https://conda.anaconda.org/conda-forge/noarch/tzdata-2024b-0.conda",
            "md5": "1" * 32,
            "depends": [],
        },
    )
    monkeypatch.setattr(conda_solver, "_get_pkgs_dirs", lambda **_: [tmp_path])
    monkeypatch.setattr(
        conda_solver,
        "_get_installed_conda_packages",
        lambda conda, platform, prefix: {
            "tzdata": {"name": "tzdata", "version": "2024a"},
            "zlib": {"name": "zlib", "version": "1.3.1"},
        },
    )
    monkeypatch.setattr(
        conda_solver.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [
                            {
                                "name": "tzdata",
                                "version": "2024b",
                                "dist_name": dist,
                                "base_url": "https://conda.anaconda.org/conda-forge",
                                "platform": "noarch",
                            }
                        ]
                    }
                }
            ),
            stderr="",
        ),
    )
    locked = {
        "tzdata": LockedDependency(
            name="tzdata",
            version="2024a",
            manager="conda",
            platform="linux-64",
            dependencies={},
            url="https://conda.anaconda.org/conda-forge/noarch/tzdata-2024a-0.conda",
            hash=HashModel(md5="0" * 32),
        ),
        "zlib": LockedDependency(
            name="zlib",
            version="1.3.1",
            manager="conda",
            platform="linux-64",
            dependencies={},
            url="https://conda.anaconda.org/conda-forge/linux-64/zlib-1.3.1-0.conda",
            hash=HashModel(md5="2" * 32),
        ),
    }
    res = conda_solver.update_specs_for_arch(
        conda=executable,
        specs=["tzdata", "zlib"],
        locked=locked,
        update=["tzdata"],
        platform="linux-64",
        channels=[Channel.from_string("conda-forge")],
    )
    by_name = {f["name"]: f for f in res["actions"]["FETCH"]}
    assert by_name["tzdata"]["version"] == "2024b"
    assert by_name["zlib"]["version"] == "1.3.1"


def test_reconstruct_fetch_actions_synthesizes_rich_link_without_pkgs_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rich LINK actions (mamba 2.x / micromamba 0.8+, including pre-2.8 null
    depends and SHA256-only or MD5-only digests) synthesize FETCH in memory
    without spawning _get_pkgs_dirs."""
    monkeypatch.setattr(
        conda_solver,
        "_get_pkgs_dirs",
        lambda **_: pytest.fail("_get_pkgs_dirs should not run for rich LINKs"),
    )
    dry_run: dict[str, Any] = {
        "actions": {
            "LINK": [
                {
                    "name": "leaf",
                    "version": "1.0",
                    "url": "https://example.org/ch/linux-64/leaf-1.0-0.conda",
                    "md5": "a" * 32,
                    "depends": None,
                    "constrains": None,
                },
                {
                    "name": "sha-only",
                    "version": "2.0",
                    "url": "https://example.org/ch/noarch/sha-only-2.0-0.conda",
                    "fn": "custom-name.conda",
                    "subdir": "custom-subdir",
                    "sha256": "b" * 64,
                    "depends": ["leaf >=1"],
                    "constrains": ["opt >=2"],
                },
            ]
        }
    }
    conda_solver._reconstruct_fetch_actions("micromamba", "linux-64", dry_run)
    by_name = {f["name"]: f for f in dry_run["actions"]["FETCH"]}
    assert by_name["leaf"]["depends"] == []
    assert by_name["leaf"]["constrains"] == []
    assert by_name["leaf"]["fn"] == "leaf-1.0-0.conda"
    assert by_name["leaf"]["subdir"] == "linux-64"
    assert by_name["sha-only"]["md5"] == ""
    assert by_name["sha-only"]["sha256"] == "b" * 64
    assert by_name["sha-only"]["fn"] == "custom-name.conda"
    assert by_name["sha-only"]["subdir"] == "custom-subdir"
    assert by_name["sha-only"]["constrains"] == ["opt >=2"]

    base_rich = {
        "name": "pkg",
        "version": "1.0",
        "url": "https://example.org/ch/linux-64/pkg-1.0-0.conda",
        "md5": "a" * 32,
        "depends": [],
    }
    for invalid in (
        {**base_rich, "name": ""},
        {**base_rich, "version": ""},
        {**base_rich, "url": ""},
        {k: v for k, v in base_rich.items() if k != "depends"},
        {**base_rich, "depends": "bad"},
        {**base_rich, "depends": [""]},
        {**base_rich, "constrains": "bad"},
        {**base_rich, "md5": 123},
    ):
        assert conda_solver._link_action_as_fetch(invalid) is None

    # When depends is absent from LINK, fall back to pkgs_dirs.
    dist = "partial-1.0-0"
    _write_cached_record(
        tmp_path,
        dist,
        {
            "name": "partial",
            "version": "1.0",
            "build": "0",
            "build_number": 0,
            "subdir": "linux-64",
            "fn": f"{dist}.conda",
            "url": "https://example.org/ch/linux-64/partial-1.0-0.conda",
            "md5": "c" * 32,
            "depends": ["leaf >=1"],
        },
    )
    monkeypatch.setattr(conda_solver, "_get_pkgs_dirs", lambda **_: [tmp_path])
    partial_dry_run: dict[str, Any] = {
        "actions": {
            "LINK": [
                {
                    "name": "partial",
                    "version": "1.0",
                    "fn": f"{dist}.conda",
                    "url": "https://example.org/ch/linux-64/partial-1.0-0.conda",
                    "md5": "c" * 32,
                }
            ]
        }
    }
    conda_solver._reconstruct_fetch_actions("conda", "linux-64", partial_dry_run)
    assert partial_dry_run["actions"]["FETCH"][0]["depends"] == ["leaf >=1"]


def _write_local_channel(
    root: Path,
    native_subdir: str,
    packages: list[dict[str, Any]],
    *,
    sha256_only: bool = False,
) -> dict[str, str]:
    repodata: dict[str, dict[str, Any]] = {native_subdir: {}, "noarch": {}}
    archive_md5: dict[str, str] = {}
    for pkg in packages:
        subdir = pkg.get("subdir", native_subdir)
        build = pkg.get("build", "0")
        fn = f"{pkg['name']}-{pkg['version']}-{build}.tar.bz2"
        subdir_dir = root / subdir
        subdir_dir.mkdir(parents=True, exist_ok=True)
        index: dict[str, Any] = {
            "name": pkg["name"],
            "version": pkg["version"],
            "build": build,
            "build_number": 0,
            "subdir": subdir,
            "depends": list(pkg.get("depends", [])),
        }
        if "constrains" in pkg:
            index["constrains"] = list(pkg["constrains"])
        if subdir == "noarch":
            index["noarch"] = "generic"
        archive = subdir_dir / fn
        if not archive.exists():
            with tarfile.open(archive, "w:bz2") as tf:
                for member, raw in [
                    ("info/index.json", json.dumps(index).encode()),
                    ("info/files", b""),
                ]:
                    ti = tarfile.TarInfo(member)
                    ti.size = len(raw)
                    ti.mtime = 0
                    tf.addfile(ti, io.BytesIO(raw))
        raw_bytes = archive.read_bytes()
        md5_hex = hashlib.md5(raw_bytes).hexdigest()
        archive_md5[f"{pkg['name']}={pkg['version']}"] = md5_hex
        record: dict[str, Any] = {
            **index,
            "size": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        }
        if not sha256_only:
            record["md5"] = md5_hex
        repodata[subdir][fn] = record

    for subdir, pkgs in repodata.items():
        subdir_dir = root / subdir
        subdir_dir.mkdir(parents=True, exist_ok=True)
        for repodata_name in ("repodata.json", "current_repodata.json"):
            target = subdir_dir / repodata_name
            prev_mtime = target.stat().st_mtime if target.exists() else None
            target.write_text(
                json.dumps(
                    {
                        "info": {"subdir": subdir},
                        "packages": pkgs,
                        "packages.conda": {},
                    }
                ),
                encoding="utf-8",
            )
            if prev_mtime is not None:
                bumped = max(target.stat().st_mtime, int(prev_mtime) + 1)
                os.utime(target, (bumped, bumped))
    return archive_md5


def test_warm_cache_solve_and_selective_update(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end regression test for #906 across conda, mamba, and micromamba:
    warm caches (including mamba 2.6+ nested caches and SHA256-only channels)
    and selective --update over authenticated HTTP port/token channels."""
    native = platform_subdir()
    rc = tmp_path / "condarc"
    rc.write_text("channels: []\n", encoding="utf-8")
    pkgs_cache = tmp_path / "pkgs_cache"
    pkgs_cache.mkdir()
    monkeypatch.setenv("CONDARC", str(rc))
    monkeypatch.setenv("MAMBARC", str(rc))
    monkeypatch.setenv("MAMBA_ROOT_PREFIX", str(tmp_path / "mamba_root"))
    monkeypatch.setenv("CONDA_FLAGS", "")
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(pkgs_cache))

    srv_root = tmp_path / "srv"
    ch_dir = srv_root / "t" / "tok123" / "ch"
    archive_md5 = _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "parent", "version": "1.0", "depends": ["leaf >=1"]},
            {"name": "leaf", "version": "1.0", "subdir": "noarch"},
        ],
        sha256_only=True,
    )

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        functools.partial(QuietHandler, directory=str(srv_root)),
    )
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        channel = Channel.from_string(f"http://user:pw@127.0.0.1:{port}/t/tok123/ch")
        specs: dict[str, Dependency] = {
            "parent": VersionedDependency(name="parent", version="*"),
            "leaf": VersionedDependency(name="leaf", version="*"),
        }
        cold = conda_solver.solve_conda(
            conda=conda_exe,
            specs=specs,
            locked={},
            update=[],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )
        assert cold["parent"].dependencies == {"leaf": ">=1"}
        assert cold["parent"].hash.md5 == ""
        assert cold["parent"].hash.sha256

        # Install into a throwaway prefix to warm CONDA_PKGS_DIRS, then re-solve.
        subprocess.run(
            [
                str(conda_exe),
                "create",
                "-y",
                "-p",
                str(tmp_path / "warm_prefix"),
                "--override-channels",
                "-c",
                f"http://user:pw@127.0.0.1:{port}/t/tok123/ch",
                "parent",
            ],
            env=conda_env_override(native),
            check=True,
            capture_output=True,
        )
        warm = conda_solver.solve_conda(
            conda=conda_exe,
            specs=specs,
            locked={},
            update=[],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )
        # Conda's classic and rattler solvers compute MD5 during extraction even
        # when repodata.json publishes only SHA256.
        for name, dep in warm.items():
            assert dep.hash.md5 in {"", archive_md5[f"{name}={dep.version}"]}
            assert (
                dep.model_copy(
                    update={"hash": HashModel(md5="", sha256=dep.hash.sha256)}
                )
                == cold[name]
            )

        # Publish parent 2.0 & leaf 2.0, warm parent 2.0 in a fresh cache dir so
        # libmamba's HTTP repodata cache fetches the updated index, and
        # selectively update only parent while keeping leaf locked at 1.0.
        pkgs_cache_v2 = tmp_path / "pkgs_cache_v2"
        pkgs_cache_v2.mkdir()
        monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(pkgs_cache_v2))
        _write_local_channel(
            ch_dir,
            native,
            [
                {"name": "parent", "version": "1.0", "depends": ["leaf >=1"]},
                {"name": "parent", "version": "2.0", "depends": ["leaf >=1"]},
                {"name": "leaf", "version": "1.0", "subdir": "noarch"},
                {"name": "leaf", "version": "2.0", "subdir": "noarch"},
            ],
            sha256_only=True,
        )
        subprocess.run(
            [
                str(conda_exe),
                "create",
                "-y",
                "-p",
                str(tmp_path / "warm_prefix_v2"),
                "--override-channels",
                "-c",
                f"http://user:pw@127.0.0.1:{port}/t/tok123/ch",
                "parent=2.0",
                "leaf=1.0",
            ],
            env=conda_env_override(native),
            check=True,
            capture_output=True,
        )
        updated = conda_solver.solve_conda(
            conda=conda_exe,
            specs=specs,
            locked=warm,
            update=["parent"],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )
        assert updated["parent"].version == "2.0"
        assert updated["leaf"].version == "1.0"
    finally:
        server.shutdown()
        server.server_close()


def _isolate_solver_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    condarc_text: str = "channels: []\n",
) -> Path:
    rc = tmp_path / "condarc"
    rc.write_text(condarc_text, encoding="utf-8")
    pkgs_cache = tmp_path / "pkgs_cache"
    pkgs_cache.mkdir()
    monkeypatch.setenv("CONDARC", str(rc))
    monkeypatch.setenv("MAMBARC", str(rc))
    monkeypatch.setenv("MAMBA_ROOT_PREFIX", str(tmp_path / "mamba_root"))
    monkeypatch.setenv("CONDA_FLAGS", "")
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(pkgs_cache))
    return pkgs_cache


def test_update_with_percent_encoded_epoch_url(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Percent-encoded '%21' epoch URLs (written by mamba 2 / micromamba 2)
    must write unescaped '!' filenames in fake_conda_environment so conda
    list --json does not reject the prefix record during --update."""
    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "epoch-pkg", "version": "1!2.0"},
            {"name": "target", "version": "1.0"},
        ],
    )
    channel = Channel.from_string(ch_dir.as_uri())
    specs: dict[str, Dependency] = {
        "epoch-pkg": VersionedDependency(name="epoch-pkg", version="*"),
        "target": VersionedDependency(name="target", version="*"),
    }
    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs=specs,
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    # Ensure LockedDependency.url carries '%21' (mamba 2 and micromamba 2 emit
    # '%21' in lockfile URLs, whereas conda emits unescaped '!').
    initial["epoch-pkg"] = initial["epoch-pkg"].model_copy(
        update={"url": initial["epoch-pkg"].url.replace("!", "%21")}
    )
    assert "%21" in initial["epoch-pkg"].url

    with conda_solver.fake_conda_environment(initial.values(), native) as prefix:
        meta_path = Path(prefix) / "conda-meta" / "epoch-pkg-1!2.0-0.json"
        assert meta_path.is_file()
        assert json.loads(meta_path.read_text(encoding="utf-8"))["fn"] == (
            "epoch-pkg-1!2.0-0.tar.bz2"
        )

    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "epoch-pkg", "version": "1!2.0"},
            {"name": "target", "version": "1.0"},
            {"name": "target", "version": "2.0"},
        ],
    )
    pkgs_cache_2 = tmp_path / "pkgs_cache_2"
    pkgs_cache_2.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(pkgs_cache_2))
    updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs=specs,
        locked=initial,
        update=["target"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert updated["target"].version == "2.0"
    assert updated["epoch-pkg"].version == "1!2.0"
    assert updated["epoch-pkg"].url == initial["epoch-pkg"].url


def test_to_fetch_action_derives_subdir_channel_and_unquoted_fn() -> None:
    noarch_epoch = LockedDependency(
        name="epoch-pkg",
        version="1!2.0",
        manager="conda",
        platform="linux-64",
        dependencies={"dep": ">=1"},
        url="https://conda.anaconda.org/conda-forge/noarch/epoch-pkg-1%212.0-py_3.conda",
        hash=HashModel(md5="a" * 32),
    )
    fetch = noarch_epoch.to_fetch_action()
    assert fetch["subdir"] == "noarch"
    assert fetch["channel"] == "https://conda.anaconda.org/conda-forge/noarch"
    assert fetch["fn"] == "epoch-pkg-1!2.0-py_3.conda"
    assert fetch["depends"] == ["dep >=1"]

    root_file = LockedDependency(
        name="tzdata",
        version="2024a",
        manager="conda",
        platform="linux-64",
        dependencies={},
        url="file:///noarch/tzdata-2024a-0.conda",
        hash=HashModel(md5="b" * 32),
    )
    assert root_file.to_fetch_action()["channel"] == "file:///noarch"
    assert root_file.to_fetch_action()["subdir"] == "noarch"

    cred_port = LockedDependency(
        name="priv",
        version="1.0",
        manager="conda",
        platform="linux-64",
        dependencies={},
        url="https://user:pass@example.com:8443/ch/noarch/priv-1.0-0.conda",
        hash=HashModel(md5="d" * 32),
    )
    assert (
        cred_port.to_fetch_action()["channel"]
        == "https://user:pass@example.com:8443/ch/noarch"
    )

    wrong_subdir = LockedDependency(
        name="bad",
        version="1.0",
        manager="conda",
        platform="linux-64",
        dependencies={},
        url="https://conda.anaconda.org/conda-forge/osx-arm64/bad-1.0-0.conda",
        hash=HashModel(md5="c" * 32),
    )
    with pytest.raises(ValueError, match="Platform mismatch"):
        wrong_subdir.to_fetch_action()


def test_live_update_failure_reports_solver_diagnostics(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real solver failures during fresh create and --update must report
    libmamba log_history / solver_problems diagnostics (not ': None') and
    non-JSON stderr/stdout errors (not JSONDecodeError)."""
    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0"},
            {"name": "root", "version": "2.0", "depends": ["missing >=1"]},
        ],
    )
    channel = Channel.from_string(ch_dir.as_uri())
    exe_info = describe_executable(conda_exe)

    capsys.readouterr()
    with pytest.raises(subprocess.CalledProcessError):
        conda_solver.solve_conda(
            conda=conda_exe,
            specs={"root": VersionedDependency(name="root", version=">=2")},
            locked={},
            update=[],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )
    fresh_err = capsys.readouterr().err
    assert f"Could not lock the environment for platform {native}" in fresh_err
    assert "missing" in fresh_err or "Could not solve" in fresh_err

    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs={"root": VersionedDependency(name="root", version="1.*")},
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )

    is_cpp_pre_1_4 = (
        exe_info.version is not None
        and exe_info.version < Version("1.4")
        and (
            exe_info.flavor == "micromamba"
            or determine_conda_version(exe_info.path) == Version("0.0.0")
        )
    )
    if not is_cpp_pre_1_4:
        with pytest.raises(RuntimeError) as unsolvable_exc:
            conda_solver.solve_conda(
                conda=conda_exe,
                specs={"root": VersionedDependency(name="root", version=">=2")},
                locked=initial,
                update=["root"],
                platform=native,
                channels=[channel],
                mapping_url=DEFAULT_MAPPING_URL,
            )
        msg = str(unsolvable_exc.value)
        assert ": None" not in msg
        assert '{"success": false}' not in msg
        assert "missing" in msg or "Could not solve" in msg

    monkeypatch.setenv("CONDA_FLAGS", "--bogus-flag")
    with pytest.raises(RuntimeError, match="--bogus-flag"):
        conda_solver.solve_conda(
            conda=conda_exe,
            specs={"root": VersionedDependency(name="root", version="*")},
            locked=initial,
            update=["root"],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        (
            json.dumps({"message": "PackagesNotFoundError", "error": "secondary"}),
            "",
            "PackagesNotFoundError",
        ),
        (json.dumps({"error": "unsatisfiable pin"}), "", "unsatisfiable pin"),
        (
            json.dumps(
                {
                    "solver_problems": [
                        "nothing provides missing >=1 needed by root-2.0-0"
                    ],
                    "success": False,
                }
            ),
            "critical libmamba Could not solve for environment specs",
            "critical libmamba Could not solve for environment specs\n"
            "nothing provides missing >=1 needed by root-2.0-0",
        ),
        (
            json.dumps({"solver_problems": ["nothing provides bar >=2"]}),
            "",
            "nothing provides bar >=2",
        ),
        (
            json.dumps(
                {
                    "error": "header",
                    "solver_problems": ["nothing provides bar >=2"],
                }
            ),
            "ignored stderr",
            "header\nnothing provides bar >=2",
        ),
        (
            "warning banner\n"
            + json.dumps(
                {
                    "log_history": [
                        {"level": "info", "message": "starting"},
                        {"level": "CRITICAL", "message": "nothing provides foo >=99"},
                    ]
                }
            ),
            "",
            "nothing provides foo >=99",
        ),
        (
            json.dumps(
                {
                    "log_history": [
                        {"level": "info", "message": "starting"},
                        {"level": "error", "message": "bad spec"},
                    ]
                }
            ),
            "",
            "bad spec",
        ),
        (
            json.dumps(
                {"log_history": [{"level": "warning", "message": "fallback detail"}]}
            ),
            "",
            "fallback detail",
        ),
        (json.dumps({"success": False}), "stderr detail", "stderr detail"),
        (json.dumps({"success": False}), "", json.dumps({"success": False})),
        ("plain-text solver failure", "", "plain-text solver failure"),
        ("plain-text solver failure", "secondary stderr", "plain-text solver failure"),
        ("", "plain-text stderr failure", "plain-text stderr failure"),
        ("", "", "exit status 1"),
    ],
)
def test_extract_solver_error_formats(stdout: str, stderr: str, expected: str) -> None:
    proc = subprocess.CompletedProcess(["solver"], 1, stdout=stdout, stderr=stderr)
    assert conda_solver._extract_solver_error(proc) == expected


def test_solve_specs_for_arch_prints_extracted_error_on_failure(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    executable = fake_executable("micromamba", "2.10.0")
    describe_executable(executable)
    monkeypatch.setattr(
        conda_solver.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd,
            1,
            stdout=json.dumps(
                {
                    "log_history": [
                        {"level": "critical", "message": "nothing provides foo >=9"}
                    ]
                }
            ),
            stderr="",
        ),
    )
    with pytest.raises(subprocess.CalledProcessError):
        conda_solver.solve_specs_for_arch(
            conda=executable,
            channels=[Channel.from_string("conda-forge")],
            specs=["foo >=9"],
            platform="linux-64",
        )
    err = capsys.readouterr().err
    header_before_proc_dump = err.partition("    Command:")[0]
    assert (
        "Could not lock the environment for platform linux-64"
        in header_before_proc_dump
    )
    assert "nothing provides foo >=9" in header_before_proc_dump


@pytest.mark.parametrize(
    ("name", "version_output", "expects_flag"),
    [
        ("conda", "conda 24.11.3", True),
        ("conda", "conda 0.0.0.dev0+placeholder", True),
        ("conda", "1.5.12", False),
        ("conda", "2.10.0", False),
        ("conda-standalone", "conda 24.11.3", True),
        ("mamba", "mamba 1.5.12\nconda 24.11.3", True),
        ("mamba", "mamba 2.10.0\nconda 24.11.3", False),
        ("mamba", "mamba 1.5.12\nconda not-a-version", False),
        ("py-solver", "mamba 1.5.12\nconda 24.11.3", True),
        ("mamba", "0.8.2", False),
        ("mamba", "1.5.12", False),
        ("mamba", "2.0.0rc4", False),
        ("mamba", "2.10.0", False),
        ("mamba", "unparseable", False),
        ("micromamba", "0.8.2", False),
        ("micromamba", "1.5.12", False),
        ("micromamba", "2.10.0", False),
        ("mamba2", "2.10.0", False),
    ],
)
def test_solve_specs_for_arch_no_default_packages_by_flavor(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version_output: str,
    expects_flag: bool,
) -> None:
    executable = fake_executable(name, version_output)
    describe_executable(executable)
    real_run = subprocess.run
    commands: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if "--version" in cmd:
            return real_run(cmd, **kwargs)
        commands.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"actions": {"LINK": [], "FETCH": []}}),
            stderr="",
        )

    monkeypatch.setattr(conda_solver.subprocess, "run", run)
    conda_solver.solve_specs_for_arch(
        conda=executable,
        channels=[Channel.from_string("conda-forge")],
        specs=["zlib"],
        platform="linux-64",
    )
    assert ("--no-default-packages" in commands[0]) is expects_flag


def test_live_create_ignores_condarc_default_packages(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = platform_subdir()
    _isolate_solver_env(
        tmp_path,
        monkeypatch,
        condarc_text=(
            "channels: []\n"
            "create_default_packages:\n"
            "  - leaf=1.0\n"
            "  - conflicting-default\n"
            "  - unrequested-default\n"
        ),
    )
    ch_dir = tmp_path / "channel"
    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0", "depends": ["leaf >=1"]},
            {"name": "leaf", "version": "1.0"},
            {"name": "leaf", "version": "2.0"},
            {"name": "conflicting-default", "version": "1.0"},
            {"name": "unrequested-default", "version": "1.0"},
        ],
    )
    for repodata_name in ("repodata.json", "current_repodata.json"):
        rp = ch_dir / native / repodata_name
        data = json.loads(rp.read_text(encoding="utf-8"))
        data["packages"]["conflicting-default-1.0-0.tar.bz2"]["constrains"] = [
            "root <0"
        ]
        rp.write_text(json.dumps(data), encoding="utf-8")

    channel = Channel.from_string(ch_dir.as_uri())
    planned = conda_solver.solve_conda(
        conda=conda_exe,
        specs={"root": VersionedDependency(name="root", version="*")},
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert set(planned) == {"root", "leaf"}
    assert planned["leaf"].version == "2.0"

    # Also verify a micromamba binary copied under the filename 'mamba' is not
    # sent --no-default-packages (which CLI11 rejects with exit status 109).
    info = describe_executable(conda_exe)
    if info.flavor == "micromamba":
        renamed_dir = tmp_path / "renamed"
        renamed_dir.mkdir()
        renamed_mamba = renamed_dir / (
            "mamba.exe" if sys.platform == "win32" else "mamba"
        )
        shutil.copy2(info.path, renamed_mamba)
        cache_renamed = tmp_path / "pkgs_cache_renamed"
        cache_renamed.mkdir()
        monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_renamed))
        renamed_planned = conda_solver.solve_conda(
            conda=renamed_mamba,
            specs={"root": VersionedDependency(name="root", version="*")},
            locked={},
            update=[],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )
        assert set(renamed_planned) == {"root", "leaf"}
        assert renamed_planned["leaf"].version == "2.0"


def test_fake_conda_environment_records_direct_spec_names() -> None:
    with conda_solver.fake_conda_environment(
        [], "linux-64", specs=["root >=2", "conda-forge::other <3"]
    ) as prefix:
        history_text = (Path(prefix) / "conda-meta" / "history").read_text(
            encoding="utf-8"
        )
        assert '# update specs: ["root", "other"]' in history_text

    with conda_solver.fake_conda_environment([], "linux-64") as empty_prefix:
        assert (Path(empty_prefix) / "conda-meta" / "history").read_text(
            encoding="utf-8"
        ) == ""


def test_update_preserves_untouched_direct_specs_when_constraints_change(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selective --update must not enforce edited constraints on non-target
    direct dependencies."""
    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0"},
            {"name": "root", "version": "2.0"},
            {"name": "other", "version": "1.0"},
            {"name": "other", "version": "2.0"},
        ],
    )
    channel = Channel.from_string(ch_dir.as_uri())
    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version="<2"),
            "other": VersionedDependency(name="other", version="<2"),
        },
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert initial["root"].version == "1.0"
    assert initial["other"].version == "1.0"

    cache_upd = tmp_path / "pkgs_cache_upd"
    cache_upd.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_upd))
    updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version=">1"),
            "other": VersionedDependency(name="other", version=">1"),
        },
        locked=initial,
        update=["root"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert updated["root"].version == "2.0"
    assert updated["other"].version == "1.0"


def test_update_specs_for_arch_drops_unlinked_and_holds_pruned_specs(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert conda_solver._unlinked_only_names({"actions": {"LINK": []}}) == set()
    assert conda_solver._unlinked_only_names(
        {
            "actions": {
                "LINK": [{"name": "root", "version": "2.0"}],
                "UNLINK": [
                    {"name": "root", "version": "1.0"},
                    {"name": "helper", "version": "1.0"},
                ],
            }
        }
    ) == {"helper"}

    executable = fake_executable("micromamba", "2.10.0")
    describe_executable(executable)
    real_run = subprocess.run
    monkeypatch.setattr(
        conda_solver,
        "_get_installed_conda_packages",
        lambda conda, platform, prefix: {
            "root": {"name": "root", "version": "1.0", "build": "0"},
            "helper": {"name": "helper", "version": "1.0", "build": "cpu_0"},
            "extra": {"name": "extra", "version": "1.0", "build_string": "py_0"},
            "guard": {"name": "guard", "version": "1.0", "build": "0"},
            "obsolete": {"name": "obsolete", "version": "1.0", "build": "0"},
        },
    )
    root_link = {
        "name": "root",
        "version": "2.0",
        "build": "0",
        "channel": "conda-forge",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/root-2.0-0.tar.bz2",
        "dist_name": "root-2.0-0",
        "depends": ["a", "b"],
    }
    root_fetch = {
        "name": "root",
        "version": "2.0",
        "fn": "root-2.0-0.tar.bz2",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/root-2.0-0.tar.bz2",
        "subdir": "linux-64",
        "md5": "a" * 32,
    }
    unlinked_plan = {
        "actions": {
            "LINK": [root_link],
            "UNLINK": [
                {"name": "root", "version": "1.0", "build": "0"},
                {"name": "helper", "version": "1.0", "build": "cpu_0"},
                {"name": "extra", "version": "1.0", "build_string": "py_0"},
                {"name": "obsolete", "version": "1.0", "build": "0"},
            ],
            "FETCH": [root_fetch],
        }
    }
    locked_deps = {
        "helper": LockedDependency(
            name="helper",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/helper-1.0-cpu_0.tar.bz2",
            hash=HashModel(md5="b" * 32),
        ),
        "extra": LockedDependency(
            name="extra",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/extra-1.0-py_0.tar.bz2",
            hash=HashModel(md5="e" * 32),
        ),
        "guard": LockedDependency(
            name="guard",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/guard-1.0-0.tar.bz2",
            hash=HashModel(md5="c" * 32),
        ),
        "obsolete": LockedDependency(
            name="obsolete",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/obsolete-1.0-0.tar.bz2",
            hash=HashModel(md5="f" * 32),
        ),
    }

    for rejected_retry in [
        subprocess.CompletedProcess(["x"], 1, stdout="", stderr="conflict"),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "success": False,
                    "actions": {
                        "LINK": [root_link],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    },
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [
                            {
                                **root_link,
                                "url": "https://other.invalid/root-2.0-0.tar.bz2",
                            }
                        ],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [
                            {
                                **{k: v for k, v in root_link.items() if k != "build"},
                                "build_string": "1",
                            }
                        ],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [
                            root_link,
                            {"name": "bonus", "version": "1.0", "build": "0"},
                        ],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [],
                        "UNLINK": [
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [{**root_link, "version": "1.5"}],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [{**root_link, "build": "1"}],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [{**root_link, "channel": "other"}],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [root_link],
                        "UNLINK": [{"name": "root", "version": "1.0", "build": "0"}],
                    }
                }
            ),
            stderr="",
        ),
        subprocess.CompletedProcess(
            ["x"],
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [root_link],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                            {"name": "guard", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        ),
    ]:
        calls_rej: list[list[str]] = []

        def run_rejected(
            cmd: list[str], _resp: Any = rejected_retry, **kwargs: Any
        ) -> Any:
            if "--version" in cmd:
                return real_run(cmd, **kwargs)
            calls_rej.append(cmd)
            if len(calls_rej) == 1:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(unlinked_plan), stderr=""
                )
            return _resp

        monkeypatch.setattr(conda_solver.subprocess, "run", run_rejected)
        with pytest.raises(
            RuntimeError,
            match=(
                r"updating \['root >=2'\] removed requested package\(s\) "
                r"\['extra >=1', 'helper >=1'\] "
                r"\(try adding --update extra --update helper\)"
            ),
        ):
            conda_solver.update_specs_for_arch(
                conda=executable,
                specs=["root >=2", "helper >=1", "extra >=1", "guard *"],
                locked=locked_deps,
                update=["root"],
                platform="linux-64",
                channels=[Channel.from_string("conda-forge")],
            )
        assert len(calls_rej) == 2
        assert calls_rej[1][calls_rej[1].index("--dry-run") + 1 :] == [
            "root >=2",
            "extra ==1.0 py_0",
            "helper ==1.0 cpu_0",
        ]

    nested_locked = {
        "helper": LockedDependency(
            name="helper",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/helper-1.0-0.tar.bz2",
            hash=HashModel(md5="b" * 32),
            dependencies={"leaf": ">=1", "__unix": ""},
        ),
        "leaf": LockedDependency(
            name="leaf",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/leaf-1.0-0.tar.bz2",
            hash=HashModel(md5="d" * 32),
            dependencies={"tail": ">=1"},
        ),
    }
    assert conda_solver._locked_dependency_closure(
        {"helper"},
        nested_locked,
        {"helper": {}, "leaf": {}, "tail": {}, "obsolete": {}},
    ) == {"helper", "leaf", "tail"}

    calls_trans: list[list[str]] = []

    def run_transitive(cmd: list[str], **kwargs: Any) -> Any:
        if "--version" in cmd:
            return real_run(cmd, **kwargs)
        calls_trans.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps(unlinked_plan), stderr=""
        )

    monkeypatch.setattr(conda_solver.subprocess, "run", run_transitive)
    transitive_res = conda_solver.update_specs_for_arch(
        conda=executable,
        specs=["root >=2", "guard *"],
        locked=locked_deps,
        update=["root"],
        platform="linux-64",
        channels=[Channel.from_string("conda-forge")],
    )
    assert len(calls_trans) == 1
    assert sorted(e["name"] for e in transitive_res["actions"]["LINK"]) == [
        "guard",
        "root",
    ]


def test_update_drops_unlinked_transitive_packages(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When root 2.0 declares constrains: ['helper <0'] and helper is purely
    transitive, --update root drops helper from the solution."""
    if is_mamba(conda_exe):
        pytest.skip("mamba pins all non-target installed package versions")
    exe_info = describe_executable(conda_exe)
    if (
        exe_info.flavor == "conda"
        and exe_info.version is not None
        and exe_info.version < Version("4.8")
    ):
        pytest.skip("conda < 4.8 does not uninstall conflicting transitive packages")
    if (
        exe_info.version is not None
        and exe_info.version < Version("0.22")
        and (
            exe_info.flavor == "micromamba"
            or determine_conda_version(exe_info.path) == Version("0.0.0")
        )
    ):
        pytest.skip(
            "micromamba < 0.22 does not auto-uninstall conflicting packages on update"
        )

    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0", "depends": ["helper >=1"]},
            {"name": "helper", "version": "1.0"},
        ],
    )
    channel = Channel.from_string(ch_dir.as_uri())
    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs={"root": VersionedDependency(name="root", version="*")},
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert set(initial) == {"root", "helper"}

    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0", "depends": ["helper >=1"]},
            {"name": "root", "version": "2.0", "constrains": ["helper <0"]},
            {"name": "helper", "version": "1.0"},
        ],
    )
    cache_trans = tmp_path / "pkgs_cache_trans"
    cache_trans.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_trans))
    updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs={"root": VersionedDependency(name="root", version=">=2")},
        locked=initial,
        update=["root"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert set(updated) == {"root"}
    assert updated["root"].version == "2.0"


def test_update_rejects_unlinked_requested_package(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When helper is explicitly requested in specs alongside root >=2 and
    root 2.0 declares constrains: ['helper <0'], --update root fails cleanly
    with RuntimeError instead of carrying helper forward or raising KeyError."""
    exe_info = describe_executable(conda_exe)
    if (
        exe_info.version is not None
        and exe_info.version < Version("1.4")
        and (
            exe_info.flavor == "micromamba"
            or determine_conda_version(exe_info.path) == Version("0.0.0")
        )
    ):
        pytest.skip("micromamba < 1.4 does not enforce update version bounds")

    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0", "depends": ["helper >=1"]},
            {"name": "helper", "version": "1.0"},
        ],
    )
    channel = Channel.from_string(ch_dir.as_uri())
    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version="*"),
            "helper": VersionedDependency(name="helper", version="*"),
        },
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert set(initial) == {"root", "helper"}

    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0", "depends": ["helper >=1"]},
            {"name": "root", "version": "2.0", "constrains": ["helper <0"]},
            {"name": "helper", "version": "1.0"},
        ],
    )
    cache_upd = tmp_path / "pkgs_cache_upd"
    cache_upd.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_upd))
    with pytest.raises(RuntimeError, match="Could not lock the environment"):
        conda_solver.solve_conda(
            conda=conda_exe,
            specs={
                "root": VersionedDependency(name="root", version=">=2"),
                "helper": VersionedDependency(name="helper", version="*"),
            },
            locked=initial,
            update=["root"],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )


def test_update_keeps_compatible_direct_spec_when_dependency_edge_dropped(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When root 1.0 depended on helper >=1 (with nested dependencies leaf ->
    tail) plus obsolete >=1, and root 2.0 drops those dependencies without
    conflicting with helper, --update root preserves helper 1.0 and its
    dependency closure (leaf, tail) at their locked artifacts without upgrading
    untargeted helper, and still drops obsolete on libmamba 2."""
    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    packages_v1 = [
        {
            "name": "root",
            "version": "1.0",
            "depends": ["helper >=1", "obsolete >=1"],
        },
        {"name": "helper", "version": "1.0", "depends": ["leaf >=1"]},
        {"name": "leaf", "version": "1.0", "depends": ["tail >=1"]},
        {"name": "tail", "version": "1.0"},
        {"name": "obsolete", "version": "1.0"},
    ]
    _write_local_channel(ch_dir, native, packages_v1)
    channel = Channel.from_string(ch_dir.as_uri())
    open_specs: dict[str, Dependency] = {
        "root": VersionedDependency(name="root", version="*"),
        "helper": VersionedDependency(name="helper", version="*"),
    }
    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert set(initial) == {"root", "helper", "leaf", "tail", "obsolete"}

    _write_local_channel(
        ch_dir,
        native,
        [
            *packages_v1,
            {"name": "root", "version": "2.0"},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=1"]},
        ],
    )
    exe_info = describe_executable(conda_exe)
    is_libmamba2 = (
        exe_info.flavor in ("mamba", "micromamba")
        and exe_info.version is not None
        and exe_info.version.major >= 2
    )
    cache_dir = tmp_path / "pkgs_cache_edge"
    cache_dir.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_dir))
    updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked=initial,
        update=["root"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert updated["root"].version == "2.0"
    assert updated["helper"].version == "1.0"
    for retained_name in ("leaf", "tail", "helper"):
        assert updated[retained_name].url == initial[retained_name].url
        assert updated[retained_name].hash == initial[retained_name].hash
    if is_libmamba2:
        assert set(updated) == {"root", "helper", "leaf", "tail"}


def test_pruned_update_target_upgrade_and_hold_fallback(
    fake_executable: Callable[[str, str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = fake_executable("micromamba", "2.10.0")
    describe_executable(executable)
    real_run = subprocess.run
    monkeypatch.setattr(
        conda_solver,
        "_get_installed_conda_packages",
        lambda conda, platform, prefix: {
            "root": {"name": "root", "version": "1.0", "build": "0"},
            "helper": {"name": "helper", "version": "1.0", "build": "cpu_0"},
            "extra": {"name": "extra", "version": "1.0", "build_string": "py_0"},
            "guard": {"name": "guard", "version": "1.0", "build": "0"},
            "obsolete": {"name": "obsolete", "version": "1.0", "build": "0"},
        },
    )
    root_link = {
        "name": "root",
        "version": "2.0",
        "build": "0",
        "channel": "conda-forge",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/root-2.0-0.tar.bz2",
        "dist_name": "root-2.0-0",
        "depends": ["a", "b"],
    }
    root_fetch = {
        "name": "root",
        "version": "2.0",
        "fn": "root-2.0-0.tar.bz2",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/root-2.0-0.tar.bz2",
        "subdir": "linux-64",
        "md5": "a" * 32,
    }
    helper2_link = {
        "name": "helper",
        "version": "2.0",
        "build": "cpu_0",
        "channel": "conda-forge",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/helper-2.0-cpu_0.tar.bz2",
        "dist_name": "helper-2.0-cpu_0",
    }
    unlinked_plan = {
        "actions": {
            "LINK": [root_link],
            "UNLINK": [
                {"name": "root", "version": "1.0", "build": "0"},
                {"name": "helper", "version": "1.0", "build": "cpu_0"},
                {"name": "extra", "version": "1.0", "build_string": "py_0"},
                {"name": "obsolete", "version": "1.0", "build": "0"},
            ],
            "FETCH": [root_fetch],
        }
    }
    locked_deps = {
        "root": LockedDependency(
            name="root",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/root-1.0-0.tar.bz2",
            hash=HashModel(md5="d" * 32),
        ),
        "helper": LockedDependency(
            name="helper",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/helper-1.0-cpu_0.tar.bz2",
            hash=HashModel(md5="b" * 32),
        ),
        "extra": LockedDependency(
            name="extra",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/extra-1.0-py_0.tar.bz2",
            hash=HashModel(md5="e" * 32),
        ),
        "guard": LockedDependency(
            name="guard",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/guard-1.0-0.tar.bz2",
            hash=HashModel(md5="c" * 32),
        ),
        "obsolete": LockedDependency(
            name="obsolete",
            version="1.0",
            manager="conda",
            platform="linux-64",
            url="https://conda.anaconda.org/conda-forge/linux-64/obsolete-1.0-0.tar.bz2",
            hash=HashModel(md5="f" * 32),
        ),
    }

    for bad_target_upgrade in [
        {
            "actions": {
                "LINK": [helper2_link],
                "UNLINK": [
                    {"name": "helper", "version": "1.0", "build": "cpu_0"},
                    {"name": "obsolete", "version": "1.0", "build": "0"},
                ],
                "FETCH": [helper2_link],
            }
        },
        {
            "actions": {
                "LINK": [{**root_link, "version": "1.5"}, helper2_link],
                "UNLINK": [
                    {"name": "root", "version": "1.0", "build": "0"},
                    {"name": "helper", "version": "1.0", "build": "cpu_0"},
                    {"name": "obsolete", "version": "1.0", "build": "0"},
                ],
                "FETCH": [root_fetch],
            }
        },
        {
            "actions": {
                "LINK": [
                    root_link,
                    helper2_link,
                    {"name": "guard", "version": "2.0", "build": "0"},
                ],
                "UNLINK": [
                    {"name": "root", "version": "1.0", "build": "0"},
                    {"name": "helper", "version": "1.0", "build": "cpu_0"},
                    {"name": "obsolete", "version": "1.0", "build": "0"},
                ],
                "FETCH": [root_fetch],
            }
        },
        {
            "actions": {
                "LINK": [root_link, helper2_link],
                "UNLINK": [
                    {"name": "root", "version": "1.0", "build": "0"},
                    {"name": "helper", "version": "1.0", "build": "cpu_0"},
                ],
                "FETCH": [root_fetch],
            }
        },
        {
            "actions": {
                "LINK": [root_link, helper2_link],
                "UNLINK": [
                    {"name": "root", "version": "1.0", "build": "0"},
                    {"name": "helper", "version": "1.0", "build": "cpu_0"},
                    {"name": "obsolete", "version": "1.0", "build": "0"},
                    {"name": "guard", "version": "1.0", "build": "0"},
                ],
                "FETCH": [root_fetch],
            }
        },
    ]:
        target_rej_calls: list[list[str]] = []

        def run_target_rej(
            cmd: list[str], _bad: Any = bad_target_upgrade, **kwargs: Any
        ) -> Any:
            if "--version" in cmd:
                return real_run(cmd, **kwargs)
            target_rej_calls.append(cmd)
            if len(target_rej_calls) == 1:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(unlinked_plan), stderr=""
                )
            if len(target_rej_calls) == 2:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(_bad), stderr=""
                )
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")

        monkeypatch.setattr(conda_solver.subprocess, "run", run_target_rej)
        with pytest.raises(RuntimeError, match="removed requested package"):
            conda_solver.update_specs_for_arch(
                conda=executable,
                specs=["root *", "helper *", "extra *", "guard *"],
                locked=locked_deps,
                update=["root", "helper"],
                platform="linux-64",
                channels=[Channel.from_string("conda-forge")],
            )
        assert len(target_rej_calls) == 3
        assert target_rej_calls[1][target_rej_calls[1].index("--dry-run") + 1 :] == [
            "helper <0|>=0",
            "root *",
            "extra ==1.0 py_0",
        ]
        assert target_rej_calls[2][target_rej_calls[2].index("--dry-run") + 1 :] == [
            "root *",
            "extra ==1.0 py_0",
            "helper ==1.0 cpu_0",
        ]

    calls_ok: list[list[str]] = []
    compatible_root = {**root_link, "depends": ["b", "a"]}
    compatible_root["build_string"] = compatible_root.pop("build")
    compatible_retry = {
        "success": True,
        "actions": {
            "LINK": [compatible_root],
            "UNLINK": [
                {"name": "root", "version": "1.0", "build": "0"},
                {"name": "obsolete", "version": "1.0", "build": "0"},
            ],
            "FETCH": [root_fetch],
        },
    }
    seen_pinned: list[str] = []

    def run_compatible(cmd: list[str], **kwargs: Any) -> Any:
        if "--version" in cmd:
            return real_run(cmd, **kwargs)
        calls_ok.append(cmd)
        p_idx = cmd.index("-p")
        pin_path = Path(cmd[p_idx + 1]) / "conda-meta" / "pinned"
        if pin_path.is_file():
            seen_pinned.append(pin_path.read_text(encoding="utf-8"))
        if len(calls_ok) == 1:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(unlinked_plan), stderr=""
            )
        if len(calls_ok) == 2:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no upgrade")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps(compatible_retry), stderr=""
        )

    monkeypatch.setattr(conda_solver.subprocess, "run", run_compatible)
    kept_res = conda_solver.update_specs_for_arch(
        conda=executable,
        specs=["root *", "helper *", "extra *", "guard *"],
        locked=locked_deps,
        update=["root", "helper"],
        platform="linux-64",
        channels=[Channel.from_string("conda-forge")],
    )
    assert len(calls_ok) == 3
    assert len(seen_pinned) == 2
    assert seen_pinned[0].splitlines() == [
        "extra ==1.0 py_0",
        "guard ==1.0 0",
        "obsolete ==1.0 0",
        "root ==2.0 0",
    ]
    assert calls_ok[1][calls_ok[1].index("--dry-run") + 1 :] == [
        "helper <0|>=0",
        "root *",
        "extra ==1.0 py_0",
    ]
    assert calls_ok[2][calls_ok[2].index("--dry-run") + 1 :] == [
        "root *",
        "extra ==1.0 py_0",
        "helper ==1.0 cpu_0",
    ]
    assert sorted(e["name"] for e in kept_res["actions"]["LINK"]) == [
        "extra",
        "guard",
        "helper",
        "root",
    ]
    assert conda_solver._require_any_version("root *") == "root <0|>=0"
    assert conda_solver._require_any_version("root >=2") == "root >=2"
    assert (
        conda_solver._require_any_version("conda-forge::helper *")
        == "conda-forge::helper[version='<0|>=0']"
    )
    assert conda_solver._locked_dependency_closure(
        {"helper"},
        {
            "helper": LockedDependency(
                name="helper",
                version="1.0",
                manager="conda",
                platform="linux-64",
                url="https://conda.anaconda.org/conda-forge/linux-64/helper-1.0-0.tar.bz2",
                hash=HashModel(md5="b" * 32),
            ),
            "leaf": LockedDependency(
                name="leaf",
                version="1.0",
                manager="conda",
                platform="linux-64",
                url="https://conda.anaconda.org/conda-forge/linux-64/leaf-1.0-0.tar.bz2",
                hash=HashModel(md5="d" * 32),
                dependencies={"tail": ">=1"},
            ),
        },
        {"helper": {}, "leaf": {}, "tail": {}, "obsolete": {}},
        linked={"helper": {"depends": ["bridge >=1"]}, "bridge": {}},
        fetched={"bridge": {"depends": ["leaf >=1"]}},
    ) == {"helper", "bridge", "leaf", "tail"}


def test_keep_compatible_pruned_specs_restores_existing_pinned_file(
    fake_executable: Callable[[str, str], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mamba's pre-existing conda-meta/pinned is temporarily replaced with exact
    version+build pins during pruned-target retries and restored afterward."""
    mamba_exe = fake_executable("mamba", "2.10.0")
    describe_executable(mamba_exe)
    conda_meta = tmp_path / "conda-meta"
    conda_meta.mkdir()
    orig_pin = conda_meta / "pinned"
    orig_pin.write_text("guard ==1.0\n", encoding="utf-8")

    root_link = {
        "name": "root",
        "version": "2.0",
        "build": "0",
        "channel": "conda-forge",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/root-2.0-0.tar.bz2",
    }
    helper2_link = {
        "name": "helper",
        "version": "2.0",
        "build": "cpu_0",
        "channel": "conda-forge",
        "url": "https://conda.anaconda.org/conda-forge/linux-64/helper-2.0-cpu_0.tar.bz2",
    }
    initial_plan: Any = {
        "actions": {
            "LINK": [
                {**root_link, "depends": ["a", "b"]},
                {"name": "__unix", "version": "0", "build": "0"},
            ],
            "UNLINK": [
                {"name": "root", "version": "1.0", "build": "0"},
                {"name": "helper", "version": "1.0", "build": "cpu_0"},
                {"name": "obsolete", "version": "1.0", "build": "0"},
            ],
            "FETCH": [],
        }
    }
    retry_plan = {
        "actions": {
            "LINK": [
                {**root_link, "depends": ["b", "a"]},
                {"name": "__unix", "version": "0", "build": "0"},
                helper2_link,
            ],
            "UNLINK": [
                {"name": "root", "version": "1.0", "build": "0"},
                {"name": "helper", "version": "1.0", "build": "cpu_0"},
                {"name": "obsolete", "version": "1.0", "build": "0"},
            ],
            "FETCH": [],
        }
    }
    pins_during: list[str] = []

    def run_retry(cmd: list[str], **kwargs: Any) -> Any:
        pins_during.append(orig_pin.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps(retry_plan), stderr=""
        )

    monkeypatch.setattr(conda_solver.subprocess, "run", run_retry)
    _, linked, still_removed = conda_solver._keep_compatible_pruned_specs(
        dryrun_install=initial_plan,
        args=[str(mamba_exe), "update"],
        prefix=str(tmp_path),
        platform="linux-64",
        installed={
            "helper": {"name": "helper", "version": "1.0", "build": "cpu_0"},  # type: ignore[dict-item]
            "guard": {"name": "guard", "version": "1.0", "build": "cpu_0"},  # type: ignore[dict-item]
            "obsolete": {"name": "obsolete", "version": "1.0", "build": "0"},  # type: ignore[dict-item]
        },
        locked={},
        spec_for_name={"root": "root *", "helper": "helper *", "guard": "guard *"},
        target_names=["helper", "root"],
    )
    assert pins_during == ["guard ==1.0 cpu_0\nobsolete ==1.0 0\nroot ==2.0 0\n"]
    assert orig_pin.read_text(encoding="utf-8") == "guard ==1.0\n"
    assert set(linked) == {"__unix", "helper", "root"}
    assert still_removed == {"obsolete"}

    sf_calls = 0

    def run_success_false_then_hold(cmd: list[str], **kwargs: Any) -> Any:
        nonlocal sf_calls
        sf_calls += 1
        if sf_calls == 1:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"success": False, "actions": {"LINK": [root_link]}}),
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "actions": {
                        "LINK": [
                            root_link,
                            {"name": "__unix", "version": "0", "build": "0"},
                        ],
                        "UNLINK": [
                            {"name": "root", "version": "1.0", "build": "0"},
                            {"name": "obsolete", "version": "1.0", "build": "0"},
                        ],
                    }
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(conda_solver.subprocess, "run", run_success_false_then_hold)
    _, sf_linked, sf_removed = conda_solver._keep_compatible_pruned_specs(
        dryrun_install=initial_plan,
        args=[str(mamba_exe), "update"],
        prefix=str(tmp_path),
        platform="linux-64",
        installed={
            "helper": {"name": "helper", "version": "1.0", "build": "cpu_0"},  # type: ignore[dict-item]
            "guard": {"name": "guard", "version": "1.0", "build": "cpu_0"},  # type: ignore[dict-item]
            "obsolete": {"name": "obsolete", "version": "1.0", "build": "0"},  # type: ignore[dict-item]
        },
        locked={},
        spec_for_name={"root": "root *", "helper": "helper *", "guard": "guard *"},
        target_names=["helper", "root"],
    )
    assert sf_calls == 2
    assert set(sf_linked) == {"__unix", "root"}
    assert sf_removed == {"obsolete"}


def test_update_upgrades_pruned_targets_when_compatible(
    conda_exe: PathLike,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an explicit --update target is orphan-pruned because another
    updated target dropped its dependency edge on it, libmamba 2 still upgrades
    the pruned target when compatible (including intermediate versions,
    dependency-ownership transfers, and independent multi-target updates), and
    falls back to holding its locked artifact when blocked."""
    native = platform_subdir()
    _isolate_solver_env(tmp_path, monkeypatch)
    ch_dir = tmp_path / "channel"
    packages_v1 = [
        {
            "name": "root",
            "version": "1.0",
            "depends": ["helper >=1", "obsolete >=1"],
        },
        {"name": "helper", "version": "1.0", "depends": ["leaf >=1"]},
        {"name": "leaf", "version": "1.0", "depends": ["tail >=1"]},
        {"name": "tail", "version": "1.0"},
        {"name": "obsolete", "version": "1.0"},
    ]
    _write_local_channel(ch_dir, native, packages_v1)
    channel = Channel.from_string(ch_dir.as_uri())
    open_specs: dict[str, Dependency] = {
        "root": VersionedDependency(name="root", version="*"),
        "helper": VersionedDependency(name="helper", version="*"),
    }
    initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    _write_local_channel(
        ch_dir,
        native,
        [
            *packages_v1,
            {"name": "root", "version": "2.0"},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=1"]},
        ],
    )
    exe_info = describe_executable(conda_exe)
    is_libmamba2 = (
        exe_info.flavor in ("mamba", "micromamba")
        and exe_info.version is not None
        and exe_info.version.major >= 2
    )
    is_old_umamba = (
        exe_info.version is not None
        and exe_info.version < Version("1.4")
        and (
            exe_info.flavor == "micromamba"
            or determine_conda_version(exe_info.path) == Version("0.0.0")
        )
    )
    pinned_specs: dict[str, Dependency] = {
        "root": VersionedDependency(name="root", version="*"),
        "helper": VersionedDependency(name="helper", version="==1.0"),
    }
    cases: list[tuple[dict[str, Dependency], str]] = [(open_specs, "2.0")]
    if not is_old_umamba:
        cases.append((pinned_specs, "1.0"))
    for idx, (cur_specs, expected_helper) in enumerate(cases):
        cache_dir = tmp_path / f"pkgs_cache_tgt_{idx}"
        cache_dir.mkdir()
        monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_dir))
        updated = conda_solver.solve_conda(
            conda=conda_exe,
            specs=cur_specs,
            locked=initial,
            update=["root", "helper"],
            platform=native,
            channels=[channel],
            mapping_url=DEFAULT_MAPPING_URL,
        )
        assert updated["root"].version == "2.0"
        assert updated["helper"].version == expected_helper
        if is_libmamba2:
            assert set(updated) == {"root", "helper", "leaf", "tail"}

    if is_old_umamba:
        return

    _write_local_channel(
        ch_dir,
        native,
        [
            *packages_v1,
            {"name": "root", "version": "2.0", "constrains": ["helper <2"]},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=1"]},
        ],
    )
    cache_fb = tmp_path / "pkgs_cache_edge_fb"
    cache_fb.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_fb))
    fb_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked=initial,
        update=["root", "helper"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert (fb_updated["root"].version, fb_updated["helper"].version) in {
        ("2.0", "1.0"),
        ("1.0", "2.0"),
    }
    if is_libmamba2:
        assert (fb_updated["root"].version, fb_updated["helper"].version) == (
            "2.0",
            "1.0",
        )
        assert set(fb_updated) == {"root", "helper", "leaf", "tail"}

    _write_local_channel(
        ch_dir,
        native,
        [
            *packages_v1,
            {"name": "root", "version": "2.0"},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=2"]},
            {"name": "leaf", "version": "2.0", "depends": ["tail >=1"]},
        ],
    )
    cache_leaf = tmp_path / "pkgs_cache_edge_leaf"
    cache_leaf.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_leaf))
    leaf_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked=initial,
        update=["root", "helper"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert leaf_updated["root"].version == "2.0"
    assert (leaf_updated["helper"].version, leaf_updated["leaf"].version) in {
        ("1.0", "1.0"),
        ("2.0", "2.0"),
    }
    if is_libmamba2:
        assert leaf_updated["helper"].version == "1.0"
        assert leaf_updated["leaf"].version == "1.0"
        assert set(leaf_updated) == {"root", "helper", "leaf", "tail"}

    _write_local_channel(
        ch_dir,
        native,
        [
            *packages_v1,
            {"name": "root", "version": "2.0", "constrains": ["helper >=2"]},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=1"]},
        ],
    )
    cache_req = tmp_path / "pkgs_cache_edge_req"
    cache_req.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_req))
    req_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version=">=2"),
            "helper": VersionedDependency(name="helper", version="*"),
        },
        locked=initial,
        update=["root", "helper"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert req_updated["root"].version == "2.0"
    assert req_updated["helper"].version == "2.0"

    transfer_v1 = [
        {
            "name": "root",
            "version": "1.0",
            "depends": ["helper >=1", "other >=1", "leaf >=1", "obsolete >=1"],
        },
        {"name": "helper", "version": "1.0"},
        {"name": "other", "version": "1.0"},
        {"name": "leaf", "version": "1.0"},
        {"name": "obsolete", "version": "1.0"},
    ]
    _write_local_channel(ch_dir, native, transfer_v1)
    cache_tr_init = tmp_path / "pkgs_cache_tr_init"
    cache_tr_init.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_tr_init))
    tr_initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version="*"),
            "helper": VersionedDependency(name="helper", version="*"),
            "other": VersionedDependency(name="other", version="*"),
        },
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )

    _write_local_channel(
        ch_dir,
        native,
        [
            *transfer_v1,
            {"name": "root", "version": "2.0", "constrains": ["helper >=2"]},
            {"name": "helper", "version": "2.0", "depends": ["bridge >=1"]},
            {"name": "bridge", "version": "1.0", "depends": ["leaf >=1"]},
        ],
    )
    cache_tr = tmp_path / "pkgs_cache_tr"
    cache_tr.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_tr))
    tr_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version=">=2"),
            "helper": VersionedDependency(name="helper", version="*"),
            "other": VersionedDependency(name="other", version="*"),
        },
        locked=tr_initial,
        update=["root", "helper"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert tr_updated["root"].version == "2.0"
    assert tr_updated["helper"].version == "2.0"
    assert tr_updated["bridge"].version == "1.0"
    assert tr_updated["leaf"].version == "1.0"
    assert tr_updated["other"].version == "1.0"
    if is_libmamba2:
        assert "obsolete" not in tr_updated

    _write_local_channel(
        ch_dir,
        native,
        [
            *transfer_v1,
            {"name": "root", "version": "2.0", "constrains": ["other >=2"]},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=2"]},
            {"name": "other", "version": "2.0"},
            {"name": "leaf", "version": "2.0"},
        ],
    )
    cache_grp = tmp_path / "pkgs_cache_grp"
    cache_grp.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_grp))
    grp_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version=">=2"),
            "helper": VersionedDependency(name="helper", version="*"),
            "other": VersionedDependency(name="other", version="*"),
        },
        locked=tr_initial,
        update=["root", "helper", "other"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert grp_updated["root"].version == "2.0"
    assert grp_updated["other"].version == "2.0"
    if is_libmamba2:
        assert grp_updated["helper"].version == "1.0"
        assert set(grp_updated) == {"root", "helper", "other"}

    _write_local_channel(
        ch_dir,
        native,
        [
            {"name": "root", "version": "1.0", "depends": ["helper >=1"]},
            {"name": "root", "version": "2.0", "constrains": ["helper >=1.5,<2"]},
            {"name": "helper", "version": "1.0", "depends": ["leaf >=1"]},
            {"name": "helper", "version": "1.5", "depends": ["leaf >=1"]},
            {"name": "helper", "version": "2.0", "depends": ["leaf >=1"]},
            {"name": "leaf", "version": "1.0", "depends": ["tail >=1"]},
            {"name": "tail", "version": "1.0"},
            {"name": "obsolete", "version": "1.0"},
        ],
    )
    cache_rng = tmp_path / "pkgs_cache_rng"
    cache_rng.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_rng))
    rng_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked=initial,
        update=["root", "helper"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert (rng_updated["root"].version, rng_updated["helper"].version) in {
        ("2.0", "1.5"),
        ("1.0", "2.0"),
    }
    if is_libmamba2:
        assert (rng_updated["root"].version, rng_updated["helper"].version) == (
            "2.0",
            "1.5",
        )

    bld_v1 = [
        {"name": "root", "version": "1.0", "depends": ["helper >=1"]},
        {"name": "helper", "version": "1.0", "depends": ["leaf >=1"]},
        {"name": "leaf", "version": "1.0", "build": "cpu_0"},
    ]
    _write_local_channel(ch_dir, native, bld_v1)
    cache_bld_init = tmp_path / "pkgs_cache_bld_init"
    cache_bld_init.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_bld_init))
    bld_initial = conda_solver.solve_conda(
        conda=conda_exe,
        specs=open_specs,
        locked={},
        update=[],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    _write_local_channel(
        ch_dir,
        native,
        [
            *bld_v1,
            {"name": "root", "version": "2.0", "constrains": ["helper >=1.5"]},
            {"name": "helper", "version": "1.5", "depends": ["leaf >=1"]},
            {"name": "helper", "version": "2.0", "depends": ["leaf 1.0 gpu_0"]},
            {"name": "leaf", "version": "1.0", "build": "gpu_0"},
        ],
    )
    cache_bld = tmp_path / "pkgs_cache_bld"
    cache_bld.mkdir()
    monkeypatch.setattr(invoke_conda, "CONDA_PKGS_DIRS", str(cache_bld))
    bld_updated = conda_solver.solve_conda(
        conda=conda_exe,
        specs={
            "root": VersionedDependency(name="root", version=">=2"),
            "helper": VersionedDependency(name="helper", version="*"),
        },
        locked=bld_initial,
        update=["root", "helper"],
        platform=native,
        channels=[channel],
        mapping_url=DEFAULT_MAPPING_URL,
    )
    assert bld_updated["root"].version == "2.0"
    assert bld_updated["helper"].version in {"1.5", "2.0"}
    if is_libmamba2:
        assert bld_updated["helper"].version == "1.5"
        assert bld_updated["leaf"].url == bld_initial["leaf"].url
