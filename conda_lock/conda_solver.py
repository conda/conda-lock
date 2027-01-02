import json
import logging
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import time

from collections.abc import (
    Generator,
    Iterable,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
)
from contextlib import contextmanager
from functools import cache
from posixpath import expandvars
from textwrap import dedent
from typing import (
    Any,
    Literal,
    cast,
)
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from ensureconda.api import determine_conda_version
from packaging.version import Version

from conda_lock.errors import CondaLockError
from conda_lock.interfaces.vendored_conda import MatchSpec
from conda_lock.invoke_conda import (
    PathLike,
    _get_conda_flags,
    conda_env_override,
    conda_pkgs_dir,
    describe_executable,
    is_mamba,
    is_micromamba,
)
from conda_lock.lockfile import apply_categories
from conda_lock.lockfile.v2prelim.models import HashModel, LockedDependency
from conda_lock.models.channel import Channel, normalize_url_with_placeholders
from conda_lock.models.dry_run_install import DryRunInstall, FetchAction, LinkAction
from conda_lock.models.lock_spec import Dependency, VersionedDependency
from conda_lock.tempdir_manager import temporary_directory


logger = logging.getLogger(__name__)


def _to_match_spec(
    conda_dep_name: str,
    conda_version: str | None,
    build: str | None,
    conda_channel: str | None,
) -> str:
    kwargs = dict(name=conda_dep_name)
    if conda_version:
        kwargs["version"] = conda_version
    if build:
        kwargs["build"] = build
        if "version" not in kwargs:
            kwargs["version"] = "*"
    if conda_channel:
        kwargs["channel"] = conda_channel

    ms = MatchSpec(**kwargs)  # pyright: ignore[reportArgumentType]
    # Since MatchSpec doesn't round trip to the cli well
    if conda_channel:
        # this will return "channel_name::package_name"
        return str(ms)
    else:
        # this will return only "package_name" even if there's a channel in the kwargs
        return ms.conda_build_form()


def extract_json_object(proc_stdout: str) -> str:
    try:
        return proc_stdout[proc_stdout.index("{") : proc_stdout.rindex("}") + 1]
    except ValueError:
        return proc_stdout


def _json_solver_error(err_json: Mapping[str, Any], raw_stderr: str) -> str | None:
    if msg := _nonempty_str(err_json, "message"):
        return msg
    history = err_json.get("log_history")
    if isinstance(history, list):
        entries = [
            ((_nonempty_str(item, "level") or "").lower(), item_msg)
            for item in history
            if isinstance(item, Mapping)
            and (item_msg := _nonempty_str(item, "message"))
        ]
        severe = [m for level, m in entries if level in {"critical", "error", "fatal"}]
        if chosen := (severe or [m for _, m in entries]):
            return "\n".join(chosen)
    problems_raw = err_json.get("solver_problems")
    problems = (
        [p.strip() for p in problems_raw if isinstance(p, str) and p.strip()]
        if isinstance(problems_raw, list)
        else []
    )
    header = _nonempty_str(err_json, "error")
    if problems:
        prefix = header or raw_stderr
        return "\n".join([prefix, *problems] if prefix else problems)
    return header


def _extract_solver_error(proc: "subprocess.CompletedProcess[str]") -> str:
    raw_stdout = (proc.stdout or "").strip()
    raw_stderr = (proc.stderr or "").strip()
    if raw_stdout:
        try:
            err_json = json.loads(extract_json_object(raw_stdout))
        except json.JSONDecodeError:
            err_json = None
        if isinstance(err_json, Mapping):
            return _json_solver_error(err_json, raw_stderr) or raw_stderr or raw_stdout
    return raw_stdout or raw_stderr or f"exit status {proc.returncode}"


