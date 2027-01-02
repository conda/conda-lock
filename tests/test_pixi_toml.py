import shlex

from pathlib import Path

import pytest

from click.testing import CliRunner

from conda_lock.conda_lock import main


GENERATE_PIXI_TOML_COMMAND = """
conda-lock render-lock-spec --kind=pixi.toml --stdout \
  --file=environments/dev-environment.yaml \
  --file=pyproject.toml \
  --pixi-project-name=conda-lock \
  --pixi-exclude-newer=7d \
  --editable conda-lock=.
""".strip()


def test_generate_pixi_toml() -> None:
    """Ensure our generated pixi.toml agrees with the output of the command above.

    If this test fails, then you may need to update pixi.toml with the output
    of the above command.
    """
    tests_dir = Path(__file__).parent
    project_dir = tests_dir.parent
    expected = (project_dir / "pixi.toml").read_text()

    runner = CliRunner()
    args = shlex.split(GENERATE_PIXI_TOML_COMMAND)[1:]
    with pytest.warns(UserWarning) as record:
        result = runner.invoke(main, args)
    assert result.exit_code == 0

    assert result.stdout == expected
    # Pip deps with extras can't be converted to Conda deps.
    warning3 = """Extras not supported in Conda dep name='cachecontrol' manager='conda' category='main' extras=['filecache'] markers=None version='<0.16.0,>=0.14.0'"""
    for warning in [warning3]:
        assert any(warning in str(r.message) for r in record)
    assert len(set(str(r.message) for r in record)) == 1


def test_pixi_exclude_newer_options(tmp_path: Path) -> None:
    env_file = tmp_path / "environment.yml"
    env_file.write_text(
        "channels:\n  - conda-forge\nplatforms:\n  - linux-64\ndependencies:\n  - python >=3.11\n"
    )
    runner = CliRunner()

    without_flag = runner.invoke(
        main,
        [
            "render-lock-spec",
            "--kind=pixi.toml",
            "--stdout",
            f"--file={env_file}",
        ],
    )
    assert without_flag.exit_code == 0
    assert "exclude-newer" not in without_flag.stdout

    with_flag = runner.invoke(
        main,
        [
            "render-lock-spec",
            "--kind=pixi.toml",
            "--stdout",
            f"--file={env_file}",
            "--pixi-exclude-newer=7d",
        ],
    )
    assert with_flag.exit_code == 0
    assert 'exclude-newer = "7d"\n' in with_flag.stdout

    invalid_kind = runner.invoke(
        main,
        [
            "render-lock-spec",
            "--kind=raw",
            "--stdout",
            f"--file={env_file}",
            "--pixi-exclude-newer=7d",
        ],
    )
    assert invalid_kind.exit_code != 0
    assert isinstance(invalid_kind.exception, ValueError)
    assert "--pixi-exclude-newer option is only valid for pixi.toml" in str(
        invalid_kind.exception
    )

    with_exemptions = runner.invoke(
        main,
        [
            "render-lock-spec",
            "--kind=pixi.toml",
            "--stdout",
            f"--file={env_file}",
            "--pixi-exclude-newer=7d",
            "--pixi-exclude-newer-exempt=ensureconda==1.9.0",
            "--pixi-exclude-newer-exempt=dulwich>=1.2.20",
            "--pixi-exclude-newer-exempt=conda-forge::ruff",
            "--pixi-exclude-newer-exempt=boltons",
        ],
    )
    assert with_exemptions.exit_code == 0
    assert (
        'exclude-newer = {cutoff = "7d", exemptions = {ensureconda = "==1.9.0", '
        'dulwich = ">=1.2.20", ruff = {channel = "conda-forge"}, boltons = "*"}}\n'
        in with_exemptions.stdout
    )

    exempt_without_cutoff = runner.invoke(
        main,
        [
            "render-lock-spec",
            "--kind=pixi.toml",
            "--stdout",
            f"--file={env_file}",
            "--pixi-exclude-newer-exempt=ensureconda",
        ],
    )
    assert exempt_without_cutoff.exit_code != 0
    assert isinstance(exempt_without_cutoff.exception, ValueError)
    assert "--pixi-exclude-newer-exempt requires --pixi-exclude-newer" in str(
        exempt_without_cutoff.exception
    )

    duplicate_exempt = runner.invoke(
        main,
        [
            "render-lock-spec",
            "--kind=pixi.toml",
            "--stdout",
            f"--file={env_file}",
            "--pixi-exclude-newer=7d",
            "--pixi-exclude-newer-exempt=ensureconda==1.8.0",
            "--pixi-exclude-newer-exempt=ensureconda==1.9.0",
        ],
    )
    assert duplicate_exempt.exit_code != 0
    assert isinstance(duplicate_exempt.exception, ValueError)
    assert "Duplicate --pixi-exclude-newer-exempt package" in str(
        duplicate_exempt.exception
    )
