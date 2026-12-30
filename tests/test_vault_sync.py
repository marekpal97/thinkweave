"""The vault in git: ``weave sync setup`` and ``weave sync``.

Each test runs the real ``weave`` command in its own process, on a throwaway
vault with a local bare remote, and checks what git and ``weave search`` then
see. The process gets no git identity and no user git config, as in a fresh
container.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import run_git

LIMIT = 100 * 1024 * 1024


class Machine:
    """One computer: its own home and its own copy of the vault."""

    def __init__(self, root: Path):
        self.vault = root / "vault"
        self.bin = root / "bin"
        self.bin.mkdir(parents=True)
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "xdg"),
            "GIT_CONFIG_GLOBAL": str(root / "no-gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "THINKWEAVE_VAULT": str(self.vault),
        }

    def start(self, *args: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-m", "thinkweave", *args],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def weave(self, *args: str, fails: bool = False) -> str:
        """Everything the command printed; its exit code must fit ``fails``."""
        process = self.start(*args)
        out, err = process.communicate(timeout=120)
        assert (process.returncode != 0) is fails, out + err
        return out + err

    def git(self, *args: str) -> str:
        return run_git(*args, cwd=self.vault)

    def tracked(self) -> list[str]:
        return self.git("ls-files").splitlines()

    def write(self, name: str, text: str) -> Path:
        path = self.vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def fake_git(self, script: str) -> None:
        """Put a ``git`` on the PATH that runs ``script``; $REAL is the real one."""
        shim = self.bin / "git"
        shim.write_text(f"#!/bin/sh\nREAL={shutil.which('git')}\n{script}\n")
        shim.chmod(0o755)


SESSION = "projects/demo/sessions/s1-2026-12-30"


def note(note_id: str, text: str) -> str:
    return (
        f"---\ntype: note\nid: {note_id}\ndate: 2026-12-30\nproject: demo\n"
        f"concepts: [git]\n---\n\n# {text}\n"
    )


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    run_git("init", "-q", "--bare", "-b", "main", "remote.git", cwd=tmp_path)
    return tmp_path / "remote.git"


@pytest.fixture
def laptop(tmp_path: Path) -> Machine:
    """A machine with a generated vault that is not in git yet."""
    machine = Machine(tmp_path / "laptop")
    machine.vault.mkdir()
    machine.weave("init")
    machine.write(f"{SESSION}/session.md", note("ses-00000001", "A session"))
    machine.write(f"{SESSION}/found.md", note("n-00000001", "Zebra migration"))
    for ledger in (f"{SESSION}/events.jsonl", f"{SESSION}/retrieval_log.jsonl", "verdicts.jsonl"):
        machine.write(ledger, '{"n": 1}\n')
    return machine


@pytest.fixture
def pair(tmp_path: Path, laptop: Machine, remote: Path) -> tuple[Machine, Machine]:
    """The laptop, synced, and a second machine that works from a clone."""
    laptop.weave("sync", "setup", "--remote", str(remote))
    laptop.weave("sync")
    other = Machine(tmp_path / "other")
    run_git("clone", "-q", str(remote), str(other.vault), cwd=tmp_path)
    return laptop, other


def head(remote: Path) -> str:
    return run_git("rev-parse", "main", cwd=remote)


# --- Setup, and what is tracked ---


def test_a_clone_indexes_clean_and_finds_the_note(pair):
    _, other = pair
    other.weave("index")

    assert "n-00000001" in other.weave("search", "zebra")
    assert other.git("status", "--porcelain") == ""


def test_the_ledger_is_tracked_and_machine_state_is_not(laptop):
    # A user's own rule may not drop the ledger.
    laptop.write(".gitignore", "*.jsonl\n")
    ignored = [
        ".weave/index.db", ".weave/hooks.log", ".weave/maintenance.jsonl",
        ".weave/buffer/events.jsonl", ".obsidian/workspace.json", ".trash/old.md",
        ".env", "THEMES.md", "projects/demo/DECISIONS.md", "projects/demo/BACKLOG.md",
    ]
    for name in ignored:
        laptop.write(name, "x\n")
    laptop.write("projects/demo/STATE.md", "x\n")

    laptop.weave("sync", "setup")
    laptop.weave("sync")

    tracked = set(laptop.tracked())
    assert not tracked & set(ignored)
    assert {
        f"{SESSION}/events.jsonl", f"{SESSION}/retrieval_log.jsonl", "verdicts.jsonl",
        "projects/demo/STATE.md",
    } <= tracked
    assert laptop.git("status", "--porcelain") == ""


def test_renamed_landing_files_are_ignored_under_their_own_name(laptop):
    laptop.write("config/sources.yaml", "landing_files:\n  decisions: Ledger.md\n")
    laptop.write("projects/demo/Ledger.md", "x\n")
    laptop.weave("sync", "setup")
    laptop.weave("sync")
    assert "projects/demo/Ledger.md" not in laptop.tracked()


def test_a_weave_dir_inside_the_vault_is_ignored(laptop, remote, tmp_path):
    laptop.write("config/config.toml", 'weave_dir = "state"\n')
    laptop.weave("index")
    assert (laptop.vault / "state" / "index.db").exists()
    laptop.weave("sync", "setup", "--remote", str(remote))
    laptop.weave("sync")
    assert not [p for p in laptop.tracked() if p.startswith("state/")]

    other = Machine(tmp_path / "other")
    run_git("clone", "-q", str(remote), str(other.vault), cwd=tmp_path)
    other.weave("index")
    assert other.git("status", "--porcelain") == ""


def test_imported_conversations_stay_out_wherever_they_are(laptop):
    batch = "---\ntype: source\nid: src-1\nsource_type: conversation\nimported_from: chatgpt\n---\n\nx\n"
    inline = '---\ntype: source\nid: src-2\nsource_type: "chatgpt"\nchatgpt_id: abc\n---\n\nx\n'
    laptop.write("sources/conversations/a [draft].md", batch)
    laptop.write("sources/other/b.md", inline)
    laptop.write("sources/articles/about.md", note("src-3", "An article about chatgpt"))

    assert "conversations kept out of git: 2" in laptop.weave("sync", "setup")
    laptop.weave("sync")
    # One that is imported after the setup stays out too.
    laptop.write("sources/conversations/later.md", batch)
    laptop.weave("sync")

    sources = [p for p in laptop.tracked() if p.startswith("sources/")]
    assert sources == ["sources/articles/about.md"]


def test_setup_twice_changes_nothing(pair):
    laptop, _ = pair
    laptop.weave("sync", "setup")
    assert laptop.git("status", "--porcelain") == ""


def test_setup_reports_tracked_files_that_a_rule_ignores(laptop):
    run_git("init", "-q", "-b", "main", cwd=laptop.vault)
    laptop.write("THEMES.md", "x\n")
    laptop.git("add", "THEMES.md")
    assert "THEMES.md" in laptop.weave("sync", "setup")


# --- Two machines ---


def test_changes_from_both_machines_reach_both(pair):
    laptop, other = pair
    laptop.write(f"{SESSION}/from-laptop.md", note("n-00000002", "Laptop"))
    laptop.write("verdicts.jsonl", '{"n": 1}\n{"from": "laptop"}\n')
    other.write(f"{SESSION}/from-other.md", note("n-00000003", "Other"))
    other.write("verdicts.jsonl", '{"n": 1}\n{"from": "other"}\n')

    laptop.weave("sync")
    other.weave("sync")
    laptop.weave("sync")

    for machine in pair:
        assert (machine.vault / SESSION / "from-laptop.md").exists()
        assert (machine.vault / SESSION / "from-other.md").exists()
        lines = (machine.vault / "verdicts.jsonl").read_text().splitlines()
        assert sorted(lines) == ['{"from": "laptop"}', '{"from": "other"}', '{"n": 1}']


def test_a_conflict_changes_neither_main_nor_the_files(pair, remote):
    laptop, other = pair
    laptop.write(f"{SESSION}/found.md", note("n-00000001", "Laptop title"))
    laptop.weave("sync")
    mine = other.write(f"{SESSION}/found.md", note("n-00000001", "Other title"))
    pushed = head(remote)

    out = other.weave("sync", fails=True)

    assert f"conflict: {SESSION}/found.md" in out
    assert head(remote) == pushed
    assert mine.read_text() == note("n-00000001", "Other title")
    assert other.git("status", "--porcelain") == ""


def test_a_conflict_resolved_by_hand_syncs(pair):
    laptop, other = pair
    laptop.write(f"{SESSION}/found.md", note("n-00000001", "Laptop title"))
    laptop.weave("sync")
    other.write(f"{SESSION}/found.md", note("n-00000001", "Other title"))
    other.weave("sync", fails=True)
    subprocess.run(["git", "merge", "-q", "origin/main"], cwd=other.vault, capture_output=True)

    # Conflict markers are never committed.
    assert "not finished" in other.weave("sync", fails=True)
    other.write(f"{SESSION}/found.md", note("n-00000001", "Both titles"))
    other.git("add", "-A")
    other.weave("sync")
    laptop.weave("sync")

    assert "Both titles" in (laptop.vault / SESSION / "found.md").read_text()


def test_a_file_written_during_the_merge_is_kept(pair):
    laptop, other = pair
    laptop.write("verdicts.jsonl", '{"n": 1}\n{"from": "laptop"}\n')
    laptop.weave("sync")
    other.write(f"{SESSION}/from-other.md", note("n-00000003", "Other"))
    live = other.vault / "verdicts.jsonl"
    # A session appends to the ledger once, while the merge runs.
    other.fake_git(
        f"case \"$*\" in *merge-tree*) [ -e '{other.bin}/done' ] || "
        f"{{ touch '{other.bin}/done'; echo '{{\"from\": \"live\"}}' >> '{live}'; }};; esac\n"
        'exec "$REAL" "$@"'
    )

    other.weave("sync")

    lines = sorted(live.read_text().splitlines())
    assert lines == ['{"from": "laptop"}', '{"from": "live"}', '{"n": 1}']
    laptop.weave("sync")
    assert sorted((laptop.vault / "verdicts.jsonl").read_text().splitlines()) == lines


def test_syncs_at_the_same_time_all_arrive(pair, remote):
    laptop, other = pair
    running = []
    for i, machine in enumerate((laptop, other, laptop, other)):
        machine.write(f"{SESSION}/at-once-{i}.md", note(f"n-0000010{i}", f"At once {i}"))
        running.append(machine.start("sync"))
    for process in running:
        out, err = process.communicate(timeout=120)
        assert process.returncode == 0, out + err

    files = run_git("ls-tree", "-r", "--name-only", "main", cwd=remote)
    assert all(f"at-once-{i}.md" in files for i in range(4))


# --- When a sync cannot finish ---


def test_offline_work_goes_out_with_the_next_sync(pair, remote):
    laptop, _ = pair
    away = remote.with_name("away.git")
    remote.rename(away)
    laptop.write(f"{SESSION}/offline.md", note("n-00000004", "Offline"))
    assert "next sync" in laptop.weave("sync", fails=True)

    away.rename(remote)
    laptop.weave("sync")
    assert "offline.md" in run_git("ls-tree", "-r", "--name-only", "main", cwd=remote)


def test_a_file_github_refuses_is_named_before_the_first_push(laptop, remote):
    big = laptop.write("sources/big.bin", "")
    os.truncate(big, LIMIT + 1)

    assert "sources/big.bin" in laptop.weave("sync", "setup", "--remote", str(remote))
    assert "sources/big.bin" in laptop.weave("sync", fails=True)
    assert run_git("branch", "--list", cwd=remote) == ""

    big.unlink()
    laptop.weave("sync")
    assert run_git("branch", "--list", cwd=remote)


def test_a_large_file_in_an_unpushed_commit_is_named(laptop, remote):
    laptop.weave("sync", "setup")
    big = laptop.write("sources/big.bin", "")
    os.truncate(big, LIMIT + 1)
    laptop.weave("sync")  # no remote yet, so no limit applies
    big.unlink()
    laptop.weave("sync", "setup", "--remote", str(remote))

    assert "sources/big.bin" in laptop.weave("sync", fails=True)
    assert run_git("branch", "--list", cwd=remote) == ""


def test_an_old_git_is_named_with_the_version_needed(laptop):
    laptop.fake_git('echo "git version 2.34.1"')
    out = laptop.weave("sync", "setup", fails=True)
    assert "2.38" in out and "2.34.1" in out


# --- A vault that is not in git ---


def test_a_plain_vault_runs_no_git(laptop):
    calls = laptop.bin / "calls"
    laptop.fake_git(f'echo "$*" >> "{calls}"\nexec "$REAL" "$@"')
    laptop.weave("index")
    assert "n-00000001" in laptop.weave("search", "zebra")
    assert "weave sync setup" in laptop.weave("sync", fails=True)
    assert not calls.exists()
    assert not (laptop.vault / ".git").exists()


def test_a_vault_inside_another_repository_is_not_a_git_vault(laptop):
    outer = laptop.vault.parent
    run_git("init", "-q", "-b", "main", cwd=outer)
    assert "not a git repository" in laptop.weave("sync", fails=True)
    assert run_git("ls-files", cwd=outer) == ""