def solve_conda(
    conda: PathLike,
    specs: dict[str, Dependency],
    locked: dict[str, LockedDependency],
    update: list[str],
    platform: str,
    channels: list[Channel],
    mapping_url: str,
) -> dict[str, LockedDependency]:
    """
    Solve (or update a previous solution of) conda specs for the given platform

    Parameters
    ----------
    conda :
        Path to conda, mamba, or micromamba
    specs :
        Conda package specifications
    locked :
        Previous solution for the given platform (conda packages only)
    update :
        Named of packages to update to the latest version compatible with specs
    platform :
        Target platform
    channels :
        Channels to query

    """

    conda_specs = [
        _to_match_spec(dep.name, dep.version, dep.build, dep.conda_channel)
        for dep in specs.values()
        if isinstance(dep, VersionedDependency) and dep.manager == "conda"
    ]
    conda_locked = {dep.name: dep for dep in locked.values() if dep.manager == "conda"}
    to_update = set(update).intersection(conda_locked)

    if to_update:
        dry_run_install = update_specs_for_arch(
            conda=conda,
            platform=platform,
            channels=channels,
            specs=conda_specs,
            locked=conda_locked,
            update=list(to_update),
        )
    else:
        dry_run_install = solve_specs_for_arch(
            conda=conda,
            platform=platform,
            channels=channels,
            specs=conda_specs,
        )
    logging.debug("dry_run_install:\n%s", dry_run_install)

    # extract dependencies from package plan
    planned = {}
    for action in dry_run_install["actions"]["FETCH"]:
        dependency_specs: dict[str, list[MatchSpec]] = {}
        for dep in action.get("depends") or []:
            matchspec = MatchSpec(dep)  # pyright: ignore[reportArgumentType]
            dependency_specs.setdefault(matchspec.name, []).append(matchspec)

        dependencies = {}
        for name, matchspecs in dependency_specs.items():
            merged_matchspec = (
                matchspecs[0]
                if len(matchspecs) == 1
                else MatchSpec.merge(matchspecs)[0]
            )
            dependencies[name] = (
                merged_matchspec.version.spec_str
                if merged_matchspec.version is not None
                else ""
            )

        locked_dependency = LockedDependency(
            name=action["name"],
            version=action["version"],
            manager="conda",
            platform=platform,
            dependencies=dependencies,
            # TODO: Normalize URL here and inject env vars
            url=normalize_url_with_placeholders(action["url"], channels=channels),
            # NB: virtual packages may have no hash
            hash=HashModel(
                md5=action.get("md5") or "",
                sha256=action.get("sha256"),
            ),
        )
        planned[action["name"]] = locked_dependency

    # propagate categories from explicit to transitive dependencies
    apply_categories(
        requested={k: v for k, v in specs.items() if v.manager == "conda"},
        planned=planned,
        mapping_url=mapping_url,
    )

    return planned


def _nonempty_str(mapping: Mapping[str, Any], key: str) -> str | None:
    val = mapping.get(key)
    return val.strip() if isinstance(val, str) and val.strip() else None


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, str) and bool(item.strip()) for item in value
    )


def _archive_stem(fn: str) -> str | None:
    for ext in (".tar.bz2", ".conda"):
        if fn.endswith(ext):
            return fn[: -len(ext)]
    return None


def _extract_digests(mapping: Mapping[str, Any]) -> tuple[str, str | None] | None:
    md5, sha256 = mapping.get("md5"), mapping.get("sha256")
    if (md5 is not None and not isinstance(md5, str)) or (
        sha256 is not None and not isinstance(sha256, str)
    ):
        return None
    md5_str = md5.strip() if isinstance(md5, str) else ""
    sha256_str = sha256.strip() if isinstance(sha256, str) and sha256.strip() else None
    return md5_str, sha256_str


def _link_action_as_fetch(link: Mapping[str, Any]) -> FetchAction | None:
    """Synthesize a FETCH action directly from a rich libmamba LINK record."""
    if not all(_nonempty_str(link, k) for k in ("name", "version", "url")):
        return None
    if "depends" not in link or not (
        link["depends"] is None or _is_str_list(link["depends"])
    ):
        return None
    constrains = link.get("constrains")
    if constrains is not None and not _is_str_list(constrains):
        return None
    if (digests := _extract_digests(link)) is None:
        return None
    url_path = pathlib.PurePosixPath(unquote(urlsplit(link["url"]).path))
    return cast(
        FetchAction,
        {
            **link,
            "depends": list(link["depends"] or []),
            "constrains": list(constrains or []),
            "md5": digests[0],
            "sha256": digests[1],
            "fn": _nonempty_str(link, "fn") or url_path.name,
            "subdir": _nonempty_str(link, "subdir") or url_path.parent.name,
        },
    )


def _normalize_url_for_compare(url: str) -> str | None:
    try:
        split = urlsplit(expandvars(url.strip()))
        port = split.port
    except ValueError:
        return None
    scheme = split.scheme.lower()
    segs = [unquote(s) for s in split.path.split("/") if s]
    if scheme in {"http", "https"}:
        host = (split.hostname or "").lower()
        netloc = f"{host}:{port}" if port else host
        for i, seg in enumerate(segs):
            if seg == "t" and i + 3 < len(segs):
                del segs[i : i + 2]
                break
    else:
        netloc = split.netloc
    norm_path = "/" + "/".join(quote(s, safe="") for s in segs) if segs else ""
    return urlunsplit((scheme, netloc, norm_path, "", ""))


def _validate_repodata_record(record: Any, dist_name: str) -> str | None:
    if not isinstance(record, Mapping):
        return "record is not a JSON object"
    for key in ("name", "version", "url", "fn", "subdir"):
        if not _nonempty_str(record, key):
            return f"missing or invalid {key!r}"
    stem = _archive_stem(record["fn"])
    if stem is None or unquote(stem) != unquote(dist_name):
        return f"filename {record['fn']!r} does not match dist_name {dist_name!r}"
    if "depends" in record and not _is_str_list(record["depends"]):
        return "invalid 'depends' list"
    if record.get("constrains") is not None and not _is_str_list(record["constrains"]):
        return "invalid 'constrains' list"
    if _extract_digests(record) is None:
        return "invalid artifact digest"
    return None


