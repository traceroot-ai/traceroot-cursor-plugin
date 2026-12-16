import importlib.util
import json
import subprocess
import sys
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
