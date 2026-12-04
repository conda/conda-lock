import json

from pathlib import Path
from zipfile import ZipFile

import pytest

from conda_lock._vendor.poetry.repositories.repository import Repository
from conda_lock.interfaces.vendored_poetry import PoetryPackage, Pool
from conda_lock.lockfile.v2prelim.models import HashModel, LockedDependency
from conda_lock.models.lock_spec import PathDependency
from conda_lock.pypi_solver import solve_pypi


@pytest.mark.parametrize(
    ("needs_tzdata", "conda_requests"), [(False, False), (True, False), (False, True)]
)
def test_pypi_categories_follow_conda_dependencies_by_conda_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    needs_tzdata: bool,
    conda_requests: bool,
) -> None:
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps({"tzdata": {"conda_name": "python-tzdata", "pypi_name": "tzdata"}})
    )

    wheel = tmp_path / "requests-2.0.0-py3-none-any.whl"
    metadata = "Metadata-Version: 2.1\nName: requests\nVersion: 2.0.0\nRequires-Dist: urllib3\n"
    if needs_tzdata:
        metadata += "Requires-Dist: tzdata\n"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("requests-2.0.0.dist-info/METADATA", metadata)
        archive.writestr("requests-2.0.0.dist-info/RECORD", "")

    platform = "linux-64"
    conda_packages = [
        ("python", "3.12.0", ["tzdata"], "main"),
        ("tzdata", "2025b", [], "main"),
        ("python-tzdata", "2025.2", ["python"], "dev"),
        ("urllib3", "2.5.0", ["python"], "dev"),
    ]
    if conda_requests:
        conda_packages.append(("requests", "1.0.0", ["python"], "dev"))
    conda_locked = {
        name: LockedDependency(
            name=name,
            version=version,
            manager="conda",
            platform=platform,
            dependencies=dict.fromkeys(dependencies, ""),
            url=f"file:///test/{platform}/{name}-{version}-0.conda",
            hash=HashModel(md5="0" * 32),
            categories={category},
        )
        for name, version, dependencies, category in conda_packages
    }
    repository = Repository(
        "fixture",
        [PoetryPackage("urllib3", "2.5.0"), PoetryPackage("tzdata", "2025.2")],
    )
    monkeypatch.setattr(
        "conda_lock.pypi_solver._prepare_repositories_pool",
        lambda *_, **__: Pool([repository]),
    )
    pip_locked = solve_pypi(
        pip_specs={
            "requests": PathDependency(
                name="requests", manager="pip", path=str(wheel), is_directory=False
            )
        },
        use_latest=[],
        pip_locked={},
        conda_locked=conda_locked,
        python_version="3.12.0",
        platform=platform,
        allow_pypi_requests=False,
        mapping_url=str(mapping),
    )

    assert set(pip_locked) == {"requests"}
    assert pip_locked["requests"].categories == {"main"}
    assert conda_locked["urllib3"].categories == {"main"}
    assert conda_locked["tzdata"].categories == {"main"}
    assert conda_locked["python-tzdata"].categories == {
        "main" if needs_tzdata else "dev"
    }
    if conda_requests:
        assert conda_locked["requests"].categories == {"dev"}