def _link_candidate_urls(link: Mapping[str, Any], subdir: str, fn: str) -> list[str]:
    if link_url := _nonempty_str(link, "url"):
        return [link_url]
    if base_url := _nonempty_str(link, "base_url"):
        base = base_url.rstrip("/")
        if unquote(base.rsplit("/", 1)[-1]) == unquote(fn):
            return [base]
        urls = [f"{base}/{subdir}/{fn}"]
        if base.endswith(f"/{subdir}"):
            urls.append(f"{base}/{fn}")
        return urls
    return []


def _record_matches_link(
    record: Any,
    link: Mapping[str, Any],
    dist_name: str,
) -> str | None:
    if err := _validate_repodata_record(record, dist_name):
        return err
    if record["name"] != link.get("name") or record["version"] != link.get("version"):
        return "name/version mismatch with LINK"
    link_subdir = _nonempty_str(link, "subdir") or _nonempty_str(link, "platform")
    if link_subdir and record["subdir"] != link_subdir:
        return f"subdir {record['subdir']!r} != LINK {link_subdir!r}"
    link_build = _nonempty_str(link, "build") or _nonempty_str(link, "build_string")
    rec_build = _nonempty_str(record, "build") or _nonempty_str(record, "build_string")
    if link_build and rec_build and link_build != rec_build:
        return f"build {rec_build!r} != LINK {link_build!r}"
    if (
        type(link.get("build_number")) is int
        and type(record.get("build_number")) is int
        and link["build_number"] != record["build_number"]
    ):
        return (
            f"build_number {record['build_number']!r} != LINK {link['build_number']!r}"
        )
    fn = record["fn"]
    if (link_fn := _nonempty_str(link, "fn")) and unquote(link_fn) != unquote(fn):
        return f"fn {fn!r} != LINK {link_fn!r}"

    matched_digest = False
    for key in ("sha256", "md5"):
        if (ld := _nonempty_str(link, key)) and (rd := _nonempty_str(record, key)):
            if ld.lower() != rd.lower():
                return f"{key} mismatch with LINK"
            matched_digest = True

    norm_record_url = _normalize_url_for_compare(record["url"])
    if norm_record_url is None:
        return "malformed record url"
    if raw_candidates := _link_candidate_urls(
        link, link_subdir or record["subdir"], fn
    ):
        link_urls = {
            u
            for c in raw_candidates
            if (u := _normalize_url_for_compare(c)) is not None
        }
        if not link_urls:
            return "malformed LINK url"
        if norm_record_url not in link_urls:
            return "url mismatch with LINK"
    elif not matched_digest:
        return "LINK lacks url, base_url, and matching artifact digest"
    return None


def _read_repodata_record(
    pkgs_dirs: Sequence[pathlib.Path],
    dist_name: str,
    link: Mapping[str, Any],
) -> tuple[FetchAction | None, str | None]:
    """Read and validate repodata_record.json for ``dist_name`` across ``pkgs_dirs``.

    On rare occasion during CI tests, a package is still finishing extraction in
    the cache; retry up to 10 times at 0.1s intervals before giving up.
    """
    if not pkgs_dirs:
        return None, None
    num_retries = 10
    last_rejection: str | None = None
    for retry in range(1, num_retries + 1):
        last_rejection = None
        for pkgs_dir in pkgs_dirs:
            record_path = pkgs_dir / dist_name / "info" / "repodata_record.json"
            if not record_path.is_file():
                continue
            try:
                with open(record_path, encoding="utf-8") as f:
                    raw = json.load(f)
            except (OSError, ValueError) as exc:
                last_rejection = f"{record_path}: {type(exc).__name__}"
                continue
            if (err := _record_matches_link(raw, link, dist_name)) is not None:
                last_rejection = f"{record_path}: {err}"
                continue
            return (
                {
                    **raw,
                    "depends": list(raw.get("depends") or []),
                    "md5": (raw.get("md5") or "").strip(),
                },
                None,
            )
        if retry < num_retries:
            logger.debug(
                "Failed to load valid repodata_record.json for %s (%s). "
                "Retrying in 0.1 seconds (%d/%d)",
                dist_name,
                last_rejection or "not found",
                retry,
                num_retries,
            )
            time.sleep(0.1)
    logger.warning(
        "Failed to find valid repodata_record.json for %s (%s). Giving up.",
        dist_name,
        last_rejection or "not found",
    )
    return None, last_rejection


