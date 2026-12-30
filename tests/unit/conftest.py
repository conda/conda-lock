from pathlib import Path

import pytest

from ensureconda import CondaExecutable

from conda_lock import invoke_conda
from conda_lock.invoke_conda import PathLike


@pytest.fixture(autouse=True)
def describe_executables_by_name(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Describe executables without running them.

    These tests name executables that do not exist, such as "micromamba" or
    "/solver", and replace subprocess. The version is unknown unless a test
    sets one. A test that creates its own stand-ins has them run instead.
    """
    if "fake_executable" in request.fixturenames:
        return

    def fake_identify(conda: PathLike) -> CondaExecutable:
        path = Path(conda)
        # A bare name on PATH arrives resolved, e.g. mamba.EXE on Windows.
        name = path.name.lower()
        for suffix in (".exe", ".bat", ".cmd"):
            name = name.removesuffix(suffix)
        if name == "micromamba":
            return CondaExecutable(path, "micromamba", None)
        if name == "mamba":
            return CondaExecutable(path, "mamba", None)
        return CondaExecutable(path, "conda", None)

    monkeypatch.setattr(invoke_conda, "_IDENTIFIED", {})
    monkeypatch.setattr(invoke_conda, "identify", fake_identify)
