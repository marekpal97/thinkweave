"""The vault in git: ``weave sync setup`` and ``weave sync``.

Each test runs the real ``weave`` command in its own process, on a throwaway
vault with a local bare remote, and checks what git and ``weave search`` then
see. The process gets no git identity and no user git config, as in a fresh
container.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys

import pytest

from tests.conftest import SESSION, Machine, run_git, vault_note as note

LIMIT = 100 * 1024 * 1024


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


def test_a_file_written_during_the_merge_is_kept(pair):
    laptop, other = pair
    laptop.write("verdicts.jsonl", '{"n": 1}\n{"from": "laptop"}\n')
    laptop.weave("sync")
    other.write(f"{SESSION}/from-other.md", note("n-00000003", "Other"))
    live = other.vault / "verdicts.jsonl"
    # A session appends to the ledger once, while the merge runs.
    other.fake_git(
        f"case \"$*\" in *write-tree*) [ -e '{other.bin}/done' ] || "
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


def test_a_repository_inside_the_vault_is_named(pair):
    laptop, _ = pair
    laptop.write("projects/demo/clone/x.md", "x\n")
    run_git("init", "-q", str(laptop.vault / "projects/demo/clone"), cwd=laptop.vault)
    laptop.write(f"{SESSION}/more.md", note("n-00000005", "More"))
    for committed in (1, 0):
        out = laptop.weave("sync")
        assert f"Committed: {committed}" in out and "not saved: projects/demo/clone/" in out
    assert "not saved: projects/demo/clone/" in laptop.weave("start", "--project", "demo")
    assert f"{SESSION}/more.md" in laptop.tracked()


def test_a_clone_of_one_other_branch_reaches_main_as_the_message_says(pair, remote, tmp_path):
    laptop, _ = pair
    run_git("branch", "topic", "main", cwd=remote)
    third = Machine(tmp_path / "third")
    run_git(
        "clone", "-q", "--single-branch", "-b", "topic", remote.as_uri(), str(third.vault),
        cwd=tmp_path,
    )
    out = third.weave("sync", fails=True)
    for command in re.findall(r"`(git [^`]+)`", out):
        subprocess.run(command, shell=True, cwd=third.vault, check=True)
    laptop.write(f"{SESSION}/more.md", note("n-00000005", "More"))
    laptop.weave("sync")

    third.weave("sync")
    assert (third.vault / SESSION / "more.md").exists()


# --- A remote whose history is not ours ---


def rewrite(remote, tmp_path, *, root: bool) -> None:
    """Take found.md out of the remote's history, as after a leak."""
    clone = tmp_path / "rewriter"
    run_git("clone", "-q", str(remote), str(clone), cwd=tmp_path)
    identity = ("-c", "user.name=x", "-c", "user.email=x@x")
    if root:
        run_git("checkout", "-q", "--orphan", "clean", cwd=clone)
    else:
        run_git("reset", "-q", "--soft", "HEAD~1", cwd=clone)
    run_git("rm", "-qf", f"{SESSION}/secret.md", cwd=clone)
    run_git(*identity, "commit", "-q", "--allow-empty", "-m", "clean", cwd=clone)
    run_git("push", "-qf", "origin", "HEAD:main", cwd=clone)


@pytest.mark.parametrize("root", [True, False])
@pytest.mark.parametrize("fetched_by_hand", [True, False])
def test_history_that_was_taken_out_is_not_pushed_back(pair, remote, tmp_path, root, fetched_by_hand):
    laptop, other = pair
    laptop.write(f"{SESSION}/secret.md", note("n-00000005", "Secret"))
    laptop.weave("sync")
    other.weave("sync")
    rewrite(remote, tmp_path, root=root)
    main = run_git("rev-parse", "main", cwd=remote)
    other.write(f"{SESSION}/mine.md", note("n-00000006", "Mine"))
    if fetched_by_hand:
        other.git("fetch", "-q")

    for _ in range(2):  # and it does not wear off
        assert "was rewritten" in other.weave("sync", fails=True)
    assert run_git("for-each-ref", "--format=%(refname) %(objectname)", cwd=remote) == (
        f"refs/heads/main {main}"
    )
    # The command that the message names lists what is only here.
    assert "mine.md" in other.git("diff", "--stat", "refs/weave/remote", "main")


