import datetime
import enum
import hashlib
import json
import logging
import pathlib

from collections import namedtuple
from collections.abc import Set
from typing import (
    TYPE_CHECKING,
    Any,
)


if TYPE_CHECKING:
    from hashlib import _Hash

from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import SplitResult, unquote, urlsplit, urlunsplit

from pydantic import Field, ValidationInfo, field_validator

from conda_lock.common import ordered_union, relative_path
from conda_lock.models import StrictModel
from conda_lock.models.channel import Channel
from conda_lock.models.dry_run_install import FetchAction


logger = logging.getLogger(__name__)

SCHEMA_DIALECT = "http://json-schema.org/draft-07/schema#"
SCHEMA_VERSION_TYPE = Literal[1]  # match value below
SCHEMA_VERSION: SCHEMA_VERSION_TYPE = 1
SCHEMA_FILENAME = f"conda-lock-v{SCHEMA_VERSION}.schema.json"
SCHEMA_URL = f"https://schemas.conda.org/{SCHEMA_FILENAME}"


class DependencySource(StrictModel):
    type: Literal["url"]
    url: str


LockKey = namedtuple("LockKey", ["manager", "name", "platform"])


class HashModel(StrictModel):
    md5: str | None = None
    sha256: str | None = None


class BaseLockedDependency(StrictModel):
    name: str
    version: str
    manager: Literal["conda", "pip"]
    platform: str
    dependencies: dict[str, str] = {}
    url: str
    hash: HashModel
    source: DependencySource | None = None
    build: str | None = None

    def key(self) -> LockKey:
        return LockKey(self.manager, self.name, self.platform)

    @field_validator("hash")
    @classmethod
    def validate_hash(cls, v: HashModel, info: ValidationInfo) -> HashModel:
        if (info.data["manager"] == "conda") and (v.md5 is None):
            raise ValueError("conda package hashes must use MD5")
        return v

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        if not v:
            raise ValueError("URL cannot be empty")
        return v

    def to_fetch_action(self) -> FetchAction:
        """
        Build a FETCH action from this LockedDependency.

        This method is used to create a representation of a conda package
        that can be used by the installer.

        This is particularly useful during a lockfile update (`--update`).
        For packages that are not being updated, conda-lock determines their
        details by inspecting the state of the solver's fake environment
        (e.g., via `conda list --json`). However, this inspection does not
        reveal the original package's file extension (`.conda` vs. `.tar.bz2`),
        as that information is not stored in the installed package metadata.

        By using this method on an existing `LockedDependency` from the old
        lockfile, we can use the stored `url` to accurately preserve the
        original filename and extension.
        """
        if self.manager != "conda":
            raise ValueError("Only conda packages can be converted to FETCH actions")
        if self.hash.md5 is None:
            raise RuntimeError(
                "Conda packages are already validated to have an MD5 hash"
            )
        # Parse the stored URL, e.g.
        # https://user:pass@conda.anaconda.org/conda-forge/noarch/epoch-package-1%212.0-0.conda
        parts = urlsplit(self.url)
        path = PurePosixPath(parts.path)

        # platform directory is the parent of the filename
        parsed_platform = path.parent.name  # e.g. "noarch"
        # Note that self.platform is the concrete target platform.
        # Noarch packages can be installed on any platform, so such
        # a mismatch is no contradiction.
        if self.platform != parsed_platform and parsed_platform != "noarch":
            raise ValueError(
                f"Platform mismatch for package {self.name} {self.version}. "
                f"Expected '{self.platform}' but URL '{self.url}' contains '{parsed_platform}'."
            )
        filename_with_extension = unquote(
            path.name
        )  # e.g. "epoch-package-1!2.0-0.conda"

        # base_url is everything up to the platform directory
        base_url_path = str(path.parent.parent)  # e.g. "/conda-forge"
        base_url_parts = SplitResult(
            scheme=parts.scheme,  # e.g. "https"
            netloc=parts.netloc,  # e.g. "user:pass@conda.anaconda.org"
            path=base_url_path,  # e.g. "/conda-forge"
            query="",
            fragment="",
        )
        base_url = urlunsplit(
            base_url_parts
        )  # e.g. "https://user:pass@conda.anaconda.org/conda-forge"

        channel_url = f"{base_url}/{parsed_platform}"  # e.g. "https://user:pass@conda.anaconda.org/conda-forge/noarch"

        build = (
            filename_with_extension.removesuffix(".tar.bz2")
            .removesuffix(".conda")
            .rsplit("-", 1)[-1]
        )
        try:
            build_number = int(build.rsplit("_", 1)[-1])
        except ValueError:
            build_number = 0
        fetch_action = FetchAction(
            name=self.name,
            version=self.version,
            channel=channel_url,
            url=self.url,
            fn=filename_with_extension,
            md5=self.hash.md5,
            sha256=self.hash.sha256,
            depends=[f"{k} {v}".strip() for k, v in self.dependencies.items()],
            constrains=[],
            subdir=parsed_platform,
            timestamp=0,
            build_number=build_number,
        )
        return fetch_action