def _get_pkgs_dirs(
    *,
    conda: PathLike,
    platform: str,
    method: Literal["config", "info"] | None = None,
) -> list[pathlib.Path]:
    """Extract the package cache directories from the conda configuration."""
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


def _dist_name_from_link(link_action: Mapping[str, Any]) -> str:
    if dist_name := _nonempty_str(link_action, "dist_name"):
        return dist_name
    if "fn" in link_action:
        fn = str(link_action["fn"])
        if stem := _archive_stem(fn):
            return stem
        raise ValueError(f"Unknown filename format: {fn}")
    raise ValueError(f"Unable to extract the dist_name from {link_action}.")


def _reconstruct_fetch_actions(
    conda: PathLike,
    platform: str,
    dry_run_install: DryRunInstall | dict[str, dict[str, list[Any]]],
) -> DryRunInstall | dict[str, dict[str, list[Any]]]:
    """
    Conda and mamba omit FETCH actions for distributions already cached in
    pkgs_dirs, emitting only LINK actions. Synthesize FETCH directly from rich
    libmamba LINK records when complete metadata is already present, and fall
    back to reading and validating repodata_record.json from pkgs_dirs for
    sparse conda / mamba 1.x LINK records.
    """
    actions = dry_run_install["actions"]
    if "LINK" not in actions:
        actions["LINK"] = []
    if "FETCH" not in actions:
        actions["FETCH"] = []

    link_actions = {p["name"]: p for p in actions["LINK"]}
    fetch_actions = {p["name"]: p for p in actions["FETCH"]}
    link_only_names = [
        name
        for name in link_actions
        if name not in fetch_actions and not name.startswith("__")
    ]

    pkgs_dirs: list[pathlib.Path] | None = None
    for link_pkg_name in link_only_names:
        link_action = link_actions[link_pkg_name]
        if synthesized := _link_action_as_fetch(link_action):
            actions["FETCH"].append(synthesized)
            continue
        dist_name = _dist_name_from_link(link_action)
        if pkgs_dirs is None:
            pkgs_dirs = _get_pkgs_dirs(conda=conda, platform=platform)
        repodata, rejection = _read_repodata_record(pkgs_dirs, dist_name, link_action)
        if repodata is None:
            if rejection is not None:
                raise CondaLockError(
                    f"Cached repodata_record.json for '{dist_name}' in pkgs_dirs "
                    f"{pkgs_dirs} is invalid or does not match solver LINK: {rejection}"
                )
            raise FileNotFoundError(
                f"Distribution '{dist_name}' not found in pkgs_dirs {pkgs_dirs}"
            )
        actions["FETCH"].append(repodata)
    return dry_run_install


@cache
def _has_bundled_conda(path: pathlib.Path) -> bool:
    try:
        return determine_conda_version(path) != Version("0.0.0")
    except (ValueError, UnicodeDecodeError):
        return False


def _accepts_no_default_packages(conda: PathLike) -> bool:
    """Whether ``create`` accepts ``--no-default-packages``."""
    executable = describe_executable(conda)
    if executable.flavor in ("conda", "conda_standalone"):
        return True
    if (
        executable.flavor == "mamba"
        and executable.version is not None
        and executable.version.major < 2
    ):
        return _has_bundled_conda(executable.path)
    return False


def solve_specs_for_arch(
    conda: PathLike,
    channels: Sequence[Channel],
    specs: list[str],
    platform: str,
) -> DryRunInstall | dict[str, dict[str, list[Any]]]:
    """
    Solve conda specifications for the given platform

    Parameters
    ----------
    conda :
        Path to conda, mamba, or micromamba
    channels :
        Channels to query
    specs :
        Conda package specifications
    platform :
        Target platform

    """
    args: MutableSequence[str] = [
        str(conda),
        "create",
        "--prefix",
        os.path.join(conda_pkgs_dir(), "prefix"),
        "--dry-run",
        "--json",
    ]
    if _accepts_no_default_packages(conda):
        args.append("--no-default-packages")
    args.extend(_get_conda_flags(channels=channels, platform=platform))
    args.extend(specs)
    logger.info("%s using specs %s", platform, specs)
    logger.debug(f"Running command {shlex.join(args)}")
    proc = subprocess.run(  # noqa: UP022  # Poetry monkeypatch breaks capture_output
        [str(arg) for arg in args],
        env=conda_env_override(platform),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf8",
    )

    def print_proc(proc: "subprocess.CompletedProcess[str]") -> None:
        print(f"    Command: {proc.args}", file=sys.stderr)
        if proc.stdout:
            print(f"    STDOUT:\n{proc.stdout}", file=sys.stderr)
        if proc.stderr:
            print(f"    STDERR:\n{proc.stderr}", file=sys.stderr)

    try:
        proc.check_returncode()
    except subprocess.CalledProcessError:
        message = _extract_solver_error(proc)
        print(
            f"Could not lock the environment for platform {platform}", file=sys.stderr
        )
        if message:
            print(message, file=sys.stderr)
        print_proc(proc)

        raise

    try:
        dryrun_install: DryRunInstall = json.loads(extract_json_object(proc.stdout))
        return _reconstruct_fetch_actions(conda, platform, dryrun_install)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse json: '{proc.stdout}'") from e


