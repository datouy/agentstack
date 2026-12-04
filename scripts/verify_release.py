#!/usr/bin/env python3
"""Verify project identity, versions, tag, and built distribution contents."""

from __future__ import annotations

import argparse
import email.parser
import json
import re
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Project:
    """One publishable project in the monorepo."""

    distribution: str
    root: Path
    version_source: Path
    required: tuple[str, ...] = ()


PROJECTS = (
    Project(
        "agentstack-run",
        ROOT,
        ROOT / "src" / "agentstack" / "__init__.py",
        ("agentstack/context_cache.py", "agentstack/policy_suggest.py"),
    ),
    Project(
        "agent-replaykit",
        ROOT / "packages" / "replaykit",
        ROOT / "packages" / "replaykit" / "src" / "replaykit" / "__init__.py",
        ("replaykit/node_guard/guard.cjs", "replaykit/web/index.html"),
    ),
    Project(
        "ctxplane",
        ROOT / "packages" / "ctxplane",
        ROOT / "packages" / "ctxplane" / "src" / "ctxplane" / "__init__.py",
    ),
    Project(
        "drygate",
        ROOT / "packages" / "drygate",
        ROOT / "packages" / "drygate" / "src" / "drygate" / "__init__.py",
    ),
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _project_version(project: Project) -> str:
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"', _read(project.root / "pyproject.toml"))
    if not match:
        raise ValueError(f"{project.distribution}: pyproject.toml has no static version")
    return match.group(1)


def _source_version(project: Project) -> str:
    match = re.search(r'(?m)^__version__\s*=\s*"([^"]+)"', _read(project.version_source))
    if not match:
        raise ValueError(f"{project.distribution}: {project.version_source} has no __version__")
    return match.group(1)


def _wheel_metadata(path: Path) -> tuple[str, str, list[str], dict[str, bytes]]:
    with ZipFile(path) as archive:
        names = archive.namelist()
        metadata_name = next((name for name in names if name.endswith(".dist-info/METADATA")), None)
        if metadata_name is None:
            raise ValueError(f"{path.name}: missing .dist-info/METADATA")
        message = email.parser.Parser().parsestr(archive.read(metadata_name).decode("utf-8"))
        entries = {}
        for name in names:
            if name.endswith(".dist-info/entry_points.txt"):
                entries[name] = archive.read(name)
        return message["Name"], message["Version"], names, entries


def _sdist_metadata(path: Path) -> tuple[str, str]:
    with tarfile.open(path, "r:*") as archive:
        member = next((item for item in archive.getmembers() if item.name.endswith("PKG-INFO")), None)
        if member is None:
            raise ValueError(f"{path.name}: missing PKG-INFO")
        handle = archive.extractfile(member)
        if handle is None:  # pragma: no cover - defensive
            raise ValueError(f"{path.name}: unreadable PKG-INFO")
        message = email.parser.Parser().parsestr(handle.read().decode("utf-8"))
        return message["Name"], message["Version"]


def _wheel_requirements(path: Path) -> list[str]:
    """Return normalized ``Requires-Dist`` entries from a wheel."""
    with ZipFile(path) as archive:
        metadata_name = next(
            (name for name in archive.namelist() if name.endswith(".dist-info/METADATA")),
            None,
        )
        if metadata_name is None:
            raise ValueError(f"{path.name}: missing .dist-info/METADATA")
        message = email.parser.Parser().parsestr(archive.read(metadata_name).decode("utf-8"))
        return list(message.get_all("Requires-Dist") or [])


def _requirement_version(requirements: Iterable[str], distribution: str) -> str | None:
    """Find the version constraint for one dependency in a simple PEP 508 list."""
    wanted = distribution.lower().replace("_", "-")
    for requirement in requirements:
        match = re.match(
            r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*(?:(===|==|>=|>|~=|<=|<)\s*([^,;\s]+))?",
            requirement,
        )
        if not match:
            continue
        name = match.group(1).lower().replace("_", "-")
        if name == wanted:
            return match.group(3)
    return None


def _load_artifacts(dist: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    wheels: dict[str, Path] = {}
    sdists: dict[str, Path] = {}
    for path in dist.glob("*.whl"):
        name, _version, _names, _entries = _wheel_metadata(path)
        wheels[name] = path
    for path in dist.glob("*.tar.gz"):
        name, _version = _sdist_metadata(path)
        sdists[name] = path
    return wheels, sdists


def _verify_source(projects: Iterable[Project], tag: str | None) -> list[str]:
    errors: list[str] = []
    versions: dict[str, str] = {}
    changelog = _read(ROOT / "CHANGELOG.md")
    for project in projects:
        try:
            metadata_version = _project_version(project)
            source_version = _source_version(project)
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
            continue
        versions[project.distribution] = metadata_version
        if metadata_version != source_version:
            errors.append(
                f"{project.distribution}: pyproject version {metadata_version} != __version__ {source_version}"
            )
    root_version = versions.get("agentstack-run")
    if root_version and f"## [{root_version}]" not in changelog:
        errors.append(f"CHANGELOG.md has no '## [{root_version}]' section")
    if tag and root_version:
        expected = f"v{root_version}"
        if tag != expected:
            errors.append(f"release tag {tag!r} does not match root version {expected!r}")
    print("versions: " + ", ".join(f"{name}=={version}" for name, version in versions.items()))
    return errors


def _verify_artifacts(projects: Iterable[Project], dist: Path) -> list[str]:
    errors: list[str] = []
    wheels, sdists = _load_artifacts(dist)
    for project in projects:
        version = _project_version(project)
        wheel = wheels.get(project.distribution)
        sdist = sdists.get(project.distribution)
        if wheel is None:
            errors.append(f"{project.distribution}: no wheel in {dist}")
            continue
        if sdist is None:
            errors.append(f"{project.distribution}: no sdist in {dist}")
        _name, wheel_version, names, entries = _wheel_metadata(wheel)
        if wheel_version != version:
            errors.append(f"{path_name(wheel)}: wheel version {wheel_version} != source version {version}")
        cache_entries = [
            name for name in names
            if "__pycache__" in Path(name).parts or name.endswith((".pyc", ".pyo"))
        ]
        if cache_entries:
            errors.append(
                f"{wheel.name}: wheel contains {len(cache_entries)} Python cache entries"
            )
        if sdist is not None:
            _name, sdist_version = _sdist_metadata(sdist)
            if sdist_version != version:
                errors.append(f"{sdist.name}: sdist version {sdist_version} != source version {version}")
        for required in project.required:
            if required not in names:
                errors.append(f"{wheel.name}: missing required resource {required}")
    root_wheel = wheels.get("agentstack-run")
    if root_wheel is not None:
        _name, _version, _names, entries = _wheel_metadata(root_wheel)
        entry_text = "\n".join(blob.decode("utf-8") for blob in entries.values())
        if not re.search(r"(?m)^agentstack\s*=\s*agentstack\.cli:main\s*$", entry_text):
            errors.append(f"{root_wheel.name}: missing agentstack console script")
        if re.search(r"(?m)^as\s*=", entry_text):
            errors.append(f"{root_wheel.name}: must not install the GNU as/colliding 'as' command")
        requirements = _wheel_requirements(root_wheel)
        for project in projects:
            if project.distribution == "agentstack-run":
                continue
            expected = _project_version(project)
            actual = _requirement_version(requirements, project.distribution)
            if actual is None:
                errors.append(
                    f"{root_wheel.name}: [all] must declare a minimum for {project.distribution}=={expected}"
                )
            elif actual != expected:
                errors.append(
                    f"{root_wheel.name}: [all] requires {project.distribution}{actual}, "
                    f"but this release builds {expected}"
                )
    return errors


def path_name(path: Path) -> str:
    """Return a compact path identity for diagnostics."""
    return path.name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, help="directory containing wheel and sdist artifacts")
    parser.add_argument("--tag", help="release tag to compare with the root version")
    args = parser.parse_args(argv)
    errors = _verify_source(PROJECTS, args.tag)
    if args.dist:
        if not args.dist.is_dir():
            errors.append(f"artifact directory does not exist: {args.dist}")
        else:
            errors.extend(_verify_artifacts(PROJECTS, args.dist))
    if errors:
        print("release verification failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "dist": str(args.dist) if args.dist else None}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
