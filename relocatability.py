"""Check that an installed CPython still works after it has been moved."""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from typing import Any, TextIO


STDLIB_PROBES = {
    "bz2": "assert bz2.decompress(bz2.compress(b'relocatable')) == b'relocatable'",
    "ctypes": "assert ctypes.pythonapi is not None",
    # Not hashlib, which quietly falls back to the builtin _sha2 module.
    "_hashlib": "assert _hashlib.openssl_sha256(b'relocatable').hexdigest()",
    "lzma": "assert lzma.decompress(lzma.compress(b'relocatable')) == b'relocatable'",
    "sqlite3": (
        "connection = sqlite3.connect(':memory:'); "
        "assert connection.execute('select 40 + 2').fetchone() == (42,); "
        "connection.close()"
    ),
    "ssl": "ssl.create_default_context()",
    "zlib": "assert zlib.decompress(zlib.compress(b'relocatable')) == b'relocatable'",
}

# ANSI colors for each status in human-readable output.
STATUS_COLORS = {
    "PASS": "\033[32m",
    "FAIL": "\033[31m",
    "WARN": "\033[35m",
    "SKIP": "\033[33m",
}
RESET_COLOR = "\033[0m"

# Prints the file the C API was loaded from: libpython for a shared build,
# the executable itself for a static one. dladdr() works on Linux and macOS.
LIBPYTHON_PROBE = r"""
import json
import os

try:
    import ctypes
except ImportError as exc:
    print(json.dumps({"skip": f"ctypes is not available: {exc}"}))
    raise SystemExit


class DlInfo(ctypes.Structure):
    _fields_ = [
        ("dli_fname", ctypes.c_char_p),
        ("dli_fbase", ctypes.c_void_p),
        ("dli_sname", ctypes.c_char_p),
        ("dli_saddr", ctypes.c_void_p),
    ]


dladdr = ctypes.CDLL(None).dladdr
dladdr.argtypes = [ctypes.c_void_p, ctypes.POINTER(DlInfo)]
info = DlInfo()
address = ctypes.cast(ctypes.pythonapi.Py_Initialize, ctypes.c_void_p)
if not dladdr(address, ctypes.byref(info)) or not info.dli_fname:
    raise SystemExit("dladdr() could not find Py_Initialize")
print(json.dumps({"path": os.path.realpath(os.fsdecode(info.dli_fname))}))
"""

# Imports every stdlib extension module and reports where each was loaded
# from.
EXTENSIONS_PROBE = r"""
import importlib
import importlib.machinery
import importlib.util
import json
import sys

results = {}
for name in sorted(sys.stdlib_module_names):
    try:
        spec = importlib.util.find_spec(name)
    except Exception:
        continue
    origin = getattr(spec, "origin", None) or ""
    if not origin.endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES)):
        continue
    try:
        module = importlib.import_module(name)
    except Exception as exc:
        results[name] = {"error": f"{type(exc).__name__}: {exc}"}
    else:
        results[name] = {"file": module.__file__}
print(json.dumps(results, sort_keys=True))
"""

# Seconds to wait for each probe.
TIMEOUT = 30

STARTUP_PROBE = r"""
import json
import os
import sys
import sysconfig

keys = (
    "BINDIR", "BINLIBDEST", "CONFINCLUDEPY", "INCLUDEPY", "LIBDEST",
    "LIBDIR", "LIBPL", "prefix", "exec_prefix",
)
data = {
    "executable": sys.executable,
    "prefix": sys.prefix,
    "exec_prefix": sys.exec_prefix,
    "base_prefix": sys.base_prefix,
    "base_exec_prefix": sys.base_exec_prefix,
    "path": sys.path,
    "config_paths": sysconfig.get_paths(),
    "config_vars": {key: sysconfig.get_config_var(key) for key in keys},
    "ext_suffix": sysconfig.get_config_var("EXT_SUFFIX"),
    "ldshared": sysconfig.get_config_var("LDSHARED"),
    "ccshared": sysconfig.get_config_var("CCSHARED"),
}
print(json.dumps(data, sort_keys=True))
"""


@dataclasses.dataclass(slots=True)
class CheckResult:
    """The result of a single check."""

    name: str
    status: str
    summary: str
    details: list[str] = dataclasses.field(default_factory=list)


class CheckFailed(Exception):
    """A check failed."""

    def __init__(self, summary: str, details: Iterable[str] = ()) -> None:
        super().__init__(summary)
        self.summary = summary
        self.details = list(details)


class CheckWarned(CheckFailed):
    """A check found something that doesn't stop the moved tree from working."""


class CheckSkipped(Exception):
    """A check couldn't run."""


@dataclasses.dataclass(slots=True)
class TreeScan:
    """What a search of the installed files for build-time paths found."""

    files_checked: int = 0
    # Failures whatever the path is, like a broken symlink.
    broken: list[str] = dataclasses.field(default_factory=list)
    # The old prefixes found in each file.
    prefixes: dict[pathlib.Path, list[str]] = dataclasses.field(default_factory=dict)
    # Mentions of the source and build directories in each file.
    build_paths: dict[pathlib.Path, list[str]] = dataclasses.field(
        default_factory=dict
    )
    binaries: set[pathlib.Path] = dataclasses.field(default_factory=set)


