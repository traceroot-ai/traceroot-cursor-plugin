"""Validate release versions/artifacts, or prepare a reviewed version bump."""

import argparse
import json
import re
import stat
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath


def version(root: Path) -> str:
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    lock = tomllib.loads((root / "uv.lock").read_text())
    packages = [p for p in lock["package"] if p["name"] == project["name"]]
    manifest = json.loads((root / ".cursor-plugin/plugin.json").read_text())
    value = project["version"]
    if (
        re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value) is None
        or len(packages) != 1
        or packages[0]["version"] != value
        or manifest["version"] != value
    ):
        raise ValueError("Python package, lockfile and plugin versions must agree")
    return str(value)


def bump(root: Path, target: str) -> None:
    current = version(root)
    if re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", target) is None:
        raise ValueError("Use a stable X.Y.Z version")
    if tuple(map(int, target.split("."))) <= tuple(map(int, current.split("."))):
        raise ValueError("New version must increase")
    replacements = {}
    for name, prefix in [
        ("pyproject.toml", '[project]\nname = "traceroot-cursor"\n'),
        ("uv.lock", '[[package]]\nname = "traceroot-cursor"\n'),
    ]:
        path = root / name
        old = path.read_text()
        before = prefix + f'version = "{current}"'
        if old.count(before) != 1:
            raise ValueError("Expected one version field in " + name)
        replacements[path] = old.replace(before, prefix + f'version = "{target}"')
    path = root / ".cursor-plugin/plugin.json"
    old = path.read_text()
    before = f'"version": "{current}"'
    if old.count(before) != 1:
        raise ValueError("Expected one plugin version field")
    replacements[path] = old.replace(before, f'"version": "{target}"')
    for path, text in replacements.items():
        path.write_text(text)
    version(root)


def artifacts(root: Path, directory: Path, value: str) -> None:
    stem = "traceroot_cursor-" + value
    files = {p.name for p in directory.iterdir() if not p.name.startswith(".")}
    if files != {stem + "-py3-none-any.whl", stem + ".tar.gz"}:
        raise ValueError("Expected exactly one wheel and one source archive")
    required = {"traceroot_cursor/" + p.name for p in (root / "traceroot_cursor").glob("*.py")}
    info = stem + ".dist-info/"
    with zipfile.ZipFile(directory / (stem + "-py3-none-any.whl")) as archive:
        names = set(archive.namelist())
        allowed = required | {
            info + n
            for n in [
                "licenses/LICENSE",
                "METADATA",
                "WHEEL",
                "entry_points.txt",
                "top_level.txt",
                "RECORD",
            ]
        }
        if names != allowed or any(stat.S_ISLNK(i.external_attr >> 16) for i in archive.infolist()):
            raise ValueError("Unexpected wheel contents")
        for name in required:
            if archive.read(name) != (root / name).read_bytes():
                raise ValueError("Stale wheel source: " + name)
        metadata = BytesParser().parsebytes(archive.read(info + "METADATA"))
        if metadata["Name"] != "traceroot-cursor" or metadata["Version"] != value:
            raise ValueError("Wheel metadata does not match release")
        if b"traceroot-cursor = traceroot_cursor.cli:main" not in archive.read(
            info + "entry_points.txt"
        ):
            raise ValueError("CLI entry point missing")
    with tarfile.open(directory / (stem + ".tar.gz")) as archive:
        names = set()
        for member in archive.getmembers():
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or path.parts[0] != stem:
                raise ValueError("Invalid source archive path")
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError("Source archive must contain regular files only")
            name = str(PurePosixPath(*path.parts[1:]))
            allowed = (
                name
                in [
                    "LICENSE",
                    "README.md",
                    "MANIFEST.in",
                    "pyproject.toml",
                    "uv.lock",
                    "setup.cfg",
                    "PKG-INFO",
                    ".cursor-plugin/plugin.json",
                    "hooks/hooks.json",
                ]
                or re.fullmatch(
                    r"(?:traceroot_cursor|tests|scripts)/[^/.][^/]*\.(?:py|sh)",
                    name,
                )
                or name
                in {
                    "traceroot_cursor.egg-info/" + item
                    for item in [
                        "PKG-INFO",
                        "SOURCES.txt",
                        "dependency_links.txt",
                        "entry_points.txt",
                        "requires.txt",
                        "top_level.txt",
                    ]
                }
            )
            if not allowed:
                raise ValueError("Unexpected source archive file: " + name)
            stream = archive.extractfile(member)
            assert stream is not None
            if (root / name).is_file() and stream.read() != (root / name).read_bytes():
                raise ValueError("Stale source archive file: " + name)
            names.add(name)
        if (
            not (
                required
                | {
                    ".cursor-plugin/plugin.json",
                    "hooks/hooks.json",
                    "scripts/hook.sh",
                    "pyproject.toml",
                    "uv.lock",
                }
            )
            <= names
        ):
            raise ValueError("Required plugin/runtime source missing")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "bump"])
    parser.add_argument("target", nargs="?")
    parser.add_argument("--tag")
    parser.add_argument("--artifacts", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.action == "bump":
        if not args.target or args.tag or args.artifacts:
            parser.error("bump requires only the next X.Y.Z version")
        bump(root, args.target)
    elif args.target:
        parser.error("check does not take a version argument")
    value = version(root)
    if args.tag is not None and args.tag != "v" + value:
        raise ValueError("Release tag must equal v" + value)
    if args.artifacts:
        artifacts(root, args.artifacts, value)
    print("Release version verified: " + value)


if __name__ == "__main__":
    main()
