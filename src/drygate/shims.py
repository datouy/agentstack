"""PATH shim generation for command observation.

For each observable command we drop a wrapper into a directory that is
prepended to ``PATH`` of the child process:

* Windows: ``git.cmd`` -> ``@echo off`` + python launcher + ``%*``
* POSIX:   ``git``    -> ``#!/bin/sh`` + python launcher + ``"$@"``

The launcher resolves the *real* executable by searching ``PATH`` **without**
the shim directory, so a shim can never call itself.  :func:`check_no_recursion`
re-verifies that property and is exercised by the test suite and ``drygate
doctor``.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

__all__ = [
    "SHIM_NAMES",
    "ShimError",
    "resolve_real_executable",
    "generate_shims",
    "check_no_recursion",
    "shim_path_for",
    "launcher_path",
]

#: Commands that are worth observing.  `python` is deliberately absent: the
#: launcher itself is python and instrumenting it would be circular.
SHIM_NAMES: tuple[str, ...] = (
    "rm",
    "del",
    "git",
    "curl",
    "wget",
    "ssh",
    "scp",
    "docker",
    "npm",
    "pnpm",
    "pip",
    "powershell",
    "bash",
    "sh",
)

_WINDOWS = os.name == "nt"


class ShimError(Exception):
    """Raised when shims cannot be generated."""


def launcher_path() -> Path:
    """Absolute path of the standalone shim launcher script."""
    return Path(__file__).resolve().with_name("shim_launcher.py")


def _clean_path_entries(exclude: Sequence[Path]) -> List[str]:
    excluded = {os.path.normcase(str(path.resolve())) for path in exclude}
    entries: List[str] = []
    for raw in (os.environ.get("PATH") or "").split(os.pathsep):
        if not raw.strip():
            continue
        try:
            resolved = os.path.normcase(str(Path(raw).resolve()))
        except OSError:  # pragma: no cover - weird PATH entries
            resolved = os.path.normcase(raw)
        if resolved in excluded:
            continue
        entries.append(raw)
    return entries


def resolve_real_executable(
    name: str, exclude_dirs: Iterable[Path] = ()
) -> Optional[str]:
    """Find *name* on ``PATH`` while ignoring *exclude_dirs* (the shim dir)."""
    cleaned = _clean_path_entries(list(exclude_dirs))
    found = shutil.which(name, path=os.pathsep.join(cleaned))
    if not found:
        return None
    resolved = Path(found).resolve()
    for excluded in exclude_dirs:
        try:
            resolved.relative_to(Path(excluded).resolve())
            return None  # inside the shim dir -> would recurse
        except (ValueError, OSError):
            continue
    return str(resolved)


def shim_path_for(shim_dir: "Path | str", name: str) -> Path:
    """Where the wrapper for *name* lives on this platform."""
    base = Path(shim_dir)
    return base / f"{name}.cmd" if _WINDOWS else base / name


def _windows_wrapper(name: str, python_exe: str, launcher: Path, cmdlog: Path, real: str) -> str:
    return (
        "@echo off\r\n"
        "rem drygate shim: records the invocation, then runs the real executable\r\n"
        f'"{python_exe}" "{launcher}" "{name}" "{cmdlog}" "{real}" -- %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def _posix_wrapper(name: str, python_exe: str, launcher: Path, cmdlog: Path, real: str) -> str:
    return (
        "#!/bin/sh\n"
        "# drygate shim: records the invocation, then runs the real executable\n"
        f"exec {shlex.quote(python_exe)} {shlex.quote(str(launcher))} "
        f"{shlex.quote(name)} {shlex.quote(str(cmdlog))} {shlex.quote(real)} -- \"$@\"\n"
    )


def generate_shims(
    shim_dir: "Path | str",
    cmdlog_path: "Path | str",
    names: Sequence[str] = SHIM_NAMES,
    python_exe: Optional[str] = None,
    extra_exclude_dirs: Sequence[Path] = (),
) -> Dict[str, Optional[str]]:
    """Write one wrapper per name; returns ``{name: real_executable_or_None}``.

    A ``None`` value means the real binary does not exist on this machine; the
    wrapper is still generated so the *attempt* is recorded (POSIX has no
    ``del``, Windows has no ``sh``...).
    """
    shim_path = Path(shim_dir)
    try:
        shim_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ShimError(f"cannot create shim dir {shim_path}: {exc}") from exc
    cmdlog = Path(cmdlog_path)
    try:
        cmdlog.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ShimError(f"cannot create log dir {cmdlog.parent}: {exc}") from exc

    interpreter = python_exe or sys.executable
    launcher = launcher_path()
    if not launcher.is_file():
        raise ShimError(f"shim launcher missing: {launcher}")

    exclude = [shim_path, *extra_exclude_dirs]
    resolved: Dict[str, Optional[str]] = {}
    for name in names:
        real = resolve_real_executable(name, exclude)
        resolved[name] = real
        target = shim_path_for(shim_path, name)
        try:
            if _WINDOWS:
                target.write_text(
                    _windows_wrapper(name, interpreter, launcher, cmdlog, real or ""),
                    encoding="utf-8",
                    newline="",
                )
            else:
                target.write_text(
                    _posix_wrapper(name, interpreter, launcher, cmdlog, real or ""),
                    encoding="utf-8",
                )
                mode = target.stat().st_mode
                target.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError as exc:
            raise ShimError(f"cannot write shim {target}: {exc}") from exc
    return resolved


def check_no_recursion(
    shim_dir: "Path | str",
    names: Sequence[str] = SHIM_NAMES,
    resolved: "Dict[str, Optional[str]] | None" = None,
) -> List[str]:
    """Return a list of problems proving the shims cannot call themselves.

    An empty list means: every generated wrapper resolves to an executable
    that lives outside the shim directory.
    """
    shim_path = Path(shim_dir).resolve()
    problems: List[str] = []
    for name in names:
        target = shim_path_for(shim_path, name)
        if not target.is_file():
            problems.append(f"{name}: wrapper not generated at {target}")
            continue
        real = resolved.get(name) if resolved is not None else resolve_real_executable(name, [shim_path])
        if real is None:
            continue  # attempted but absent: wrapper logs and exits 127
        try:
            real_path = Path(real).resolve()
        except OSError:  # pragma: no cover - defensive
            problems.append(f"{name}: cannot resolve {real!r}")
            continue
        if real_path == target.resolve():
            problems.append(f"{name}: resolves to its own shim ({target})")
            continue
        try:
            real_path.relative_to(shim_path)
        except ValueError:
            continue
        problems.append(f"{name}: real executable inside shim dir ({real_path})")
    return problems
