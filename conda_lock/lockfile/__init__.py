import pathlib

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from textwrap import dedent

import yaml

from conda_lock.lockfile.v1.models import Lockfile as LockfileV1
from conda_lock.lockfile.v2prelim.models import (
    LockedDependency,
    Lockfile,
    MetadataOption,
    lockfile_v1_to_v2,
)
from conda_lock.lookup import conda_name_to_pypi_name
from conda_lock.models.lock_spec import Dependency


class MissingLockfileVersion(ValueError):
    pass


class UnknownLockfileVersion(ValueError):
    pass


def _seperator_munge_get(
    d: Mapping[str, list[LockedDependency] | LockedDependency], key: str
) -> list[LockedDependency] | LockedDependency:
    # since separators are not consistent across managers (or even within) we need to do some double attempts here
    try:
        return d[key]
    except KeyError:
        try:
            return d[key.replace("-", "_")]
        except KeyError:
            return d[key.replace("_", "-")]


def _truncate_main_category(
    planned: Mapping[str, list[LockedDependency] | LockedDependency],
) -> None:
    """
    Given the package dependencies with their respective categories
    for any package that is in the main category, remove all other associated categories
    """
    # Packages in the main category are always installed
    # so other categories are not necessary
    for targets in planned.values():
        if not isinstance(targets, list):
            targets = [targets]
        for target in targets:
            if "main" in target.categories:
                target.categories = {"main"}


def apply_categories(
    *,
    requested: dict[str, Dependency],
    planned: Mapping[str, list[LockedDependency] | LockedDependency],
    categories: Sequence[str] = ("main", "dev"),
    convert_to_pip_names: bool = False,
    mapping_url: str,
) -> None:
    """map each package onto the root request the with the highest-priority category"""

    # requested is a dictionary of packages that were requested (keys are the package
    # names requested). These can either be pip package names or conda package names
    # if pip package names, convert_to_pip_names will be True
    #
    # planned is the set of packages that are planned to be installed. The key is
    # again the name of the package. The names of the packages in planned and
    # requested are consistent (ie: all "pip" names or all "conda" names)
    #
    # convert_to_pip_names indicates that the names in requested and planned are
    # pip names and that, if a conda name is encountered, it should be converted to
    # a pip name

    # walk dependency tree to assemble all transitive dependencies by request
    dependents: dict[str, set[str]] = {}
    by_category = defaultdict(list)

    def extract_planned_items(
        planned_items: list[LockedDependency] | LockedDependency,
    ) -> list[LockedDependency]:
        if not isinstance(planned_items, list):
            return [planned_items]

        return [
            item
            for item in planned_items
            if dep_name(manager=item.manager, dep=item.name, mapping_url=mapping_url)
            not in deps
        ]

    def dep_name(*, manager: str, dep: str, mapping_url: str) -> str:
        # If we operate on lists of pip names and this is a conda dependency, we
        # convert the name to a pip name.
        if convert_to_pip_names and manager == "conda":
            return conda_name_to_pypi_name(dep, mapping_url=mapping_url)
        return dep

    for name, request in requested.items():
        todo: list[str] = list()
        deps: set[str] = set()
        item = name

        # Loop around all the transitive dependencies of name
        while True:
            # Get all the LockedDependency that correspond to this requested item.
            # Note that there may be multiple of them because, if, for example,
            # the user requests `dask` as a pip package, it may map to `dask` and
            # `dask-core` as packages that are planned to be installed.
            planned_items = extract_planned_items(_seperator_munge_get(planned, item))

            if item != name:
                # Add item to deps *after* extracting dependencies otherwise we do not
                # properly mark all transitive dependencies as part of the same
                # category.
                deps.add(item)

            for planned_item in planned_items:
                todo.extend(
                    dep_name(
                        manager=planned_item.manager, dep=dep, mapping_url=mapping_url
                    )
                    for dep in planned_item.dependencies
                    # exclude virtual packages
                    if not (dep in deps or dep.startswith("__"))
                )
            if todo:
                item = todo.pop(0)
            else:
                break

        dependents[name] = deps

        by_category[request.category].append(request.name)

    # now, map each package to every root request that requires it
    categories = [*categories, *(k for k in by_category if k not in categories)]
    root_requests: defaultdict[str, list[str]] = defaultdict(list)
    for category in categories:
        for root in by_category.get(category, []):
            for transitive_dep in dependents[root]:
                root_requests[transitive_dep].append(root)
    # include root requests themselves
    for name in requested:
        root_requests[name].append(name)

    for dep, roots in root_requests.items():
        # try a conda target first
        targets = _seperator_munge_get(planned, dep)
        if not isinstance(targets, list):
            targets = [targets]

        for root in roots:
            source = requested[root]
            for target in targets:
                target.categories.add(source.category)

    # For any dep that is part of the 'main' category
    # we should remove all other categories
    _truncate_main_category(planned)


