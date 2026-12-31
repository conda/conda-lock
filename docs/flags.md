# Options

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

---

## Conda configuration files

Conda-lock can consult Conda configuration when parsing package specifications,
including channel-qualified requirements such as `company::package`. The Conda,
mamba, or micromamba executable selected for solving reads configuration
separately and may differ from the `conda` on your `PATH`.

When conda-lock is installed outside that solver's base environment (for example
with pipx, pixi, or pre-commit), it may miss a `.condarc` stored under the Conda
installation's root, such as `/opt/conda/.condarc`. Settings such as
`channel_alias` may then differ even when the commands run from the same shell.

The active environment's own `.condarc` is searched through `$CONDA_PREFIX`.
This finds the base environment's root `.condarc` when base is active; activating
another environment points that search entry at the other environment.

To share configuration, place it in a system-wide location searched by both
tools: `/etc/conda/condarc` on Unix, or `C:\ProgramData\conda\condarc` on Windows.
Both locations are outside individual environments.

Alternatively, explicitly point `CONDARC` at the configuration file before
starting conda-lock:

=== "Unix shell"

    ```shell
    CONDARC=/opt/conda/.condarc conda-lock -f environment.yml
    ```

=== "PowerShell"

    ```powershell
    $env:CONDARC = 'C:\path\to\condarc'
    conda-lock -f environment.yml
    ```

Setting `CONDARC` does not isolate conda-lock from other configuration files or
environment-variable settings. Continue declaring the environment's
channels in the source specification.

These workarounds address the configuration discrepancy reported in
[#743](https://github.com/conda/conda-lock/issues/743). The underlying discovery
behavior remains under investigation.