def _get_installed_conda_packages(
    conda: PathLike,
    platform: str,
    prefix: str,
) -> dict[str, LinkAction]:
    """
    Get the installed conda packages for the given prefix.

    Try to get installed packages, first with --no-pip flag, then without if that fails.
    The --no-pip flag was added in Conda v2.1.0 (2013), but for mamba/micromamba only in
    v2.0.7 (March 2025).
    """
    try:
        output = subprocess.check_output(
            [str(conda), "list", "--no-pip", "-p", prefix, "--json"],
            env=conda_env_override(platform),
            stderr=subprocess.STDOUT,
        )
    except subprocess.CalledProcessError as e:
        err_output = (
            e.output.decode("utf-8") if isinstance(e.output, bytes) else e.output
        )
        if "The following argument was not expected: --no-pip" in err_output:
            logger.warning(
                f"The '--no-pip' flag is not supported by {conda}. Please consider upgrading."
            )
            # Retry without --no-pip
            output = subprocess.check_output(
                [str(conda), "list", "-p", prefix, "--json"],
                env=conda_env_override(platform),
                stderr=subprocess.STDOUT,
            )
        else:
            # Re-raise if it's a different error.
            raise
    output_json = json.loads(output.decode("utf-8"))
    if isinstance(output_json, MutableMapping) and "packages" in output_json:
        output_json = output_json["packages"]
    installed: dict[str, LinkAction] = {entry["name"]: entry for entry in output_json}
    return installed


def _unlinked_only_names(
    dryrun_install: DryRunInstall | Mapping[str, Any],
) -> set[str]:
    actions = dryrun_install.get("actions") or {}
    linked = {entry["name"] for entry in (actions.get("LINK") or [])}
    unlinked = {entry["name"] for entry in (actions.get("UNLINK") or [])}
    return unlinked - linked


def _require_any_version(spec_str: str) -> str:
    """Replace an open ``*`` version wildcard with ``<0|>=0`` so libmamba 2
    does not prune an explicit ``--update`` target when another updated package
    drops its dependency on it."""
    ms = MatchSpec(spec_str)  # pyright: ignore[reportArgumentType]
    ver = ms.get_raw_value("version")
    if ver is None or str(ver) == "*":
        ms = MatchSpec(ms, version="<0|>=0")  # pyright: ignore[reportArgumentType]
        return str(ms) if ms.get_raw_value("channel") else ms.conda_build_form()
    return spec_str


def _locked_dependency_closure(
    roots: Iterable[str],
    locked: Mapping[str, LockedDependency],
    installed: Mapping[str, Any],
    linked: Mapping[str, Mapping[str, Any]] | None = None,
    fetched: Mapping[str, Mapping[str, Any]] | None = None,
) -> set[str]:
    linked_map = linked or {}
    fetched_map = fetched or {}
    closure: set[str] = set()
    pending = [name for name in roots if name in installed or name in linked_map]
    while pending:
        name = pending.pop()
        if name in closure:
            continue
        closure.add(name)
        record = (
            linked_map[name]
            if name in linked_map and "depends" in linked_map[name]
            else fetched_map.get(name)
        )
        if record is not None and "depends" in record:
            children: Iterable[str] = (
                MatchSpec(spec).name for spec in (record["depends"] or [])
            )
        elif (dep := locked.get(name)) is not None:
            children = dep.dependencies
        else:
            children = ()
        for child in children:
            if (child in installed or child in linked_map) and child not in closure:
                pending.append(child)
    return closure


def _held_installed_pin(name: str, entry: Mapping[str, Any]) -> str:
    build = entry.get("build") or entry.get("build_string") or ""
    return f"{name} =={entry['version']} {build}".strip()


def _same_artifacts(
    left: Mapping[str, Mapping[str, Any] | None],
    right: Mapping[str, Mapping[str, Any] | None],
) -> bool:
    """Compare two LINK maps by artifact identity rather than full dicts, since
    libmamba 2.0-2.5 can reorder an entry's ``depends`` list across runs."""

    def _identity(entry: Mapping[str, Any] | None) -> tuple[Any, ...] | None:
        if entry is None:
            return None
        return (
            entry.get("version"),
            entry.get("build") or entry.get("build_string"),
            entry.get("channel"),
            entry.get("url"),
        )

    return {n: _identity(e) for n, e in left.items()} == {
        n: _identity(e) for n, e in right.items()
    }


