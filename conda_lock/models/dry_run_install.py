from typing import TypedDict


class FetchAction(TypedDict):
    """
    FETCH actions include all the entries from the corresponding package's
    repodata.json
    """

    channel: str
    constrains: list[str] | None
    depends: list[str] | None
    fn: str
    md5: str
    sha256: str | None
    name: str
    subdir: str
    timestamp: int
    url: str
    version: str


class _LinkIdentity(TypedDict):
    name: str
    version: str


class LinkAction(_LinkIdentity, total=False):
    """
    LINK actions are sparse conda-meta summaries under conda / mamba 1.x, or
    full repodata records under mamba 2.x / micromamba.
    """

    base_url: str
    build: str
    build_number: int
    build_string: str
    channel: str
    constrains: list[str] | None
    depends: list[str] | None
    dist_name: str
    fn: str
    md5: str | None
    platform: str
    sha256: str | None
    subdir: str
    timestamp: int
    url: str


class _RequiredInstallActions(TypedDict):
    LINK: list[LinkAction]
    FETCH: list[FetchAction]


class InstallActions(_RequiredInstallActions, total=False):
    UNLINK: list[LinkAction]


class DryRunInstall(TypedDict):
    actions: InstallActions