class LockedDependency(BaseLockedDependency):
    category: str = "main"
    optional: bool


class MetadataOption(enum.Enum):
    TimeStamp = "timestamp"
    GitSha = "git_sha"
    GitUserName = "git_user_name"
    GitUserEmail = "git_user_email"
    InputMd5 = "input_md5"
    InputSha = "input_sha"
    # These two are written to the comment at the top of the lockfile.
    CondaLockVersion = "conda_lock_version"
    Solver = "solver"


class TimeMeta(StrictModel):
    """Stores information about when the lockfile was generated."""

    created_at: str = Field(..., description="Time stamp of lock-file creation time")

    @classmethod
    def create(cls) -> "TimeMeta":
        return cls(
            created_at=datetime.datetime.now(datetime.UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        )


class GitMeta(StrictModel):
    """
    Stores information about the git repo the lockfile is being generated in (if applicable) and
    the git user generating the file.
    """

    git_user_name: str | None = Field(
        default=None, description="Git user.name field of global config"
    )
    git_user_email: str | None = Field(
        default=None, description="Git user.email field of global config"
    )
    git_sha: str | None = Field(
        default=None,
        description=(
            "sha256 hash of the most recent git commit that modified one of the input files for "
            + "this lockfile"
        ),
    )

    @classmethod
    def create(
        cls,
        metadata_choices: Set[MetadataOption],
        src_files: list[pathlib.Path],
    ) -> "GitMeta | None":
        try:
            import git
            import git.exc
        except ImportError:
            return None

        git_sha: str | None = None
        git_user_name: str | None = None
        git_user_email: str | None = None

        try:
            repo = git.Repo(search_parent_directories=True)
            if MetadataOption.GitSha in metadata_choices:
                most_recent_datetime: datetime.datetime | None = None
                for src_file in src_files:
                    relative_src_file_path = relative_path(
                        pathlib.Path(repo.working_tree_dir),  # ty: ignore[invalid-argument-type]
                        src_file,
                    )
                    commit = list(
                        repo.iter_commits(paths=relative_src_file_path, max_count=1)
                    )[0]
                    if repo.is_dirty(path=relative_src_file_path):
                        logger.warning(
                            "One of the inputs to conda-lock is dirty, using commit hash of head +"
                            ' "dirty"'
                        )
                        git_sha = f"{repo.head.object.hexsha}-dirty"
                        break
                    else:
                        if (
                            most_recent_datetime is None
                            or most_recent_datetime < commit.committed_datetime
                        ):
                            most_recent_datetime = commit.committed_datetime
                            git_sha = commit.hexsha
            if MetadataOption.GitUserName in metadata_choices:
                git_user_name = repo.config_reader().get_value("user", "name", None)  # ty: ignore[invalid-assignment]
            if MetadataOption.GitUserEmail in metadata_choices:
                git_user_email = repo.config_reader().get_value("user", "email", None)  # ty: ignore[invalid-assignment]
        except git.exc.InvalidGitRepositoryError:
            pass

        if any([git_sha, git_user_name, git_user_email]):
            return cls(
                git_sha=git_sha,
                git_user_name=git_user_name,
                git_user_email=git_user_email,
            )
        else:
            return None


class InputMeta(StrictModel):
    """Stores information about an input provided to generate the lockfile."""

    md5: str | None = Field(..., description="md5 checksum for an input file")
    sha256: str | None = Field(..., description="md5 checksum for an input file")

    @classmethod
    def create(
        cls, metadata_choices: Set[MetadataOption], src_file: pathlib.Path
    ) -> "InputMeta":
        if MetadataOption.InputSha in metadata_choices:
            sha256 = cls.get_input_sha256(src_file=src_file)
        else:
            sha256 = None
        if MetadataOption.InputMd5 in metadata_choices:
            md5 = cls.get_input_md5(src_file=src_file)
        else:
            md5 = None
        return cls(
            md5=md5,
            sha256=sha256,
        )

    @classmethod
    def get_input_md5(cls, src_file: pathlib.Path) -> str:
        hasher = hashlib.md5()
        return cls.hash_file(src_file=src_file, hasher=hasher)

    @classmethod
    def get_input_sha256(cls, src_file: pathlib.Path) -> str:
        hasher = hashlib.sha256()
        return cls.hash_file(src_file=src_file, hasher=hasher)

    @staticmethod
    def hash_file(src_file: pathlib.Path, hasher: "_Hash") -> str:
        with src_file.open("r") as infile:
            hasher.update(infile.read().encode("utf-8"))
        return hasher.hexdigest()


class LockMeta(StrictModel):
    content_hash: dict[str, str] = Field(
        ..., description="Hash of dependencies for each target platform"
    )
    channels: list[Channel] = Field(
        ..., description="Channels used to resolve dependencies", validate_default=True
    )
    platforms: list[str] = Field(..., description="Target platforms")
    sources: list[str] = Field(
        ...,
        description="paths to source files, relative to the parent directory of the lockfile",
    )
    time_metadata: TimeMeta | None = Field(
        default=None, description="Metadata dealing with the time lockfile was created"
    )
    git_metadata: GitMeta | None = Field(
        default=None,
        description=(
            "Metadata dealing with the git repo the lockfile was created in and the user that created it"
        ),
    )
    inputs_metadata: dict[str, InputMeta] | None = Field(
        default=None,
        description="Metadata dealing with the input files used to create the lockfile",
    )
    custom_metadata: dict[str, str] | None = Field(
        default=None,
        description="Custom metadata provided by the user to be added to the lockfile",
    )

    def __or__(self, other: "LockMeta") -> "LockMeta":
        """merge other into self"""
        if other is None:
            return self
        elif not isinstance(other, LockMeta):
            raise TypeError

        if self.inputs_metadata is None:
            new_inputs_metadata = other.inputs_metadata
        elif other.inputs_metadata is None:
            new_inputs_metadata = self.inputs_metadata
        else:
            new_inputs_metadata = self.inputs_metadata
            new_inputs_metadata.update(other.inputs_metadata)

        if self.custom_metadata is None:
            new_custom_metadata = other.custom_metadata
        elif other.custom_metadata is None:
            new_custom_metadata = self.custom_metadata
        else:
            new_custom_metadata = self.custom_metadata
            for key in other.custom_metadata:
                if key in new_custom_metadata:
                    logger.warning(
                        f"Custom metadata key {key} provided twice, overwriting original value"
                        + f"({new_custom_metadata[key]}) with new value "
                        + f"({other.custom_metadata[key]})"
                    )
            new_custom_metadata.update(other.custom_metadata)
        return LockMeta(
            content_hash={**self.content_hash, **other.content_hash},
            channels=self.channels,
            platforms=sorted(set(self.platforms).union(other.platforms)),
            sources=ordered_union([self.sources, other.sources]),
            time_metadata=other.time_metadata,
            git_metadata=other.git_metadata,
            inputs_metadata=new_inputs_metadata,
            custom_metadata=new_custom_metadata,
        )

    @field_validator("channels", mode="before")
    @classmethod
    def ensure_channels(cls, v: list[str | Channel]) -> list[Channel]:
        res: list[Channel] = []
        for e in v:
            if isinstance(e, str):
                res.append(Channel.from_string(e))
            else:
                res.append(e)
        return res


class Lockfile(StrictModel):
    version: SCHEMA_VERSION_TYPE = SCHEMA_VERSION  # modify in top-level only

    package: list[LockedDependency]
    metadata: LockMeta

    def dict_for_output(self) -> dict[str, Any]:
        """Convert the lockfile to a dictionary that can be written to a file."""
        return {
            "version": self.version,
            "metadata": json.loads(
                self.metadata.model_dump_json(
                    by_alias=True, exclude_unset=True, exclude_none=True
                )
            ),
            "package": [
                package.model_dump(by_alias=True, exclude_unset=True, exclude_none=True)
                for package in self.package
            ],
        }


def generate_json_schema(output_dir: str | pathlib.Path | None = None) -> str:
    output_dir = pathlib.Path(output_dir or pathlib.Path(__file__).parent)
    schema = Lockfile.model_json_schema()
    schema["$schema"] = SCHEMA_DIALECT
    schema["$id"] = SCHEMA_URL
    schema_str = json.dumps(schema, indent=2)
    (output_dir / SCHEMA_FILENAME).write_text(schema_str + "\n")
    return schema_str


if __name__ == "__main__":
    print(generate_json_schema())