def sanitized_environment() -> dict[str, str]:
    """Return os.environ minus variables that affect Python or the dynamic loader."""
    return {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("PYTHON", "LD_", "DYLD_"))
    }


def build_environment(build_dir: pathlib.Path) -> dict[str, str]:
    """Return sanitized_environment() plus what *build_dir*'s interpreter needs.

    An --enable-shared build finds libpython in the build directory through
    the Makefile's RUNSHARED (for example, LD_LIBRARY_PATH=<build dir>).
    """
    env = sanitized_environment()
    makefile = build_dir / "Makefile"
    for line in makefile.read_text(encoding="utf-8").splitlines():
        if match := re.fullmatch(r"RUNSHARED=\s*(\w+)=(.+?)\s*", line):
            env[match.group(1)] = match.group(2)
            break
    return env


def path_is_within(path: os.PathLike[str] | str, root: pathlib.Path) -> bool:
    """Return whether *path* resolves inside *root*."""
    try:
        pathlib.Path(path).resolve(strict=False).relative_to(root.resolve())
    except ValueError:
        return False
    return True


def find_interpreter(root: pathlib.Path) -> pathlib.Path:
    """Return the bin/python3 executable installed below *root*."""
    python = root / "bin" / "python3"
    if not python.is_file():
        raise CheckFailed("no installed Python executable found", [os.fspath(python)])
    return python


def loader_paths(output: str, platform: str) -> list[str]:
    """Return the absolute library paths in `otool` or `readelf` output."""
    paths = []
    if platform == "darwin":
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped or (line.startswith("/") and stripped.endswith(":")):
                continue
            if stripped.startswith(("path ", "name ")):
                value = stripped.split(None, 1)[1].rsplit(" (offset ", 1)[0]
            elif line[:1].isspace():
                value = stripped.rsplit(" (", 1)[0]
            else:
                continue
            if value.startswith("/"):
                paths.append(value)
    elif platform.startswith("linux"):
        for line in output.splitlines():
            if "(RPATH)" not in line and "(RUNPATH)" not in line:
                continue
            match = re.search(r"\[([^]]*)\]", line)
            if match:
                values = match.group(1).split(":")
                paths.extend(value for value in values if value.startswith("/"))
    return paths


BUILD_DETAILS_PATHS = (
    "base_interpreter",
    "libpython.dynamic",
    "libpython.dynamic_stableabi",
    "libpython.static",
    "c_api.headers",
    "c_api.pkgconfig_path",
)


def build_details_problems(
    data: dict[str, Any], directory: pathlib.Path, root: pathlib.Path
) -> list[str]:
    """Return paths in PEP 739 *data* that are outside *root* or missing.

    *directory* holds build-details.json. PEP 739 says a relative `base_prefix`
    is relative to that directory, and other relative paths are relative to
    `base_prefix`.
    """
    base_prefix = data.get("base_prefix")
    if not isinstance(base_prefix, str):
        return [f"base_prefix={base_prefix!r}"]
    resolved_base = directory / base_prefix
    problems = []
    if not path_is_within(resolved_base, root):
        problems.append(f"base_prefix={base_prefix!r}")
    for key in BUILD_DETAILS_PATHS:
        *parents, child = key.split(".")
        container = data
        for part in parents:
            container = container.get(part, {})
        value = container.get(child)
        if not isinstance(value, str):
            continue
        resolved = resolved_base / value
        if not path_is_within(resolved, root):
            problems.append(f"{key}={value!r} is outside the relocated tree")
        elif not resolved.exists():
            problems.append(f"{key}={value!r} does not exist")
    return problems


def pkg_config_problems(cflags: str, libs: str, root: pathlib.Path) -> list[str]:
    """Return what's wrong with pkg-config's `--cflags` and `--libs` output.

    The `-I` and `-L` directories must be inside *root*, and Python.h must
    be in one of the `-I` directories. Whether libpython is installed isn't
    checked: the files name it even in a build that doesn't install one.
    """
    includes = [flag[2:] for flag in shlex.split(cflags) if flag.startswith("-I")]
    lib_dirs = [flag[2:] for flag in shlex.split(libs) if flag.startswith("-L")]
    problems = [
        f"{directory} is outside the relocated tree"
        for directory in (*includes, *lib_dirs)
        if not path_is_within(directory, root)
    ]
    if not any(pathlib.Path(d, "Python.h").is_file() for d in includes):
        problems.append("no include directory contains Python.h")
    return problems


def find_build_interpreter(build_dir: pathlib.Path) -> pathlib.Path:
    """Return the interpreter built in *build_dir*.

    It's python.exe on case-insensitive file systems, such as macOS's default.
    """
    for name in ("python", "python.exe"):
        python = build_dir / name
        if python.is_file():
            return python
    raise CheckFailed("no Python executable found", [os.fspath(build_dir)])


