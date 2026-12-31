"""An installed copy can wrap: what the checkout keeps at the repo root is in
the wheel too. Each test runs a wheel in a clean venv, away from the checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import init_repo

REPO = Path(__file__).resolve().parent.parent
UV = shutil.which("uv")
pytestmark = pytest.mark.skipif(UV is None, reason="needs uv to build and install a wheel")


@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> Path:
    """The bin folder of a venv that holds only the wheel."""
    root = tmp_path_factory.mktemp("installed")
    for command in (
        ["build", "-q", "--wheel", "-o", str(root / "dist"), str(REPO)],
        ["venv", "-q", str(root / "venv")],
        ["pip", "install", "-q", "--python", str(root / "venv"), "WHEEL"],
    ):
        wheel = [str(p) for p in (root / "dist").glob("*.whl")]
        args = [part for c in command for part in (wheel if c == "WHEEL" else [c])]
        done = subprocess.run([UV, *args], cwd=root, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    return next(p for p in (root / "venv" / "bin", root / "venv" / "Scripts") if p.is_dir())


def run(installed: Path, tmp_path: Path, name: str, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"), "THINKWEAVE_VAULT": str(tmp_path / "vault"),
    }
    done = subprocess.run(
        [str(installed / name), *args], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_the_wrap_text_ships_and_prints_in_full(installed, tmp_path):
    printed = run(installed, tmp_path, "weave", "skill", "show", "wrap", "--full")
    assert printed.strip() == (REPO / "commands" / "wrap.md").read_text(encoding="utf-8").strip()


def test_no_hook_is_wired_to_a_launcher_that_did_not_ship(installed, tmp_path):
    code = (
        "from thinkweave.surfaces.hooks.install import _build_installed_settings as build\n"
        "try: build({})\n"
        "except FileNotFoundError as e: print(e)"
    )
    assert "must be installed from a thinkweave repo checkout" in run(
        installed, tmp_path, "python", "-c", code
    )


def test_the_manifest_of_a_hooked_session_is_complete(installed, tmp_path):
    rail = init_repo(tmp_path / "rail")
    code = (
        "import sys, json; from pathlib import Path;"
        "from thinkweave.core import config, manifest;"
        "cfg = config.Config(vault_root=Path('v'), rsi_rail=Path(sys.argv[1]));"
        "m = manifest.collect(cfg, 'claude-code');"
        "print(manifest.__file__, m['rsi_rail']['commit'], 'UserPromptSubmit' in m['hook_events'])"
    )
    where, commit, hooked = run(installed, tmp_path, "python", "-c", code, str(rail)).split()
    assert "site-packages" in where
    assert (len(commit), hooked) == (40, "True")