def _keep_compatible_pruned_specs(
    dryrun_install: DryRunInstall,
    args: Sequence[str],
    prefix: str,
    platform: str,
    installed: Mapping[str, LinkAction],
    locked: Mapping[str, LockedDependency],
    spec_for_name: Mapping[str, str],
    target_names: Sequence[str],
) -> tuple[DryRunInstall, dict[str, LinkAction], set[str]]:
    """Re-check requested packages that libmamba 2 pruned when an updated
    package dropped its dependency on them.

    Pruned explicit ``--update`` targets are first tried with open ``*``
    wildcards replaced by ``<0|>=0`` so they remain eligible for upgrade (with
    previously selected artifacts and untouched installed packages pinned to
    their exact version and build on libmamba 2), then fall back to being held
    at their locked version and build like non-target pruned specs if the
    upgrade plan alters other installed packages.
    """
    updated = {entry["name"]: entry for entry in dryrun_install["actions"]["LINK"]}
    removed = _unlinked_only_names(dryrun_install)
    missing = removed.intersection(spec_for_name)
    if not missing:
        return dryrun_install, updated, removed

    pruned_targets = missing.intersection(target_names)
    preserved = _locked_dependency_closure(missing, locked, installed)
    pinned_for_retry: pathlib.Path | None = None
    previous_pinned: bytes | None = None
    if pruned_targets and (is_micromamba(args[0]) or is_mamba(args[0])):
        conda_meta = pathlib.Path(prefix) / "conda-meta"
        candidate_pin = conda_meta / "pinned"
        frozen: dict[str, Mapping[str, Any]] = {
            name: installed[name]
            for name in set(installed) - set(updated) - pruned_targets
        }
        frozen.update(
            {
                name: entry
                for name, entry in updated.items()
                if not name.startswith("__")
            }
        )
        if frozen and conda_meta.is_dir():
            if candidate_pin.exists():
                previous_pinned = candidate_pin.read_bytes()
            candidate_pin.write_text(
                "".join(
                    f"{_held_installed_pin(name, frozen[name])}\n"
                    for name in sorted(frozen)
                ),
                encoding="utf-8",
            )
            pinned_for_retry = candidate_pin

    try:
        for upgrade_targets in [True, False] if pruned_targets else [False]:
            opened = pruned_targets if upgrade_targets else set()
            retry_targets = [
                _require_any_version(spec_for_name[name])
                if name in opened
                else spec_for_name[name]
                for name in target_names
                if upgrade_targets or name not in pruned_targets
            ]
            held_pins = [
                _held_installed_pin(name, installed[name])
                for name in sorted(missing - opened)
            ]
            cmd = [
                str(arg)
                for arg in [
                    *args,
                    "-p",
                    prefix,
                    "--json",
                    "--dry-run",
                    *retry_targets,
                    *held_pins,
                ]
            ]
            logger.debug(f"Running command {shlex.join(cmd)}")
            proc = subprocess.run(  # noqa: UP022  # Poetry monkeypatch breaks capture_output
                cmd,
                env=conda_env_override(platform),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf8",
            )
            if proc.returncode != 0:
                continue
            plan = json.loads(extract_json_object(proc.stdout))
            if not plan.get("success", True):
                continue
            linked = {
                entry["name"]: entry
                for entry in ((plan.get("actions") or {}).get("LINK") or [])
            }
            still_removed = _unlinked_only_names(plan)
            if not opened:
                if (
                    _same_artifacts(linked, updated)
                    and still_removed == removed - preserved
                ):
                    return dryrun_install, updated, still_removed
                continue
            fetched = {
                entry["name"]: entry
                for entry in ((plan.get("actions") or {}).get("FETCH") or [])
            }
            extra_linked = set(linked) - set(updated)
            retry_preserved = _locked_dependency_closure(
                missing, locked, installed, linked=linked, fetched=fetched
            )
            if (
                _same_artifacts({name: linked.get(name) for name in updated}, updated)
                and extra_linked.intersection(installed) <= pruned_targets
                and removed - (preserved | retry_preserved)
                <= still_removed
                <= removed - missing
            ):
                plan.setdefault("actions", {"LINK": [], "FETCH": []})
                plan["actions"].setdefault("LINK", [])
                plan["actions"].setdefault("FETCH", [])
                return plan, linked, still_removed
    finally:
        if pinned_for_retry is not None:
            if previous_pinned is None:
                pinned_for_retry.unlink(missing_ok=True)
            else:
                pinned_for_retry.write_bytes(previous_pinned)
    return dryrun_install, updated, removed