def broken_stdlib_modules(build_dir: pathlib.Path, cwd: pathlib.Path) -> dict[str, str]:
    """Return the STDLIB_PROBES modules that fail in the build directory.

    Running the build directory's interpreter means that anything broken by
    `make install`, patching, or the move is still reported as a failure.
    Each module maps to the last line of its error output.
    """
    python = find_build_interpreter(build_dir)
    env = build_environment(build_dir)
    startup = subprocess.run(
        [python, "-I", "-c", "pass"],
        cwd=cwd,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=TIMEOUT,
    )
    if startup.returncode:
        raise CheckFailed("the interpreter in the build directory did not run")
    broken = {}
    for module, probe in STDLIB_PROBES.items():
        try:
            completed = subprocess.run(
                [python, "-I", "-c", f"import {module}; {probe}"],
                cwd=cwd,
                env=env,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            broken[module] = f"timed out after {TIMEOUT}s"
            continue
        if completed.returncode:
            lines = completed.stderr.strip().splitlines() or [
                f"exit status {completed.returncode}"
            ]
            broken[module] = lines[-1]
    return broken


class RelocatabilityHarness:
    """Checks for a CPython install that has already been moved."""

    root: pathlib.Path
    original_prefix: pathlib.Path
    # --prefix of a build not configured by relocatable.py, if any.
    configured_prefix: pathlib.PurePath | None
    source_dir: pathlib.Path
    build_dir: pathlib.Path
    work_dir: pathlib.Path
    full: bool
    broken_modules: dict[str, str] | None
    env: dict[str, str]
    results: list[CheckResult]
    python: pathlib.Path | None
    snapshot: dict[str, Any] | None
    tree_scan: TreeScan | None

    def __init__(
        self,
        root: pathlib.Path,
        original_prefix: pathlib.Path,
        source_dir: pathlib.Path,
        build_dir: pathlib.Path,
        work_dir: pathlib.Path,
        *,
        full: bool = False,
        broken_modules: dict[str, str] | None = None,
        configured_prefix: pathlib.PurePath | None = None,
    ) -> None:
        self.root = root.resolve()
        self.original_prefix = original_prefix.resolve()
        self.configured_prefix = configured_prefix
        self.source_dir = source_dir.resolve()
        self.build_dir = build_dir.resolve()
        self.work_dir = work_dir.resolve()
        self.full = full
        self.broken_modules = broken_modules
        self.env = sanitized_environment()
        self.results = []
        self.python = None
        self.snapshot = None
        self.tree_scan = None

    def run(self) -> list[CheckResult]:
        """Run all the checks and return their results."""
        self._check("runtime.startup", self._check_startup)
        self._check("runtime.paths", self._check_runtime_paths)
        self._check("runtime.libpython", self._check_libpython)
        self._check("metadata.prefix-leaks", self._check_prefix_leaks)
        self._check("metadata.build-paths", self._check_build_paths)
        self._check("metadata.build-details", self._check_build_details)
        self._check("developer.python-config", self._check_python_config)
        self._check("developer.pkg-config", self._check_pkg_config)
        self._check("developer.pip", self._check_pip)
        for module in STDLIB_PROBES:
            self._check(
                f"stdlib.{module}",
                lambda module=module: self._check_stdlib(module),
            )
        self._check("stdlib.extensions", self._check_extensions)
        self._check("runtime.symlink", self._check_symlink)
        self._check("runtime.argv0", self._check_argv0)
        self._check("runtime.venv", self._check_venv)
        self._check("developer.c-extension", self._check_c_extension)
        self._check("loader.paths", self._check_loader_paths)
        if self.full:
            self._check("stdlib.full-suite", self._check_full_suite)
        return self.results

    def _check(self, name: str, check: Callable[[], str]) -> None:
        try:
            summary = check()
        except CheckSkipped as exc:
            self.results.append(CheckResult(name, "SKIP", str(exc)))
        except CheckFailed as exc:
            status = "WARN" if isinstance(exc, CheckWarned) else "FAIL"
            self.results.append(CheckResult(name, status, exc.summary, exc.details))
        except Exception as exc:
            self.results.append(
                CheckResult(name, "FAIL", f"unexpected {type(exc).__name__}: {exc}")
            )
        else:
            self.results.append(CheckResult(name, "PASS", summary))

    def _stale_prefixes(self) -> dict[str, str]:
        """Return the old prefixes that shouldn't show up after the move."""
        prefixes = {
            os.fspath(self.original_prefix): "original installation prefix",
            "/the/knights/who/say/ni": "configure placeholder prefix",
        }
        if self.configured_prefix is not None:
            prefixes[os.fspath(self.configured_prefix)] = "configured prefix"
        return prefixes

    def _is_verbatim_source_copy(self, path: pathlib.Path) -> bool:
        """Return whether *path* is an unmodified copy of a Lib/ source file.

        These can't know where the build was installed, so something like
        /usr/local showing up in one (say, in a docstring) isn't a leak.
        """
        for libdest in self.root.glob("lib/python3*"):
            try:
                relative = path.relative_to(libdest)
            except ValueError:
                continue
            source = self.source_dir / "Lib" / relative
            try:
                return source.read_bytes() == path.read_bytes()
            except OSError:
                return False
        return False

    def _run(
        self,
        command: list[str | os.PathLike[str]],
        *,
        cwd: pathlib.Path | None = None,
        env: dict[str, str] | None = None,
        executable: pathlib.Path | None = None,
        timeout: int = TIMEOUT,
    ) -> subprocess.CompletedProcess[str]:
        args = [os.fspath(part) for part in command]
        try:
            return subprocess.run(
                args,
                executable=executable,
                cwd=cwd or self.work_dir,
                env=env or self.env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise CheckFailed(
                f"timed out after {timeout}s", [f"command: {shlex.join(args)}"]
            ) from exc

    def _run_python(
        self,
        args: list[str],
        *,
        cwd: pathlib.Path | None = None,
        timeout: int = TIMEOUT,
    ) -> subprocess.CompletedProcess[str]:
        if self.python is None:
            raise CheckSkipped("the relocated interpreter did not start")
        return self._run([self.python, *args], cwd=cwd, timeout=timeout)

    @staticmethod
    def _require_success(
        completed: subprocess.CompletedProcess[str], summary: str
    ) -> None:
        if completed.returncode:
            details = [f"command: {shlex.join(completed.args)}"]
            if completed.stdout.strip():
                details.append(f"stdout:\n{completed.stdout.rstrip()}")
            if completed.stderr.strip():
                details.append(f"stderr:\n{completed.stderr.rstrip()}")
            raise CheckFailed(summary, details)

    def _snapshot(self, python: pathlib.Path) -> dict[str, Any]:
        """Run STARTUP_PROBE with *python* and return its output."""
        completed = self._run([python, "-I", "-c", STARTUP_PROBE])
        self._require_success(completed, "the relocated interpreter did not start")
        try:
            return json.loads(completed.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise CheckFailed(
                "the startup probe did not produce valid JSON",
                [completed.stdout.rstrip(), completed.stderr.rstrip()],
            ) from exc

    def _path_failures(self, snapshot: dict[str, Any]) -> list[str]:
        """Return the paths in *snapshot* that are outside the moved tree."""
        failures: list[str] = []
        scalar_names = (
            "executable",
            "prefix",
            "exec_prefix",
            "base_prefix",
            "base_exec_prefix",
        )
        for name in scalar_names:
            if name not in snapshot:
                continue
            value = snapshot[name]
            if not isinstance(value, str) or not path_is_within(value, self.root):
                failures.append(f"{name}={value!r}")

        for name, value in snapshot["config_paths"].items():
            if isinstance(value, str) and os.path.isabs(value):
                if not path_is_within(value, self.root):
                    failures.append(f"sysconfig path {name}={value!r}")

        for name, value in snapshot["config_vars"].items():
            if isinstance(value, str) and os.path.isabs(value):
                if not path_is_within(value, self.root):
                    failures.append(f"sysconfig variable {name}={value!r}")

        for value in snapshot["path"]:
            if value and os.path.isabs(value) and not path_is_within(value, self.root):
                failures.append(f"sys.path entry {value!r}")
        return failures

    def _check_startup(self) -> str:
        self.python = find_interpreter(self.root)
        self.snapshot = self._snapshot(self.python)
        return os.fspath(self.python)

    def _check_runtime_paths(self) -> str:
        if self.snapshot is None:
            raise CheckSkipped("the startup probe did not complete")
        failures = self._path_failures(self.snapshot)
        if failures:
            raise CheckFailed(
                f"{len(failures)} runtime path(s) escape the relocated tree",
                failures,
            )
        return "runtime and sysconfig paths resolve inside the relocated tree"

    def _check_libpython(self) -> str:
        if self.snapshot is None:
            raise CheckSkipped("the startup probe did not complete")
        completed = self._run_python(["-I", "-c", LIBPYTHON_PROBE])
        self._require_success(completed, "the libpython probe failed")
        try:
            result = json.loads(completed.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise CheckFailed(
                "the libpython probe did not produce valid JSON",
                [completed.stdout.rstrip(), completed.stderr.rstrip()],
            ) from exc
        if "skip" in result:
            raise CheckSkipped(result["skip"])
        if not path_is_within(result["path"], self.root):
            raise CheckFailed(
                "the C API is loaded from outside the relocated tree",
                [result["path"]],
            )
        return f"the C API is loaded from {result['path']}"

    def _scan_tree(self) -> TreeScan:
        """Search the installed files for build-time paths, once."""
        if self.tree_scan is not None:
            return self.tree_scan
        prefixes = {
            os.fsencode(prefix): label
            for prefix, label in self._stale_prefixes().items()
        }
        build_paths = {
            os.fsencode(self.source_dir): "CPython source directory",
            os.fsencode(self.build_dir): "CPython build directory",
        }
        scan = TreeScan()
        for path in self.root.walk():
            root, _, filenames = path
            for filename in filenames:
                candidate = root / filename
                if candidate.is_symlink():
                    target = os.readlink(candidate)
                    if not candidate.exists():
                        scan.broken.append(f"{candidate}: broken symlink to {target!r}")
                    scan.broken.extend(
                        f"{candidate}: symlink contains {label}"
                        for needle, label in (prefixes | build_paths).items()
                        if os.fsdecode(needle) in target
                    )
                    continue
                if candidate.suffix in {".a", ".pyc"}:
                    continue
                scan.files_checked += 1
                try:
                    contents = candidate.read_bytes()
                except OSError as exc:
                    scan.broken.append(f"{candidate}: could not read: {exc}")
                    continue
                found = [
                    label for needle, label in prefixes.items() if needle in contents
                ]
                if found == ["configured prefix"] and self._is_verbatim_source_copy(
                    candidate
                ):
                    found = []
                if found:
                    scan.prefixes[candidate] = found
                if b"\0" in contents:
                    scan.binaries.add(candidate)
                    continue
                found = [
                    label for needle, label in build_paths.items() if needle in contents
                ]
                if found:
                    scan.build_paths[candidate] = found
        self.tree_scan = scan
        return scan

    def _unused_prefix_reason(self, path: pathlib.Path, binary: bool) -> str | None:
        """Return why the moved tree doesn't use the old prefix in *path*, if so."""
        relative = path.relative_to(self.root)
        name = path.name
        in_bin = relative.parts[0] == "bin"
        if binary:
            if (in_bin and name.startswith("python3")) or name.startswith("libpython"):
                return "compiled in as a fallback"
            return None
        if (
            name.startswith(("_sysconfigdata_", "_sysconfig_vars_"))
            or (name == "Makefile" and path.parent.name.startswith("config-"))
        ):
            return "build-time data; runtime.paths checks what sysconfig reports"
        if in_bin and name.startswith("python3") and name.endswith("-config"):
            with path.open("rb") as file:
                first_line = file.readline()
            # The shell script works out where it is; a "#!" line can't.
            stale = map(os.fsencode, self._stale_prefixes())
            if not any(prefix in first_line for prefix in stale):
                return "the script finds the prefix it runs from"
        return None

    def _check_prefix_leaks(self) -> str:
        scan = self._scan_tree()
        failures = list(scan.broken)
        failing = {line.partition(": ")[0] for line in failures}
        unused: list[str] = []
        for path, labels in scan.prefixes.items():
            reason = self._unused_prefix_reason(path, path in scan.binaries)
            if reason is None:
                failures.extend(f"{path}: contains {label}" for label in labels)
                failing.add(os.fspath(path))
            else:
                unused.extend(
                    f"{path}: contains {label} ({reason})" for label in labels
                )
        if failures:
            shown = failures[:50]
            if len(failures) > len(shown):
                shown.append(f"... and {len(failures) - len(shown)} more")
            raise CheckFailed(
                f"{len(failing)} installed file(s) retain a pre-move prefix",
                shown,
            )
        if unused:
            raise CheckWarned(
                f"{len(scan.prefixes)} installed file(s) keep a pre-move prefix "
                "that the moved tree doesn't use",
                unused,
            )
        return f"scanned {scan.files_checked} installed files"

    def _check_build_paths(self) -> str:
        scan = self._scan_tree()
        if scan.build_paths:
            raise CheckWarned(
                f"{len(scan.build_paths)} installed file(s) name the source or "
                "build directory",
                [
                    f"{path}: contains {label}"
                    for path, labels in scan.build_paths.items()
                    for label in labels
                ],
            )
        return "no installed file names the source or build directory"

    def _check_build_details(self) -> str:
        files = list(self.root.rglob("build-details.json"))
        if not files:
            raise CheckFailed("build-details.json is not installed")
        failures: list[str] = []
        for path in files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                failures.append(f"{path}: {exc}")
                continue
            failures.extend(
                f"{path}: {problem}"
                for problem in build_details_problems(data, path.parent, self.root)
            )
        if failures:
            raise CheckFailed(
                "build-details.json contains non-relocated paths", failures
            )
        return f"validated {len(files)} build-details.json file(s)"

    def _python_config(self) -> pathlib.Path:
        candidates = sorted((self.root / "bin").glob("python*-config"))
        if not candidates:
            raise CheckFailed("no installed python-config script found")
        config = candidates[0]
        try:
            first_line = config.open(encoding="utf-8").readline().strip()
        except (OSError, UnicodeError) as exc:
            raise CheckFailed("could not read the installed python-config", [str(exc)])
        if first_line.startswith("#!"):
            interpreter = first_line[2:].split()[0]
            if interpreter.startswith("/") and not pathlib.Path(interpreter).exists():
                raise CheckFailed(
                    "python-config has a stale shebang",
                    [f"{config}: {first_line}"],
                )
        return config

    def _check_python_config(self) -> str:
        config = self._python_config()
        outputs = {}
        errors = []
        for option in (
            "--prefix",
            "--exec-prefix",
            "--includes",
            "--ldflags",
            "--extension-suffix",
        ):
            completed = self._run([config, option])
            self._require_success(completed, f"python-config {option} failed")
            outputs[option] = completed.stdout.strip()
            if completed.stderr.strip():
                errors.append(f"{option} stderr: {completed.stderr.strip()}")

        failures = []
        for option in ("--prefix", "--exec-prefix"):
            if not path_is_within(outputs[option], self.root):
                failures.append(f"{option} reports {outputs[option]!r}")
        output = "\n".join(outputs.values())
        for prefix, label in self._stale_prefixes().items():
            if prefix in output:
                failures.append(f"output contains the {label}")
        if failures:
            failures.append(f"output:\n{output}")
            # The shell python-config can fail on stderr and still exit 0.
            failures.extend(errors)
            raise CheckFailed("python-config reports stale paths", failures)
        return "python-config reports the relocated prefix"

    def _check_pip(self) -> str:
        scripts = sorted(self.root.glob("bin/pip3*"))
        if not scripts:
            raise CheckSkipped("pip is not installed")
        failures = []
        for script in scripts:
            try:
                completed = self._run([script, "--version"])
            except OSError:
                # The error names the script, but it's the interpreter on
                # its first line that is missing.
                with script.open(encoding="utf-8", errors="replace") as file:
                    failures.append(f"{script}: can't run: {file.readline().strip()}")
                continue
            # "pip 26.0 from /path/to/site-packages/pip (python 3.16)"
            match = re.fullmatch(
                r"pip \S+ from (.+) \(python \S+\)", completed.stdout.strip()
            )
            if completed.returncode or match is None:
                output = (completed.stderr or completed.stdout).strip()
                failures.append(f"{script}: exit {completed.returncode}: {output}")
            elif not path_is_within(match[1], self.root):
                failures.append(f"{script}: runs pip from {match[1]!r}")
        if failures:
            raise CheckFailed(
                "pip's scripts don't run from the relocated tree", failures
            )
        names = ", ".join(script.name for script in scripts)
        return f"{names} run pip from the relocated tree"

    def _check_pkg_config(self) -> str:
        tool = shutil.which("pkg-config") or shutil.which("pkgconf")
        if tool is None:
            raise CheckSkipped("pkg-config is not installed")
        pc_dir = self.root / "lib" / "pkgconfig"
        modules = sorted(
            path.stem for path in pc_dir.glob("python-*.pc") if not path.is_symlink()
        )
        if not modules:
            raise CheckFailed("no installed pkg-config file found", [os.fspath(pc_dir)])
        # Like Meson: add the installation's own directory to the search path.
        env = {
            name: value
            for name, value in self.env.items()
            if not name.startswith("PKG_CONFIG_")
        }
        env["PKG_CONFIG_PATH"] = os.fspath(pc_dir)

        def problems(module: str, *options: str) -> list[str]:
            outputs = []
            for query in ("--cflags", "--libs"):
                completed = self._run([tool, *options, query, module], env=env)
                self._require_success(completed, f"pkg-config {query} {module} failed")
                outputs.append(completed.stdout.strip())
            found = pkg_config_problems(*outputs, self.root)
            return [f"{module}: {problem}" for problem in found]

        failures = [failure for module in modules for failure in problems(module)]
        if failures:
            # Tells whether a consumer can work around a stale prefix today.
            works = not any(problems(module, "--define-prefix") for module in modules)
            failures.append(
                f"with --define-prefix: {'no problems' if works else 'still fails'}"
            )
            raise CheckFailed("pkg-config reports stale paths", failures)
        return f"pkg-config resolves {', '.join(modules)} inside the relocated tree"

    def _check_stdlib(self, module: str) -> str:
        if self.broken_modules is not None and module in self.broken_modules:
            raise CheckSkipped(
                f"already fails in the build directory: {self.broken_modules[module]}"
            )
        probe = f"import {module}; {STDLIB_PROBES[module]}"
        completed = self._run_python(["-I", "-c", probe])
        self._require_success(completed, f"{module} failed after relocation")
        return f"{module} works after relocation"

    def _extension_modules(
        self, python: pathlib.Path, env: dict[str, str] | None = None
    ) -> dict[str, dict[str, str]]:
        """Run EXTENSIONS_PROBE with *python* and return its output."""
        completed = self._run([python, "-I", "-c", EXTENSIONS_PROBE], env=env)
        self._require_success(completed, "the extension module probe failed")
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise CheckFailed(
                "the extension module probe did not produce valid JSON",
                [completed.stdout.rstrip(), completed.stderr.rstrip()],
            ) from exc

    def _check_extensions(self) -> str:
        if self.python is None:
            raise CheckSkipped("the relocated interpreter did not start")
        before = self._extension_modules(
            find_build_interpreter(self.build_dir), build_environment(self.build_dir)
        )
        after = self._extension_modules(self.python)
        working = sorted(name for name, result in before.items() if "file" in result)
        failures = []
        for name in working:
            result = after.get(name)
            if result is None:
                failures.append(f"{name}: not found after the move")
            elif "error" in result:
                failures.append(f"{name}: {result['error']}")
            elif not path_is_within(result["file"], self.root):
                failures.append(f"{name}: loaded from {result['file']}")
        if failures:
            raise CheckFailed(
                f"{len(failures)} of {len(working)} extension module(s) "
                "failed after the move",
                failures,
            )
        summary = f"{len(working)} extension modules load from the relocated tree"
        if broken := len(before) - len(working):
            summary += f" ({broken} already fail in the build directory)"
        return summary

    def _check_symlink(self) -> str:
        if self.snapshot is None:
            raise CheckSkipped("the startup probe did not complete")
        link = self.work_dir / "python-through-symlink"
        link.unlink(missing_ok=True)
        link.symlink_to(self.python)
        snapshot = self._snapshot(link)
        # sys.executable is the symlink itself, which is outside the tree.
        del snapshot["executable"]
        # runtime.paths already reports paths that are wrong either way.
        known = set(self._path_failures(self.snapshot))
        failures = [f for f in self._path_failures(snapshot) if f not in known]
        if failures:
            raise CheckFailed(
                f"{len(failures)} path(s) escape the relocated tree "
                "only when run through a symlink",
                failures,
            )
        return "paths resolve inside the relocated tree when run through a symlink"

    def _check_argv0(self) -> str:
        """Start the interpreter with an argv[0] that doesn't lead to it."""
        if self.python is None:
            raise CheckSkipped("the relocated interpreter did not start")
        # A directory for PATH with another program called python3.
        other = self.work_dir / "argv0" / "python3"
        other.parent.mkdir(exist_ok=True)
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        failures = []
        for argv0, label in {
            "nonexistent": "a name that isn't on PATH",
            "/nonexistent/python3": "a path that doesn't exist",
            "python3": "the name of another program on PATH",
        }.items():
            # sys.executable can still be wrong (python/cpython#124241).
            completed = self._run(
                [argv0, "-I", "-c", "import sys; print(sys.prefix)"],
                executable=self.python,
                env=self.env | {"PATH": os.fspath(other.parent)},
            )
            prefix = completed.stdout.strip()
            if completed.returncode:
                error = completed.stderr.partition("\n")[0]
                failures.append(f"{label}: exit {completed.returncode}: {error}")
            elif not path_is_within(prefix, self.root):
                failures.append(f"{label}: sys.prefix={prefix!r}")
        if failures:
            raise CheckFailed(
                "the standard library isn't found when argv[0] doesn't lead "
                "to the interpreter",
                failures,
            )
        return "the standard library is found whatever argv[0] is"

    def _check_venv(self) -> str:
        venv = self.work_dir / "relocated-venv"
        shutil.rmtree(venv, ignore_errors=True)
        completed = self._run_python(
            ["-I", "-m", "venv", "--without-pip", os.fspath(venv)]
        )
        self._require_success(completed, "venv creation failed")
        venv_python = venv / "bin" / "python"
        probe = "import sys; print(sys.prefix); print(sys.base_prefix)"
        completed = self._run([venv_python, "-I", "-c", probe])
        self._require_success(completed, "the relocated venv interpreter failed")
        lines = completed.stdout.strip().splitlines()
        failures = []
        if len(lines) != 2:
            failures.append(f"unexpected output: {completed.stdout!r}")
        else:
            if not path_is_within(lines[0], venv):
                failures.append(f"venv sys.prefix={lines[0]!r}")
            if not path_is_within(lines[1], self.root):
                failures.append(f"venv sys.base_prefix={lines[1]!r}")
        if failures:
            raise CheckFailed("the venv contains stale paths", failures)
        return "a venv created by the relocated interpreter works"

    def _check_c_extension(self) -> str:
        if self.snapshot is None:
            raise CheckSkipped("the startup probe did not complete")
        # Ask sysconfig, as build tools do. python-config's output can't
        # be split into arguments when the path contains spaces.
        paths = self.snapshot.get("config_paths") or {}
        includes = [
            f"-I{paths[name]}" for name in ("include", "platinclude") if paths.get(name)
        ]
        if not includes:
            raise CheckFailed("sysconfig did not provide the include directories")
        ldshared = self.snapshot.get("ldshared")
        ext_suffix = self.snapshot.get("ext_suffix")
        if not isinstance(ldshared, str) or not ldshared:
            raise CheckFailed("sysconfig did not provide LDSHARED")
        if not isinstance(ext_suffix, str) or not ext_suffix:
            raise CheckFailed("sysconfig did not provide EXT_SUFFIX")

        extension_dir = self.work_dir / "extension"
        extension_dir.mkdir(exist_ok=True)
        source = extension_dir / "reloc_probe.c"
        source.write_text(
            """
#include <Python.h>

static PyObject *
answer(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(ignored))
{
    return PyLong_FromLong(42);
}

static PyMethodDef reloc_probe_methods[] = {
    {.ml_name = "answer", .ml_meth = answer, .ml_flags = METH_NOARGS},
    {NULL, NULL, 0, NULL},
};

static PyModuleDef_Slot reloc_probe_slots[] = {
    {Py_mod_multiple_interpreters, Py_MOD_PER_INTERPRETER_GIL_SUPPORTED},
    {Py_mod_gil, Py_MOD_GIL_NOT_USED},
    {0, NULL},
};

static struct PyModuleDef reloc_probe_module = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "reloc_probe",
    .m_size = 0,
    .m_methods = reloc_probe_methods,
    .m_slots = reloc_probe_slots,
};

PyMODINIT_FUNC
PyInit_reloc_probe(void)
{
    return PyModuleDef_Init(&reloc_probe_module);
}
""".lstrip(),
            encoding="utf-8",
        )
        extension = extension_dir / f"reloc_probe{ext_suffix}"
        command = [
            *shlex.split(ldshared),
            # e.g. -fPIC on Linux; LDSHARED doesn't include it.
            *shlex.split(self.snapshot.get("ccshared") or ""),
            *includes,
            os.fspath(source),
            "-o",
            os.fspath(extension),
        ]
        completed = self._run(command, cwd=extension_dir)
        self._require_success(completed, "compiling a C extension failed")
        probe = (
            "import os, sys; sys.path.insert(0, os.getcwd()); "
            "import reloc_probe; assert reloc_probe.answer() == 42"
        )
        completed = self._run_python(["-I", "-c", probe], cwd=extension_dir)
        self._require_success(completed, "importing the compiled C extension failed")
        return "compiled and imported a C extension"

    def _binaries(self) -> list[pathlib.Path]:
        files = []
        if self.python is not None:
            files.append(self.python.resolve())
        for pattern in ("*.so", "*.dylib"):
            files.extend(path for path in self.root.rglob(pattern) if path.is_file())
        return sorted(set(files))

    def _check_loader_paths(self) -> str:
        if sys.platform == "darwin":
            tool = shutil.which("otool")
            commands = ([tool, "-L"], [tool, "-l"]) if tool else ()
        elif sys.platform.startswith("linux"):
            tool = shutil.which("readelf")
            commands = ([tool, "-d"],) if tool else ()
        else:
            raise CheckSkipped(
                f"loader inspection is not implemented on {sys.platform}"
            )
        if not commands:
            raise CheckSkipped("the platform loader inspection tool is unavailable")

        failures: list[str] = []
        inspected = []
        for path in self._binaries():
            outputs = []
            for prefix in commands:
                completed = self._run([*prefix, path])
                if completed.returncode:
                    continue
                outputs.append(completed.stdout)
            if not outputs:
                continue
            inspected.append(path)
            output = "\n".join(outputs)
            for prefix, label in self._stale_prefixes().items():
                if prefix in output:
                    failures.append(f"{path}: loader metadata contains the {label}")
            for value in loader_paths(output, sys.platform):
                if path_is_within(value, self.root):
                    continue
                system_prefixes = (
                    "/lib/",
                    "/lib64/",
                    "/usr/lib/",
                    "/System/Library/",
                )
                if value.startswith(system_prefixes):
                    continue
                failures.append(f"{path}: loader metadata references {value}")
        if failures:
            raise CheckFailed("loader metadata contains stale paths", failures[:50])
        if not inspected:
            raise CheckSkipped("no binaries could be inspected")
        interpreter = self.python.resolve() if self.python is not None else None
        libraries = sum(path != interpreter for path in inspected)
        if interpreter in inspected:
            return f"inspected the interpreter and {libraries} shared libraries"
        return f"inspected {libraries} shared libraries"

    def _check_full_suite(self) -> str:
        completed = self._run_python(
            ["-I", "-m", "test", "--fast-ci", "--timeout=900"],
            timeout=3600,
        )
        self._require_success(completed, "the CPython test suite failed")
        return "python -m test --fast-ci passed"


def use_color(stream: TextIO) -> bool:
    """Return whether to color output written to *stream*.

    Follows https://no-color.org and leaves dumb terminals alone.
    """
    return (
        stream.isatty()
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM") != "dumb"
    )


def render_results(
    results: list[CheckResult], output_format: str, *, color: bool = False
) -> str:
    """Format the results as text or JSON; *color* only affects text."""
    if output_format == "json":
        return json.dumps(list(map(dataclasses.asdict, results)), indent=2)

    lines = []
    for result in results:
        status = f"{result.status:4}"
        if color:
            status = f"{STATUS_COLORS[result.status]}{status}{RESET_COLOR}"
        lines.append(f"{status} {result.name}: {result.summary}")
        lines.extend(f"     {line}" for line in result.details)
    counts = {
        status: sum(result.status == status for result in results)
        for status in ("PASS", "FAIL", "WARN", "SKIP")
    }
    lines.append(
        "Summary: "
        f"{counts['PASS']} passed, {counts['FAIL']} failed, "
        f"{counts['WARN']} warned, {counts['SKIP']} skipped"
    )
    return "\n".join(lines)


def run_in_temporary_directory(
    callback: Callable[[pathlib.Path], list[CheckResult]],
    parent: pathlib.Path | None,
) -> tuple[list[CheckResult], pathlib.Path | None]:
    """Run *callback* in a temporary directory, kept only if *parent* is given."""
    if parent is not None:
        parent.mkdir(parents=True, exist_ok=True)
        path = pathlib.Path(tempfile.mkdtemp(prefix="relocatability-", dir=parent))
        return callback(path), path

    with tempfile.TemporaryDirectory(prefix="cpython-relocatability-") as name:
        return callback(pathlib.Path(name)), None
