import json
import subprocess

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conda_lock import conda_solver
from conda_lock.errors import CondaLockError
from conda_lock.invoke_conda import describe_executable
from conda_lock.lockfile.v2prelim.models import HashModel, LockedDependency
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
