import importlib.util
import io
import json
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release", ROOT / "scripts/release.py")
assert SPEC and SPEC.loader
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


@pytest.fixture
def project(tmp_path):
    (tmp_path / ".cursor-plugin").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "traceroot-desktop"\nversion = "0.1.0"\n'
    )
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "traceroot-desktop"\nversion = "0.1.0"\n')
    (tmp_path / ".cursor-plugin/plugin.json").write_text('{"version": "0.1.0"}\n')
    return tmp_path


@pytest.mark.parametrize("name", ["pyproject.toml", "uv.lock", ".cursor-plugin/plugin.json"])
def test_version_mismatch_is_rejected(project, name):
    path = project / name
    old = path.read_text()
    path.write_text(old.replace('"0.1.0"', '"0.1.1"'))
    with pytest.raises(ValueError, match="versions must agree"):
        release.version(project)


def test_bump_updates_only_the_three_version_files(project):
    release.bump(project, "0.2.0")
    assert release.version(project) == "0.2.0"
    assert json.loads((project / ".cursor-plugin/plugin.json").read_text())["version"] == "0.2.0"
    assert sorted(str(p.relative_to(project)) for p in project.rglob("*") if p.is_file()) == [
        ".cursor-plugin/plugin.json",
        "pyproject.toml",
        "uv.lock",
    ]


@pytest.mark.parametrize("target", ["0.1.0", "0.0.9", "v0.2.0", "0.2.0rc1", "01.2.0", "0.2.0\n"])
def test_invalid_or_nonincreasing_bump_does_not_write(project, target):
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        release.bump(project, target)
    assert all(p.read_bytes() == data for p, data in before.items())


def test_wrong_release_tag_fails_before_publication(project):
    (project / "scripts").mkdir()
    script = project / "scripts/release.py"
    script.write_bytes((ROOT / "scripts/release.py").read_bytes())
    result = subprocess.run(
        [sys.executable, str(script), "check", "--tag", "v9.9.9"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "Release tag must equal v0.1.0" in result.stderr
    assert release.version(project) == "0.1.0"


def test_artifact_directory_rejects_unexpected_files(project):
    directory = project / "dist"
    directory.mkdir()
    (directory / "private.txt").write_text("synthetic")
    with pytest.raises(ValueError, match="exactly one wheel"):
        release.artifacts(project, directory, "0.1.0")


@pytest.fixture
def distributions(project):
    for name in ["desktop_tracing/__init__.py", "hooks/hooks.json", "scripts/hook.sh"]:
        path = project / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("synthetic fixture\n")
    directory = project / "dist"
    directory.mkdir()
    stem = "traceroot_desktop-0.1.0"
    info = stem + ".dist-info/"
    wheel = directory / (stem + "-py3-none-any.whl")
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "desktop_tracing/__init__.py", (project / "desktop_tracing/__init__.py").read_bytes()
        )
        for name in ["licenses/LICENSE", "WHEEL", "top_level.txt", "RECORD"]:
            archive.writestr(info + name, "synthetic fixture\n")
        archive.writestr(info + "METADATA", "Name: traceroot-desktop\nVersion: 0.1.0\n")
        archive.writestr(
            info + "entry_points.txt", "[console_scripts]\ntraceroot-cursor = desktop_tracing.cli:main\n"
        )
    sdist = directory / (stem + ".tar.gz")
    files = {
        str(p.relative_to(project)): p.read_bytes()
        for p in project.rglob("*")
        if p.is_file() and not p.is_relative_to(directory)
    }
    files["traceroot_desktop.egg-info/PKG-INFO"] = b"Name: traceroot-desktop\nVersion: 0.1.0\n"
    return project, directory, wheel, sdist, files


def write_source_archive(path, files):
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo("traceroot_desktop-0.1.0/" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def test_standard_setuptools_metadata_is_accepted(distributions):
    project, directory, _, sdist, files = distributions
    write_source_archive(sdist, files)
    release.artifacts(project, directory, "0.1.0")


@pytest.mark.parametrize("extra", [".env", "traceroot_desktop.egg-info/private.txt", "../escape.py"])
def test_source_archive_rejects_unexpected_files(distributions, extra):
    project, directory, _, sdist, files = distributions
    files[extra] = b"synthetic fixture"
    write_source_archive(sdist, files)
    with pytest.raises(ValueError):
        release.artifacts(project, directory, "0.1.0")


def test_wheel_rejects_unexpected_files(distributions):
    project, directory, wheel, sdist, files = distributions
    write_source_archive(sdist, files)
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("private.txt", "synthetic fixture")
    with pytest.raises(ValueError, match="Unexpected wheel contents"):
        release.artifacts(project, directory, "0.1.0")
