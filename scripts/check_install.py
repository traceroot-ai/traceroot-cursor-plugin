"""Smoke-test built distributions in separate runtimes with capture disabled."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def check(artifact: Path, uv: str) -> None:
    with tempfile.TemporaryDirectory(prefix="traceroot-install-") as directory:
        root = Path(directory)
        home = root / "home"
        home.mkdir()
        temporary = root / "tmp"
        temporary.mkdir()
        runtime = root / "runtime"
        env = {
            "HOME": str(home),
            "TMPDIR": str(temporary),
            "PATH": os.pathsep.join([str(Path(uv).parent), "/usr/bin", "/bin"]),
            "TRACEROOT_HOST_URL": "http://127.0.0.1:9",
        }

        def run(*command: str, text: str | None = None) -> str:
            return subprocess.run(
                command,
                input=text,
                text=True,
                check=True,
                capture_output=True,
                timeout=180,
                cwd=root,
                env=env,
            ).stdout

        run(uv, "venv", "--python", sys.executable, str(runtime))
        python = str(runtime / "bin/python")
        run(uv, "pip", "install", "--python", python, str(artifact))
        module = Path(
            run(python, "-I", "-c", "import traceroot_cursor; print(traceroot_cursor.__file__)").strip()
        )
        if not module.is_relative_to(runtime):
            raise ValueError("Imported adapter must come from the installed distribution")
        cli = str(runtime / "bin/traceroot-cursor")
        run(cli, "--help")
        hooks = home / ".cursor/hooks.json"
        hooks.parent.mkdir()
        foreign = {"version": 1, "example": "preserve", "hooks": {"preToolUse": [{"command": "true"}]}}
        hooks.write_text(json.dumps(foreign))
        for _ in range(2):
            run(cli, "install")
        installed = json.loads(hooks.read_text())
        if installed.get("example") != "preserve" or len(installed["hooks"]) != 7:
            raise ValueError("Installation must preserve settings and register seven events")
        if sum(map(len, installed["hooks"].values())) != 8:
            raise ValueError("Repeated install must preserve the foreign hook without duplicates")
        adapter_home = home / ".traceroot-cursor"
        if (adapter_home / "config.json").exists():
            raise ValueError("Installation must leave capture disabled")
        if (adapter_home / "python-path").read_text().strip() != python:
            raise ValueError("Installed runtime must be registered")
        if json.loads(run(cli, "hook", text='{"hook_event_name":"preToolUse"}')) != {
            "permission": "allow"
        }:
            raise ValueError("Disabled permission hook must allow the host to proceed")
        if not isinstance(json.loads(run(cli, "status")), dict):
            raise ValueError("Status must return diagnostic counters")
        run(cli, "uninstall")
        if json.loads(hooks.read_text()) != foreign:
            raise ValueError("Uninstall must preserve unrelated hooks and settings")
        if any((adapter_home / name).exists() for name in ("python-path", "config.json")):
            raise ValueError("Uninstall must remove owned runtime registration and configuration")
        print("Clean install/lifecycle verified: " + artifact.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    uv = shutil.which("uv")
    if uv is None:
        parser.error("uv must be installed")
    artifacts = sorted(p for p in args.directory.resolve().iterdir() if not p.name.startswith("."))
    if len(artifacts) != 2 or {p.suffix for p in artifacts} != {".whl", ".gz"}:
        parser.error("Expected a validated wheel and source archive")
    for artifact in artifacts:
        check(artifact, uv)


if __name__ == "__main__":
    main()
