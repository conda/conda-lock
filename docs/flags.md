# Options

## CONDA_FLAGS

`CONDA_FLAGS` supplies shell-quoted arguments to the selected Conda/Mamba solver.
Prefer declaring channels in your source files so the lockfile records the configuration.
For example, `CONDA_FLAGS='--channel https://example.org/channel'` adds a channel
ahead of the source-file channels for both solving and metadata verification.

Verification forwards the following settings when supported by the selected solver:

- Channels: `-c`/`--channel`, `--override-channels`, `--channel-alias`.
- TLS: `-k`/`--insecure`, `--ssl-verify`, `--ssl-no-revoke`.
- Repodata: `--repodata-fn`, `--repodata-ttl`, `--repodata-use-zst`,
  `--no-repodata-use-zst`, `-C`/`--use-index-cache`.
- `--offline`, subject to the [offline limitations](#conda_lock_metadata_fallback).

For Conda's batched verification, `--repodata-fn current_repodata.json` uses full
`repodata.json`: solving can fall back to that index, and older retained builds
may be absent from the reduced index. Custom repodata filenames remain unchanged.

Solver selection, channel-priority, verbosity, JSON and confirmation options apply
only to the solve. Other flags are rejected before solving with the option named
in the error, rather than verifying against different settings. Configure other
transport settings, such as proxies, in the selected solver's rc file.

## --conda

If you wish to specify a particular conda/mamba executable to use to perform the solve this can be provided as follows

```bash
conda-lock --conda some_path_to_conda
```

The value is a path, or the name of a command on `PATH`. conda-lock fails if
it can't find the executable; it doesn't fall back to another one. The
`CONDA_LOCK_CONDA` environment variable sets the same option.

conda-lock requires conda 4.7 or micromamba 0.8 (or newer), and rejects mamba
1.5.3 and older when paired with conda 23.11 or newer. Automatic discovery skips
broken executables (as well as older, prerelease, or unversioned conda and
micromamba builds), while `--conda` fails if given an incompatible or broken
one.

---

## --mamba

If you want to make use of mamba in order to perform faster solves this can be enabled with

```
conda-lock --mamba some_path_to_conda
```

If mamba is not installed, it will attempt to install it using [ensureconda](https://github.com/conda-incubator/ensureconda)

---

## --metadata

By default a lockfile records nothing about the run that produced it, so
locking again without changes gives the same file. `--md` (or `--metadata`)
adds one piece of information each time it is given:

- `timestamp`, `git_sha`, `git_user_name`, `git_user_email`, `input_md5` and
  `input_sha` are stored under `metadata` in the lockfile.
- `conda_lock_version` and `solver` are written to the comment at the top of
  the lockfile: the version of conda-lock, and the executable and version that
  the most recent solve used, for example `micromamba 2.10.0`.

```bash
conda-lock lock --md conda_lock_version --md solver
```

---

## --filename-template

By default, `conda-lock` store its output in `conda-lock.yml` in the current
working directory. This file will also be used by default for render, install,
and update operations. You can supply a different filename with e.g.

```bash
conda-lock --lockfile superspecial.conda-lock.yml
```

The extension `.conda-lock.yml` will be added if not present. Rendered
environment files (env or explicit) will be named as as
`"conda-{platform}.lock"`.

If you want to override that call conda-lock as follows.

```bash
conda-lock -k explicit --filename-template "specific-{platform}.conda.lock"
```

The following fields are available for templating

| field             |                                                           |
| ----------------- | --------------------------------------------------------- |
| platform          | the platform for lock file (conda subdir)                 |
| dev-dependencies  | true/false flag for --dev-dependencies                    |
| input-hash        | a sha256 hash of the lock file input specification        |
| version           | the version of conda-lock used                            |
| timestamp         | the timestamp of the output file in ISO8601 basic format  |

---

## --channel

You can override the channels that are used by conda-lock in case you need to override the ones specified in
an [environment.yml][envyaml] or any of the other supported formats.

```bash
conda-lock --channel conda-forge
```

---

## --platform

You may specify the platforms you wish to target by default directly in an [environment.yml][envyaml]

If you specify target platforms on the command line with `--platform`, these will
override the values in the environment specification. If neither `platforms` (from source files) nor
`--platforms` are provided, `conda-lock` will fall back to a default set of platforms.

---

## --dev-dependencies/--no-dev-dependencies

By default conda-lock will include dev dependencies in the specification of the lock (if the files that the lock
is being built from support them).  This can be disabled easily

```bash
conda-lock --no-dev-dependencies --file ./recipe/meta.yaml
```

---

## --extras or --categories

If your source files contains optional dependencies/extras these can be included in the output of a `render` by using the
flag.

```sh
conda-lock --extra mysql --extra pgsql -f pyproject.toml
```

When generating lockfiles that make use of extras it is recommended to make use of `--filename-template` covered [here](#-filename-template).

!!! note ""

    By default conda-lock will attempt to solve for *ALL* extras/categories it discovers in sources.  This allows you to _render_ or _install_
    from lockfiles of extras without needing to re-lock.

    However this does make the assumption that *all* extras are installed, *and* installable in conjunction with each other.
    If you want extras filtering to happen at the before solving use the flag `--filter-categories` or `--filter-extras`

    ```sh
    conda-lock --extra incompatiblea --filter-categories -f pyproject.toml
    ```

    This will use categories from `--extras/--categories` flag as a filter at the specification build time.

---

## --check-input-hash

Under some situation you may want to run conda lock in some kind of automated way (eg as a precommit) and want to not
need to regenerate the lockfiles if the underlying input specification for that particular lock as not changed.

```bash
conda-lock --check-input-hash --platform linux-64
```

When the input_hash of the input files, channels match those present in a given lockfile, that lockfile will not be regenerated.

---

{%
   include-markdown "./flags/strip-auth.md"
   heading-offset=1
%}

---

## --virtual-package-spec

Conda uses [virtual packages](https://conda.io/projects/conda/en/latest/user-guide/tasks/manage-virtual.html) to describe system-level
features like the glibc version, macOS version, or CUDA version.  Since conda-lock generates
lockfiles independently of a target system, it assumes a default set of virtual package versions
that represent a reasonable minimum system configuration.

Each virtual package version acts as an upper bound on which packages are considered by
the solver (packages requiring a newer version are excluded) and as a lower bound on
compatible target systems (the lockfile is installable on systems that meet or exceed
these versions).

There is a tradeoff: increasing a version widens the set of candidate packages but narrows
the set of compatible target systems.  If a package you need is being filtered out, increase the
relevant version.  If the lockfile is incompatible with your target system, decrease it.

To override the defaults, create a virtual package spec file

```{.yaml title="virtual-packages.yml"}
subdirs:
  linux-64:
    packages:
      __glibc: "2.17"
      __cuda: "11.4"
      __archspec: "1 haswell"
  win-64:
    packages:
      __cuda: "11.4"
      __archspec: "1 haswell"
```

conda-lock will automatically use a `virtual-packages.yml` it finds in the the current working directory.  Alternatively one can be specified
explicitly via the flag.

```bash
conda lock --virtual-package-spec virtual-packages-cuda.yml --platform linux-64
```

### Input hash stability

Virtual packages take part in the input hash so if you build an environment with a different set of virtual packages the input hash will change.
Additionally the default set of virtual packages may be augmented in future versions of conda-lock.  If you desire very stable input hashes
we recommend creating a `virtual-packages.yml` file to lock down the virtual packages considered.

!!! warning "in conjunction with micromamba"

    Micromamba does not presently support some of the overrides to remove all discovered virtual packages, consequently the set of virtual packages
    available at solve time may be larger than those specified in your specification.

## Environment variables

### CONDA_LOCK_METADATA_FALLBACK

When locking or updating, conda-lock verifies package requirements against channel
metadata. If the selected solver cannot query multiple packages at once, this
variable controls how to proceed:

| Value | Behavior when batching is unavailable |
| --- | --- |
| `error` (default) | Stop with instructions for enabling batched queries. |
| `unbatched` | Verify all required records using individual searches. This can take minutes or hours for large environments. |
| `skip` | Warn and retain unverified lockfile/cache metadata. Missing dependencies or constraints can propagate undetected. |

Prefer enabling batched queries. Expected support in the installation selected
by [`--conda`](#-conda) is:

| Solver version | Required plugin/libraries | Batched verification |
| --- | --- | --- |
| Mamba or Micromamba **2.0.0+** | Compatible **libmamba 2+**; Micromamba bundles it. Neither needs the Conda plugin or `libmambapy`. | Yes. |
| Mamba or Micromamba **1.x** | The older libmamba 1.x stack; Python-based Mamba also uses `libmambapy`. | No; upgrade to 2.x or choose a fallback. |
| Conda **25.1.0+** | A working, enabled **conda-libmamba-solver 24.11.0+**, with **libmambapy 2+** and compatible **libmamba 2+**. | Expected in a normal installation, subject to the capability check below. |
| Conda **23.7.3–24.x** | An upgraded plugin and compatible libraries as above. The 24.11.0 plugin declares Conda 23.7.3 as its minimum; newer plugins may require newer Conda. | Yes if the installed combination provides the required command. |
| Any Conda with an older, missing, disabled or unloadable plugin | No working multi-package `repoquery`. Updating only `libmamba` is insufficient. | No; fix the plugin installation or choose a fallback. |

[Mamba/Micromamba 2.0's query interface](https://github.com/mamba-org/mamba/blob/micromamba-2.0.0/libmamba/include/mamba/api/repoquery.hpp)
accepts multiple package names. For Conda, `repoquery` first appeared in plugin
[23.9.0](https://github.com/conda/conda-libmamba-solver/blob/23.9.0/CHANGELOG.md),
but [multi-package search arrived in 24.11.0](https://github.com/conda/conda-libmamba-solver/blob/24.11.0/conda_libmamba_solver/repoquery.py),
along with the [libmambapy 2 requirement](https://github.com/conda/conda-libmamba-solver/blob/24.11.0/pyproject.toml).
[Conda 25.1.0](https://github.com/conda/conda/blob/25.1.0/CHANGELOG.md#2510-2025-01-17)
raised its plugin dependency to 24.11.0. A Conda version number alone does not
prove the plugin is available, including in a bundled `conda-standalone` executable.

Mamba 1.5.12 also requires channels to be listed explicitly: it can fail to find
a package when the channel appears only in a qualified requirement such as
`source::package`. List that channel in your source's `channels` section, or use
a current Mamba/micromamba or Conda. This solver limitation also affects locking
without metadata verification.

To check the selected Conda installation without querying channels, run:

```shell
conda repoquery search --help
```

Replace `conda` with the executable passed to `--conda`. Its help must include
both `specs [specs ...]` and `--no-installed`; conda-lock checks these capabilities
rather than requiring a particular Conda version. Selecting Conda's `classic`
solver does not itself disable the repoquery plugin. Let the package manager
install compatible library dependencies rather than upgrading `libmamba` alone.

To retain verification when upgrading the solver is not possible, use a
one-command override in a POSIX shell:

```shell
CONDA_LOCK_METADATA_FALLBACK=unbatched conda-lock lock --update pytest
```

In PowerShell, set `$env:CONDA_LOCK_METADATA_FALLBACK = 'unbatched'` before
running the command.

Use `skip` only if you accept unverified requirements. It also disables
conda-lock's removal of obsolete packages during updates; the solver's own removals
and the identity/graph checks remain active. An update can therefore still fail
on inconsistent metadata or leftover packages.

These choices apply only when batching is unavailable. A capable solver always
verifies, and neither override bypasses query failures, identity mismatches or
unsupported offline verification. An empty value means `error`; other values
are rejected. Installing an existing lockfile is unaffected.