def update_specs_for_arch(
    conda: PathLike,
    specs: list[str],
    locked: dict[str, LockedDependency],
    update: list[str],
    platform: str,
    channels: Sequence[Channel],
) -> DryRunInstall | dict[str, dict[str, list[Any]]]:
    """
    Update a previous solution for the given platform

    Parameters
    ----------
    conda :
        Path to conda, mamba, or micromamba
    specs :
        Conda package specifications
    locked :
        Previous solution for the given platform (conda packages only)
    update :
        Named of packages to update to the latest version compatible with specs
    platform :
        Target platform
    channels :
        Channels to query

    """

    with fake_conda_environment(
        locked.values(), platform=platform, specs=specs
    ) as prefix:
        installed = _get_installed_conda_packages(conda, platform, prefix)
        spec_for_name = {MatchSpec(v).name: v for v in specs}
        target_names = sorted(set(installed).intersection(update))
        to_update = [spec_for_name[name] for name in target_names]
        dryrun_install: DryRunInstall
        if to_update:
            # NB: [micro]mamba and mainline conda have different semantics for `install` and `update`
            # - conda:
            #   * update -> apply all nonmajor updates unconditionally (unless pinned)
            #   * install -> install or update target to latest version compatible with constraint
            # - micromamba:
            #   * update -> update target to latest version compatible with constraint
            #   * install -> update target if current version incompatible with constraint, otherwise _do nothing_
            # - mamba:
            #   * update -> apply all nonmajor updates unconditionally (unless pinned)
            #   * install -> update target if current version incompatible with constraint, otherwise _do nothing_
            # Our `update` should always update the target to the latest version compatible with the constraint,
            # while updating as few other packages as possible. With mamba this can only be done with pinning.
            if is_mamba(conda):
                # pin non-updated packages to prevent _any_ movement
                pinned_filename = pathlib.Path(prefix) / "conda-meta" / "pinned"
                assert not pinned_filename.exists()
                with open(pinned_filename, "w") as pinned:
                    for name in set(installed.keys()).difference(update):
                        pinned.write(f"{name} =={installed[name]['version']}\n")
                args = [
                    str(conda),
                    "update",
                    *_get_conda_flags(channels=channels, platform=platform),
                ]
                print(
                    "Warning: mamba cannot update single packages without resorting to pinning. "
                    "If the update fails to solve, try with conda or micromamba instead.",
                    file=sys.stderr,
                )
            else:
                args = [
                    str(conda),
                    "update" if is_micromamba(conda) else "install",
                    *_get_conda_flags(channels=channels, platform=platform),
                ]
            cmd = [
                str(arg)
                for arg in [*args, "-p", prefix, "--json", "--dry-run", *to_update]
            ]
            logger.debug(f"Running command {shlex.join(cmd)}")
            proc = subprocess.run(  # noqa: UP022  # Poetry monkeypatch breaks capture_output
                cmd,
                env=conda_env_override(platform),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf8",
            )

            try:
                proc.check_returncode()
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(
                    f"Could not lock the environment for platform {platform}: "
                    f"{_extract_solver_error(proc)}"
                ) from exc

            dryrun_install = json.loads(extract_json_object(proc.stdout))
            if "actions" not in dryrun_install:
                dryrun_install["actions"] = {"LINK": [], "FETCH": []}
            if "LINK" not in dryrun_install["actions"]:
                dryrun_install["actions"]["LINK"] = []
            if "FETCH" not in dryrun_install["actions"]:
                dryrun_install["actions"]["FETCH"] = []
            dryrun_install, updated, removed = _keep_compatible_pruned_specs(
                dryrun_install=dryrun_install,
                args=args,
                prefix=prefix,
                platform=platform,
                installed=installed,
                locked=locked,
                spec_for_name=spec_for_name,
                target_names=target_names,
            )
        else:
            dryrun_install = {"actions": {"LINK": [], "FETCH": []}}
            updated = {}
            removed = set()

        removed_names = [name for name in sorted(removed) if name in spec_for_name]
        if removed_names:
            removed_specs = [spec_for_name[name] for name in removed_names]
            extra_targets = [name for name in removed_names if name not in target_names]
            hint = (
                f" (try adding {' '.join(f'--update {name}' for name in extra_targets)})"
                if extra_targets
                else ""
            )
            raise RuntimeError(
                f"Could not lock the environment for platform {platform}: "
                f"updating {to_update} removed requested package(s) "
                f"{removed_specs}{hint}"
            )
        for package in [
            name for name in installed if name not in updated and name not in removed
        ]:
            # This is the case where the package is unchanged.
            # First create a FETCH action based on the original lockfile entry.
            original_lockfile_entry = locked[package]
            original_fetch_action = original_lockfile_entry.to_fetch_action()
            dryrun_install["actions"]["FETCH"].append(original_fetch_action)

            # Then create a LINK action to indicate that the package is installed.
            installed_link_action = installed[package]
            dryrun_install["actions"]["LINK"].append(installed_link_action)

        reconstructed = _reconstruct_fetch_actions(conda, platform, dryrun_install)
        return reconstructed