def test_a_vault_with_a_history_of_its_own_is_told_to_clone(pair, remote, tmp_path):
    third = Machine(tmp_path / "third")
    third.vault.mkdir()
    third.weave("init")
    third.weave("sync", "setup", "--remote", str(remote))
    main = run_git("rev-parse", "main", cwd=remote)
    out = third.weave("sync", fails=True)
    assert "no common history" in out and "Clone the remote" in out
    assert run_git("branch", "--format=%(objectname)", cwd=remote) == main


# --- When a sync dies ---

# weave, killed as it moves its n-th file into place.
DIES = """
import os, signal, sys
left, real = int(sys.argv[1]), os.replace
def replace(*args, **kwargs):
    global left
    left -= "weave-move" in str(args[0])
    if left < 0:
        os.kill(os.getpid(), signal.SIGKILL)
    return real(*args, **kwargs)
os.replace = replace
from thinkweave.surfaces.cli import main
main(sys.argv[2:])
"""


def dies(machine: Machine, after: int, *args: str) -> None:
    done = subprocess.run([sys.executable, "-c", DIES, str(after), *args], env=machine.env)
    assert done.returncode == -signal.SIGKILL


@pytest.fixture
def half_moved(pair):
    """The other machine died with two of six files moved, and it has work of
    its own. Its files m0 and m1 are new, the rest old."""
    laptop, other = pair
    for i in range(6):
        laptop.write(f"{SESSION}/m{i}.md", note(f"n-0000010{i}", f"M{i}") + "\nold\n\nend\n")
    laptop.write(f"{SESSION}/gone.md", note("n-00000200", "Gone"))
    laptop.weave("sync")
    other.weave("sync")
    for i in range(6):
        laptop.write(f"{SESSION}/m{i}.md", note(f"n-0000010{i}", f"M{i}") + "\nnew\n\nend\n")
    (laptop.vault / SESSION / "gone.md").unlink()
    laptop.weave("sync")
    other.write(f"{SESSION}/mine.md", note("n-00000300", "Mine"))
    dies(other, 2, "sync")
    assert (other.vault / ".git/index.lock").exists()
    assert "\nnew\n" in (other.vault / SESSION / "m1.md").read_text()
    assert "\nold\n" in (other.vault / SESSION / "m2.md").read_text()
    return pair


def settled(pair) -> None:
    laptop, other = pair
    laptop.weave("sync")
    for machine in pair:
        for i in range(6):
            assert "\nnew\n" in (machine.vault / SESSION / f"m{i}.md").read_text()
        assert not (machine.vault / SESSION / "gone.md").exists()
        assert (machine.vault / SESSION / "mine.md").exists()
        assert machine.git("status", "--porcelain") == ""
    assert laptop.git("rev-parse", "main") == other.git("rev-parse", "main")
    assert not (other.vault / ".git/index.lock").exists()
    assert not (other.vault / ".git/weave-move").exists()


def test_a_sync_that_died_is_undone_by_the_next(half_moved):
    half_moved[1].weave("sync")
    settled(half_moved)


@pytest.mark.parametrize("after", [0, 1])
def test_a_recovery_that_died_is_taken_up_again(half_moved, after):
    dies(half_moved[1], after, "sync")
    half_moved[1].weave("sync")
    settled(half_moved)


@pytest.mark.parametrize("name", ["m0.md", "m4.md"])
def test_an_edit_made_after_a_death_survives(half_moved, name):
    """In a file that had moved, and in one that had not."""
    other = half_moved[1]
    path = other.vault / SESSION / name
    path.write_text(path.read_text().replace("end", "by a person"))
    other.weave("sync")
    settled(half_moved)
    for machine in half_moved:
        assert "by a person" in (machine.vault / SESSION / name).read_text()


def test_a_session_start_undoes_a_dead_sync_too(half_moved, tmp_path):
    other = half_moved[1]
    other.hook("session_start", session_id="hooked", source="startup", cwd=str(tmp_path))
    assert "\nold\n" in (other.vault / SESSION / "m0.md").read_text()
    assert not (other.vault / ".git/index.lock").exists()
    other.weave("sync")
    settled(half_moved)


def test_a_lock_that_git_left_is_not_removed(pair):
    _, other = pair
    lock = other.write(".git/index.lock", "")
    other.write(f"{SESSION}/more.md", note("n-00000005", "More"))
    assert "index.lock" in other.weave("sync", fails=True)
    assert lock.exists()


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
