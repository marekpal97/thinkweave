"""``weave start``: a session for an agent that runs no hooks.

Each test runs the real command in its own process, on a throwaway vault with a
local bare remote. The process sees no harness and no user git config.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import thinkweave
from tests.conftest import Machine, read_jsonl, run_git, vault_note
from thinkweave.core.config import Config
from thinkweave.core.task_contract import _ROUND_CHECKERS
from thinkweave.core.vault import VaultManager, find_session_note_by_source, read_session_fm

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def laptop(laptop: Machine) -> Machine:
    laptop.env["THINKWEAVE_PROJECT"] = "demo"
    laptop.weave("index")
    return laptop


def key(output: str) -> str:
    return re.search(r"^Session: (\S+)$", output, re.MULTILINE)[1]


def note_of(machine: Machine, session: str) -> Path | None:
    return find_session_note_by_source(
        VaultManager(config=Config(vault_root=machine.vault)), session
    )


def hook(machine: Machine, event: str, **payload) -> dict:
    """Fire one hook the way a harness does; its reply."""
    done = subprocess.run(
        [sys.executable, "-m", "thinkweave.surfaces.hooks.handler", event],
        env=machine.env, input=json.dumps(payload), capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def rail(machine: Machine, tmp_path: Path, pin: str = "") -> Path:
    """A policy repo that this machine is set to, with a pin when given one."""
    repo = tmp_path / "home-repo"
    (repo / "thinkweave").mkdir(parents=True)
    (repo / "thinkweave" / "config.toml").touch()
    if pin:
        (repo / "thinkweave" / "weave-version").write_text(pin + "\n")
    run_git("init", "-q", cwd=repo)
    run_git("add", ".", cwd=repo)
    run_git("commit", "-qm", "x", cwd=repo)
    machine.env["THINKWEAVE_RSI_RAIL"] = str(repo)
    return repo


# --- The session it opens ---


def test_it_opens_a_session_that_names_the_product_and_model(laptop):
    session = key(laptop.weave("start", "--harness", "some-product", "--model", "m-1"))

    fields = read_session_fm(note_of(laptop, session))
    assert (fields["project"], fields["harness"], fields["model"]) == ("demo", "some-product", "m-1")
    assert fields["source_session"] == session
    assert fields["id"] in laptop.weave("search", "--type", "session")


def test_two_starts_in_one_thread_are_two_sessions(laptop):
    laptop.env["CODEX_THREAD_ID"] = "thread-1"
    first, second = key(laptop.weave("start")), key(laptop.weave("start"))

    assert len({first, second, "thread-1"}) == 3
    fields = read_session_fm(note_of(laptop, first))
    assert (fields["harness"], fields["harness_session"]) == ("codex", "thread-1")


def test_a_named_product_does_not_take_the_id_of_the_one_around_it(laptop):
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "outer"
    fields = read_session_fm(note_of(laptop, key(laptop.weave("start", "--harness", "codex"))))
    assert fields["harness"] == "codex"
    assert "harness_session" not in fields


def test_it_joins_the_session_that_hooks_opened(laptop, tmp_path):
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "hooked"
    hook(laptop, "session_start", session_id="hooked", source="startup", cwd=str(tmp_path))
    hook(laptop, "user_prompt_submit", session_id="hooked", prompt="hello", cwd=str(tmp_path))

    assert key(laptop.weave("start")) == "hooked"
    assert len(list(laptop.vault.glob("projects/demo/sessions/hooked*"))) == 1


def test_a_buffer_that_no_hook_wrote_is_not_a_hook_session(laptop):
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "thread"
    laptop.weave("task", "open", "--title", "A task", "--project", "demo")
    assert (laptop.vault / ".weave/buffer/thread.jsonl").exists()
    assert key(laptop.weave("start")) != "thread"


def test_it_records_what_the_session_began_from(pair, tmp_path):
    """The policy repo and the vault each by commit, and no hook that did not run."""
    laptop, _ = pair
    repo = rail(laptop, tmp_path)
    session = key(laptop.weave("start", "--harness", "claude-code", "--model", "m-1"))

    events = read_jsonl(laptop.vault / f".weave/buffer/{session}.jsonl")
    [stamp] = [e for e in events if e["type"] == "manifest"]
    assert stamp["vault"] == laptop.git("rev-parse", "HEAD")
    assert read_session_fm(note_of(laptop, session))["vault_commit"] == stamp["vault"]
    manifest = stamp["manifest"]
    assert manifest["rsi_rail"]["commit"] == run_git("rev-parse", "HEAD", cwd=repo)
    assert len(manifest["readers"]["thinkweave"]) == 40
    assert manifest["harness_settings"]["model"] == "m-1"
    assert manifest["hook_events"] == [] and "effective" not in manifest
    assert _ROUND_CHECKERS["manifest"](manifest, "manifest") == []


def test_a_policy_repo_without_a_commit_costs_the_record_not_the_session(laptop, tmp_path):
    shutil.rmtree(rail(laptop, tmp_path) / ".git")
    out = laptop.weave("start")
    assert "warning: the session does not name what it runs under" in out
    assert key(out)


def test_a_session_left_for_a_day_is_not_the_current_one(laptop):
    left = key(laptop.weave("start", "--harness", "some-product"))
    for path in (laptop.vault / ".weave/buffer").rglob(f"{left}*"):
        os.utime(path, (0, 0))
    current = key(laptop.weave("start", "--harness", "some-product"))

    laptop.weave("search", "zebra")
    laptop.weave("search", "quagga", "--session", left)
    logged = {
        s: [e["args"]["query"] for e in read_jsonl(laptop.vault / f".weave/buffer/{s}.jsonl")
            if e["type"] == "retrieval"]
        for s in (left, current)
    }
    assert logged == {left: ["quagga"], current: ["zebra"]}


# --- The context it prints ---


def test_it_serves_what_the_startup_hook_serves(laptop, tmp_path):
    laptop.weave("add", "Zebra plan", "--type", "decision", "--project", "demo")
    repo = rail(laptop, tmp_path)
    (repo / "thinkweave" / "config.toml").write_text(
        '[context.startup]\nsections = ["decisions", "header"]\n'
    )
    reply = hook(laptop, "session_start", session_id="h", source="startup", cwd=str(tmp_path))
    hooked = reply["hookSpecificOutput"]["additionalContext"]
    started = laptop.weave("start", "--harness", "claude-code").split("\n\n", 1)[1]

    def without_time(text: str) -> str:
        return re.sub(r"\d\d:\d\d UTC", "", text).strip()

    assert without_time(started) == without_time(hooked)
    assert "Zebra plan" in started


# --- Syncing ---


def test_it_pulls_and_builds_the_index_of_a_fresh_clone(pair, tmp_path):
    laptop, other = pair
    laptop.write("projects/demo/new.md", vault_note("n-0000000b", "Quagga herd"))
    laptop.weave("sync")

    out = other.weave("start", "--project", "demo")
    assert "1 file(s) pulled" in out
    assert "n-0000000b" in other.weave("search", "quagga")
    assert "n-00000001" in other.weave("search", "zebra")


def test_it_builds_the_index_when_there_is_nothing_to_pull(pair):
    _, other = pair
    assert "0 file(s) pulled" in other.weave("start", "--project", "demo")
    assert "n-00000001" in other.weave("search", "zebra")


def test_it_finishes_an_index_build_that_broke_off(pair):
    _, other = pair
    from thinkweave.core.indexer import Indexer

    empty = Indexer(config=Config(vault_root=other.vault))
    empty.db.execute("SELECT 1 FROM notes")
    empty.close()

    other.weave("start", "--project", "demo")
    assert "n-00000001" in other.weave("search", "zebra")


def _no_git(machine: Machine, remote: Path) -> None:
    machine.fake_git("exit 127")


def _no_network(machine: Machine, remote: Path) -> None:
    remote.rename(remote.with_name("gone"))


def _no_remote(machine: Machine, remote: Path) -> None:
    machine.git("remote", "remove", "origin")


@pytest.mark.parametrize(
    ("breaks", "says"),
    [
        (_no_git, "NOT up to date. git 2.38 or later is needed"),
        (_no_network, "NOT up to date. `git ls-remote` failed"),
        (_no_remote, "has no remote, so nothing was pulled"),
    ],
)
def test_a_vault_that_cannot_sync_still_gets_a_session(pair, remote, breaks, says):
    _, other = pair
    breaks(other, remote)
    out = other.weave("start", "--project", "demo")
    assert says in out
    assert note_of(other, key(out))


def test_a_vault_outside_git_gets_a_session_and_no_repository(laptop):
    out = laptop.weave("start")
    assert "not in git, so nothing was pulled" in out
    assert note_of(laptop, key(out))
    assert not (laptop.vault / ".git").exists()


def test_a_conflict_is_listed_and_the_session_opens(pair):
    laptop, other = pair
    for machine, text in ((laptop, "One"), (other, "Two")):
        machine.write("projects/demo/same.md", vault_note("n-0000000c", text))
    laptop.weave("sync")
    out = other.weave("start", "--project", "demo")
    assert "conflict: projects/demo/same.md" in out
    assert note_of(other, key(out))


# --- What stops it ---


def test_it_stops_at_another_version_than_the_home_repo_names(laptop, tmp_path):
    rail(laptop, tmp_path, pin="f" * 40)
    out = laptop.weave("start", fails=True)
    assert "f" * 40 in out
    assert run_git("rev-parse", "HEAD", cwd=REPO) in out
    assert not list((laptop.vault / ".weave").glob("buffer/*"))


def test_it_starts_at_the_version_the_home_repo_names(laptop, tmp_path):
    rail(laptop, tmp_path, pin=run_git("rev-parse", "HEAD", cwd=REPO))
    assert key(laptop.weave("start"))


def test_an_installed_copy_is_known_by_its_commit(laptop, tmp_path):
    """The package version is the same for many commits, so a pin that names
    it does not match either."""
    commit = "a" * 40
    site = tmp_path / "site-packages"
    shutil.copytree(Path(thinkweave.__file__).parent, site / "thinkweave")
    info = site / "thinkweave-9.9.9.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: thinkweave\nVersion: 9.9.9\n")
    laptop.env["PYTHONPATH"] = str(site)

    pin = rail(laptop, tmp_path, pin=commit) / "thinkweave" / "weave-version"
    assert f"this is weave 9.9.9, but {pin} names {commit}" in laptop.weave("start", fails=True)

    origin = {"url": "file:///x", "vcs_info": {"vcs": "git", "commit_id": commit}}
    (info / "direct_url.json").write_text(json.dumps(origin))
    assert key(laptop.weave("start"))
    pin.write_text("9.9.9\n")
    assert commit in laptop.weave("start", fails=True)


def test_the_home_repo_is_not_a_project(laptop, tmp_path, monkeypatch):
    repo = rail(laptop, tmp_path)
    del laptop.env["THINKWEAVE_PROJECT"]
    monkeypatch.chdir(repo)
    laptop.env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)

    assert "--project" in laptop.weave("start", fails=True)
    assert "Project: my_topic" in laptop.weave("start", "--project", "my-topic")


def test_the_vault_is_not_a_project(pair, monkeypatch):
    laptop, _ = pair
    del laptop.env["THINKWEAVE_PROJECT"]
    laptop.env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    monkeypatch.chdir(laptop.vault)
    assert "this folder is the vault" in laptop.weave("start", fails=True)
    # As in a vault that is not in git: the name of the folder itself.
    monkeypatch.chdir(laptop.vault / "projects" / "demo")
    assert "Project: demo" in laptop.weave("start")


def test_a_wrong_vault_path_is_not_made_into_a_vault(laptop, tmp_path):
    laptop.env["THINKWEAVE_VAULT"] = str(tmp_path / "nowhere")
    assert "there is no vault" in laptop.weave("start", fails=True)
    assert not (tmp_path / "nowhere").exists()


# --- A sync keeps the ledger of a session that is still open ---


def test_a_sync_copies_both_kinds_of_lines_and_keeps_the_buffer(pair, tmp_path):
    laptop, other = pair
    hook(
        laptop, "user_prompt_submit", session_id="live", prompt="Where is the zebra?",
        cwd=str(tmp_path / "demo"),
    )
    laptop.weave("search", "zebra", "--session", "live")
    buffer = laptop.vault / ".weave/buffer/live.jsonl"
    with open(buffer, "a", encoding="utf-8") as f:
        f.write('{"type": "prompt", "text": "cut o')
    before = buffer.read_text()
    laptop.weave("sync")
    laptop.weave("sync")

    assert buffer.read_text() == before
    other.weave("sync")
    folder = note_of(other, "live").parent
    prompts = [e["text"] for e in read_jsonl(folder / "events.jsonl") if e["type"] == "prompt"]
    assert prompts == ["Where is the zebra?"]
    assert [e["tool"] for e in read_jsonl(folder / "retrieval_log.jsonl")] == ["weave search"]
    # In both files on this machine, and listed once.
    assert laptop.weave("prompts", "--project", "demo").count("Where is the zebra?") == 1