@contextmanager
def fake_conda_environment(
    locked: Iterable[LockedDependency],
    platform: str,
    specs: Sequence[str] = (),
) -> Generator[str]:
    """
    Create a fake conda prefix containing metadata corresponding to the provided dependencies

    Parameters
    ----------
    locked :
        Previous solution
    platform :
        Target platform
    specs :
        Direct package specifications requested for this environment

    """
    with temporary_directory(prefix="conda-lock-fake-env-") as prefix:
        conda_meta = pathlib.Path(prefix) / "conda-meta"
        conda_meta.mkdir()
        history = conda_meta / "history"
        if specs:
            direct_names = [MatchSpec(spec).name for spec in specs]
            history.write_text(
                "==> 2000-01-01 00:00:00 <==\n"
                "# cmd: conda create\n"
                f"# update specs: {json.dumps(direct_names)}\n",
                encoding="utf-8",
            )
        else:
            history.touch()
        for dep in (
            dep for dep in locked if dep.manager == "conda" and dep.platform == platform
        ):
            url = urlsplit(dep.url)
            path = pathlib.PurePosixPath(url.path)
            channel = urlunsplit(
                (url.scheme, url.hostname, str(path.parent), None, None)
            )
            fn = unquote(path.name)
            truncated_path = pathlib.PurePosixPath(fn)
            while truncated_path.suffix in {".tar", ".bz2", ".gz", ".conda"}:
                truncated_path = truncated_path.with_suffix("")
            build = truncated_path.name.split("-")[-1]
            try:
                build_number = int(build.split("_")[-1])
            except ValueError:
                build_number = 0
            entry = {
                "name": dep.name,
                "channel": channel,
                "url": dep.url,
                "md5": dep.hash.md5,
                "build": build,
                "build_number": build_number,
                "version": dep.version,
                "subdir": path.parent.name,
                "fn": fn,
                "depends": [f"{k} {v}".strip() for k, v in dep.dependencies.items()],
            }
            # mamba requires these to be stringlike so null are not allowed here
            if dep.hash.sha256 is not None:
                entry["sha256"] = dep.hash.sha256

            with open(conda_meta / (truncated_path.name + ".json"), "w") as f:
                json.dump(entry, f, indent=2)
            make_fake_python_binary(prefix)
        yield prefix


def make_fake_python_binary(prefix: str) -> None:
    """Create a fake python binary in the given prefix.

    Our fake Conda environment contains metadata indicating that `python`
    is installed in the prefix, however no packages are installed.

    This is intended to prevent failure of `PrefixData.load_site_packages`
    which was introduced in libmamba v2. That function invokes the command
    `python -q -m pip inspect --local` to check for installed pip packages,
    where the `python` binary is the one in the conda prefix. Our fake
    prefix only contains the package metadata records, not the actual
    packages or binaries. At this stage for conda-lock, we are only
    interested in the conda packages, so we spoof the `python` binary
    to return an empty stdout so that things proceed without error.
    """
    # Write the fake Python script to a file
    fake_python_script = pathlib.Path(prefix) / "fake_python_script.py"
    fake_python_script.write_text(
        dedent(
            """\
            import sys
            import shlex

            cmd = shlex.join(sys.argv)

            stderr_message = f'''\
            This is a fake python binary generated by conda-lock.

            It prevents libmamba from failing when it tries to check for installed \
            pip packages.

            For more details, see the docstring for `make_fake_python_binary`.

            This was called as:
                {cmd}
            '''

            print(stderr_message, file=sys.stderr, flush=True, end='')

            if "-m pip" in cmd:
                # Simulate an empty `pip inspect` output
                print('{}', flush=True)
            else:
                raise RuntimeError("Expected to invoke pip module with `-m pip`.")
            """
        )
    )

    if sys.platform == "win32":
        # On Windows, copy sys.executable to prefix/Scripts/python.exe
        fake_python_binary = pathlib.Path(prefix) / "Scripts" / "python.exe"
        fake_python_binary.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sys.executable, fake_python_binary)

        # Adjust the environment to ensure our fake script is executed
        # Create a wrapper batch file that sets PYTHONPATH
        wrapper_batch = pathlib.Path(prefix) / "Scripts" / "python.bat"
        wrapper_batch_content = dedent(f"""\
            @echo off
            set PYTHONPATH={prefix};%PYTHONPATH%
            "{fake_python_binary}" %*
        """)
        wrapper_batch.write_text(wrapper_batch_content)
    else:
        # On Unix-like systems, create a shell script that calls the script
        fake_python_binary = pathlib.Path(prefix) / "bin" / "python"
        fake_python_binary.parent.mkdir(parents=True, exist_ok=True)
        shell_script_content = dedent(f"""\
            #!/usr/bin/env sh
            "{sys.executable}" "{fake_python_script}" "$@"
        """)
        fake_python_binary.write_text(shell_script_content)
        fake_python_binary.chmod(0o755)
