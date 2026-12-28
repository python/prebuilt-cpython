# prebuilt-cpython
This repository is for the discussion and planning around providing prebuilt developer binaries on python.org for more platforms.

## Objectives

### Goals
- Provide prebuilt binaries for all [tier 1 platforms](https://peps.python.org/pep-0011/#tier-1) via python.org (other tiers are a bonus)
- The binaries are relocatable (i.e. can be placed anywhere on the file system by an installer and still work)
- Work well enough for local development purposes

### Non-Goals
- Be the most performant build possible (other providers are assumed to fill that need)
- Have any opinion on workflow tooling (this is only about the binaries themselves and not any developer workflow on how to manage these binaries for a user)
- Fully self-contained (i.e. the entire interpreter plus standard library does **not** have to be a single file or not require _some_ patching by the installer, although that would be nice)

## Workflow
Discussions that have no answer yet go to [General discussions category](https://github.com/python/prebuilt-cpython/discussions/categories/general). As decisions are made (with a [two week period for discussions](https://github.com/python/prebuilt-cpython/discussions/13) to stay [unanswered](https://github.com/python/prebuilt-cpython/discussions?discussions_q=is%3Aopen+is%3Aunanswered)), the discussions will be marked as [answered](https://github.com/python/prebuilt-cpython/discussions?discussions_q=is%3Aanswered). Anything that requires an action be taken will have an [issue](https://github.com/python/prebuilt-cpython/issues) created.

The general expectation is that no long-lived code will live in this repo and no patches against CPython will be kept here. Instead, code will just go straight upstream or be considered temporarily here until a final approach is chosen and then be moved upstream.

## Build script

The relocatable.py script in this repo is meant to serve two purposes:

1. To test different approaches to building CPython into a relocatable build.
2. Figure out where upstream changes need to be made so a relocatable can be successful.

It's broken up into subcommands to configure, make, gather, and test a relocatable build. Assuming you run the script from within a source checkout of CPython, your typical command sequence will be:

```shell
../prebuilt-cpython/relocatable.py configure
../prebuilt-cpython/relocatable.py make
../prebuilt-cpython/relocatable.py gather
../prebuilt-cpython/relocatable.py test
```

The defaults will result in builddir/ containing the build and dist/ containing the files that comprise a relocatable build.

Some stdlib extension modules need third-party libraries that macOS doesn't provide, so without a package manager, `_ssl`, `_hashlib`, `_lzma`, `_zstd` and `_decimal` aren't built. To build those libraries (OpenSSL, XZ, zstd and mpdecimal) from source, run `deps` first and pass its directory to `configure`:

```shell
../prebuilt-cpython/relocatable.py deps
../prebuilt-cpython/relocatable.py configure --deps-dir deps
```

`deps` downloads each source archive from [cpython-source-deps](https://github.com/python/cpython-source-deps), checks it, and installs only static libraries into deps/install, so the extension modules don't link against anything outside the installation. OpenSSL still has compiled-in paths for its configuration and modules under deps/install. Use `--deps-dir DIR` to put them somewhere else.

`configure` uses a placeholder `--prefix` and passes `--enable-relocatable`, CPython's opt-in for build changes that help an installation survive a move but aren't right for every build. So far it makes the installed pkg-config files take their prefix from their own location. A CPython without the option warns about it and carries on. `gather` runs CPython's top-level `make install` into a staging `DESTDIR` and moves the installed prefix into place, so the gathered tree contains everything a normal install provides (such as `build-details.json`, the unversioned `python3` links and pip). The tree still has the placeholder in it, so it isn't tied to a location and can be packed up as is.

Replacing the placeholder is a separate step, done at install time. Once the tree is where it will live, run `fixup.py` on it with any Python 3.12+ other than the one in the tree:

```shell
python3 ../prebuilt-cpython/fixup.py dist/
```

`fixup.py` replaces the placeholder with the tree's location in text files only and lists the binary files that still contain it. It never modifies a binary, so signatures stay valid. A `#!` line can't hold a path with spaces and is limited in length, so where the tree's location doesn't fit in one, the installed Python scripts are run through `/bin/sh` instead. It fails if no text file in the tree has the placeholder, which is the case for a tree it has already been run on.

`gather --relative-rpath` also uses `patchelf` to give the installed ELF files an `$ORIGIN`-relative RPATH, so they load libraries from inside the tree wherever it ends up; this follows what python-build-standalone does at build time. It's Linux only.

### Testing a relocated build

`relocatable.py test` checks whether a build still works after it has been moved. It gathers the build into a temporary directory (dist/ is left alone), renames that directory to a path of a different length with spaces in it, runs `fixup.py` on it, and runs these checks:

- The interpreter starts
- `sys` and `sysconfig` paths point inside the moved tree
- A shared build loads libpython from inside the moved tree, not from the original install
- No installed file still mentions the old prefix, except where the moved tree doesn't use it (a warning)
- Which installed files name the source or build directory (a warning)
- A few stdlib extension modules still work (ones that already fail in the build directory are skipped)
- Every stdlib extension module that imports in the build directory still imports, from inside the moved tree
- Those paths are still right when Python is run through a symlink
- Python still finds its standard library when it's started with an `argv[0]` that doesn't lead to it
- A venv created from it works
- `build-details.json`, `python-config` and `pkg-config` (when installed) give paths inside the moved tree
- The `pip3` scripts run pip from inside the moved tree
- A C extension builds against it and imports
- Native files don't link against libraries outside the moved tree

Each check prints `PASS`, `FAIL`, `WARN` or `SKIP` (in color on a terminal, unless `NO_COLOR` is set). A `FAIL` shows something CPython still needs to fix. A `WARN` is for something that doesn't stop the moved tree from working, like a build-time path that is only kept as a fallback. Only a `FAIL` makes the command exit with an error.

```shell
../prebuilt-cpython/relocatable.py test
```

Use `--relative-rpath` to gather with `--relative-rpath`, `--no-fixup` to check the moved tree without running `fixup.py` (what a build that needs no install-time step would have to pass), `--full` to also run `python -m test --fast-ci`, `--work-dir DIR` to keep the temporary files (including `gather.log`, the `make install` output), and `--format json` for JSON output.

The Relocatability GitHub Actions workflow runs `test` in each of those modes against CPython `main` on Linux and macOS, daily and for each pull request. Each run's summary lists the results, and the JSON is attached to the run.

The Build artifacts workflow is run by hand and also attaches the build to the run: a tarball per platform with the gathered tree in `python/` and `fixup.py` next to it. To try one, unpack it, move `python/` to where it should live, and run `fixup.py` on it:

```shell
tar -xf cpython-<commit>-<os>-<arch>.tar.gz
python3 cpython-<commit>-<os>-<arch>/fixup.py cpython-<commit>-<os>-<arch>/python
```

If the build wasn't configured by `relocatable.py configure`, `fixup.py` isn't run, and its `--prefix` is treated as the old location. If that directory still exists, the `distribution.isolation` check fails, because the moved build might be using files from it without anyone noticing.

## Project Representatives
These are people representing projects that have experience with prebuilt binaries for CPython.

- [CPython](https://github.com/python/cpython): @brettcannon, @zooba, @emmatyping, @ned-deily
- [python-build-standalone](https://github.com/astral-sh/python-build-standalone): @zanieb, @geofft, @jjhelmus
- [BeeWare](https://beeware.org/): @freakboy3742, @mhsmith