def parse_conda_lock_file(path: pathlib.Path) -> Lockfile:
    if not path.exists():
        raise FileNotFoundError(f"{path} not found")

    with path.open() as f:
        content = yaml.safe_load(f)
    version = content.pop("version", None)
    if version == 1:
        lockfile = lockfile_v1_to_v2(LockfileV1.model_validate(content))
    elif version == 2:
        lockfile = Lockfile.model_validate(content)
    elif version is None:
        raise MissingLockfileVersion(f"{path} is missing a version")
    else:
        raise UnknownLockfileVersion(f"{path} has unknown version {version}")
    lockfile.toposort_inplace()
    return lockfile


def write_conda_lock_file(
    content: Lockfile,
    path: pathlib.Path,
    metadata_choices: Collection[MetadataOption] | None,
    include_help_text: bool = True,
    solver: str | None = None,
) -> None:
    """Write the lockfile.

    solver names the executable of the most recent solve and its version. It
    is written to the leading comment if the metadata choices include it.
    """
    content.alphasort_inplace()
    content.filter_virtual_packages_inplace()
    with path.open("w") as f:
        if include_help_text:
            categories: set[str] = {
                category for p in content.package for category in p.categories
            }

            def write_section(text: str) -> None:
                lines = dedent(text).split("\n")
                for idx, line in enumerate(lines):
                    if (idx == 0 or idx == len(lines) - 1) and len(line) == 0:
                        continue
                    print(("# " + line).rstrip(), file=f)

            # In the order of the options: the choices usually arrive as a set.
            metadata_flags = " ".join(
                f"--md {md.value}"
                for md in MetadataOption
                if md in (metadata_choices or ())
            )

            chosen = set(metadata_choices or ())
            generator = "conda-lock"
            if MetadataOption.CondaLockVersion in chosen:
                from conda_lock import __version__

                generator += f" {__version__}"
            write_section(
                f"This lock file was generated by {generator} (https://github.com/conda/conda-lock). DO NOT EDIT!"
            )
            if MetadataOption.Solver in chosen and solver is not None:
                write_section(f"The most recent solve used {solver}.")
            write_section(
                f"""

                A "lock file" contains a concrete list of package versions (with checksums) to be installed. Unlike
                e.g. `conda env create`, the resulting environment will not change as new package versions become
                available, unless you explicitly update the lock file.

                Install this environment as "YOURENV" with:
                    conda-lock install -n YOURENV {path.name}
                """
            )
            if "dev" in categories:
                write_section(
                    f"""
                    This lock contains optional development dependencies. Include them in the installed environment with:
                        conda-lock install --dev-dependencies -n YOURENV {path.name}
                    """
                )
            extras = sorted(categories.difference({"main", "dev"}))
            if extras:
                write_section(
                    f"""
                    This lock contains optional dependency categories {", ".join(extras)}. Include them in the installed environment with:
                        conda-lock install {" ".join("-e " + extra for extra in extras)} -n YOURENV {path.name}
                    """
                )
            write_section(
                f"""
                To update a single package to the latest version compatible with the version constraints in the source:
                    conda-lock lock {metadata_flags} --lockfile {path.name} --update PACKAGE
                To re-solve the entire environment, e.g. after changing a version constraint in the source file:
                    conda-lock {metadata_flags + " " if metadata_flags else ""}{" ".join("-f " + path for path in content.metadata.sources)} --lockfile {path.name}
                """
            )
        output = content.to_v1().dict_for_output()
        yaml.dump(output, stream=f, sort_keys=False)
