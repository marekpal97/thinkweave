"""Sync in local work: a session start with hooks pulls, a wrap pushes, a job syncs.

Each test runs the real hook and the real command on two clones of a local bare
remote.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time

import pytest

from tests.conftest import SESSION, Machine, read_jsonl, vault_note
from thinkweave.core import harness

NEWS = "projects/demo/news.md"
# A remote that takes the connection and never answers.
SILENT = 'case "$*" in *ls-remote*|*fetch*|*push*) exec sleep 60;; esac\nexec "$REAL" "$@"'


@pytest.fixture
def pair(pair: tuple[Machine, Machine]) -> tuple[Machine, Machine]:
    for machine in pair:
        machine.env["THINKWEAVE_PROJECT"] = "demo"
        machine.weave("index")
    return pair


def start(machine: Machine, session: str = "s", *, source: str = "startup", product: str = "") -> str:
    """Fire the start hook as ``product`` does; the context it returns."""
    reply = machine.hook(
        "session_start", *(["--harness", product] if product else []),
        session_id=session, source=source, cwd=str(machine.vault.parent),
    )
    assert "systemMessage" not in reply
    return reply.get("hookSpecificOutput", {}).get("additionalContext", "")


def work_and_wrap(machine: Machine, session: str, title: str) -> str:
    """One recorded session that saves one insight; what the wrap printed."""
    start(machine, session)
    machine.hook(
        "user_prompt_submit", session_id=session, prompt=f"Tell me about {title}",
        cwd=str(machine.vault.parent),
    )
    found = machine.vault.parent / f"{session}.json"
    found.write_text(json.dumps({"summary": f"On {title}.", "insights": [
        {"title": title, "body": "Seen twice.", "concepts": ["git", "testing"]}
    ]}))
    machine.weave("extract", str(found), "--session", session)
    return machine.weave("wrap-finalize", session)


def hooks_log(machine: Machine) -> str:
    log = machine.vault / ".weave/hooks.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def news(machine: Machine, text: str = "Quagga returns") -> None:
    """A note that ``machine`` puts on the remote."""
    machine.write(NEWS, vault_note("n-0000000e", text))
    machine.weave("sync")


# --- A start pulls, a wrap pushes ---


def test_a_session_finds_what_another_machine_wrapped(pair):
    laptop, other = pair
    work_and_wrap(laptop, "first", "Okapi habits")

    assert "Okapi habits" in start(other)
    assert "Okapi habits" in other.weave("search", "okapi")
    assert other.git("rev-parse", "HEAD") == laptop.git("rev-parse", "HEAD")
    assert "not pulled" not in hooks_log(other)


def test_a_start_takes_changes_and_removals_and_keeps_local_edits(pair):
    laptop, other = pair
    (laptop.vault / SESSION / "found.md").unlink()
    news(laptop)
    other.write("projects/demo/mine.md", vault_note("n-0000000f", "Edited in Obsidian"))
    ledger = other.write("verdicts.jsonl", '{"n": 1}\n{"n": 2}\n')
    start(other)

    assert (other.vault / NEWS).exists()
    assert not (other.vault / SESSION / "found.md").exists()
    assert len(read_jsonl(ledger)) == 2
    assert "Zebra" not in other.weave("search", "zebra")
    # The edits were not committed by the start, and go out with the next sync.
    assert "mine.md" in other.git("status", "--porcelain", "-uall")
    other.weave("sync")
    laptop.weave("sync")
    assert (laptop.vault / "projects/demo/mine.md").exists()


def test_the_startup_context_does_not_depend_on_git(laptop, remote):
    laptop.env["THINKWEAVE_PROJECT"] = "demo"
    laptop.weave("index")
    plain = start(laptop, "one")
    laptop.weave("sync", "setup", "--remote", str(remote))
    laptop.weave("sync")

    def undated(text: str) -> str:
        return re.sub(r"\d\d:\d\d", "", text)

    assert "2 notes" in plain
    assert undated(start(laptop, "two")) == undated(plain)


def test_a_vault_outside_git_runs_no_git(laptop):
    laptop.weave("index")
    laptop.fake_git('echo "$@" >> "$HOME.git"\nexec "$REAL" "$@"')
    start(laptop)
    calls = laptop.vault.parent / "home.git"
    assert not calls.exists() or "fetch" not in calls.read_text()


@pytest.mark.parametrize("source", ["resume", "compact"])
def test_a_session_that_goes_on_does_not_pull(pair, source):
    laptop, other = pair
    news(laptop)
    start(other, source=source)
    assert not (other.vault / NEWS).exists()


# --- What does not fit is left to the next sync ---


@pytest.mark.parametrize("product", ["", "opencode"])
def test_a_remote_that_does_not_answer_costs_a_start_its_limit(pair, product):
    laptop, _ = pair
    laptop.fake_git(SILENT)
    began = time.monotonic()
    assert "2 notes" in start(laptop, product=product)
    budget = harness.lookup(product or "opencode").hook_budget_ms["SessionStart"] / 1000
    # Claude Code waits five minutes; there our own limit holds.
    assert time.monotonic() - began < (budget if product else 12)
    assert "the vault was not pulled" in hooks_log(laptop)


def test_a_lower_budget_shortens_the_pull(pair):
    laptop, _ = pair
    laptop.write("config/config.toml", "[hooks.budget_ms]\nSessionStart = 1000\n")
    laptop.fake_git(SILENT)
    start(laptop)
    assert "no time is left for it" in hooks_log(laptop)


def test_a_large_pull_is_left_whole_to_the_next_sync(pair):
    laptop, other = pair
    for n in range(3000):
        laptop.write(f"projects/demo/many/{n}.md", vault_note(f"n-1{n:07x}", f"Note {n}"))
    laptop.weave("sync")
    before = other.git("rev-parse", "HEAD")
    start(other)

    assert "do not fit in the time" in hooks_log(other)
    assert other.git("rev-parse", "HEAD") == before
    assert other.git("status", "--porcelain") == ""
    other.weave("sync")
    assert (other.vault / "projects/demo/many/2999.md").exists()


def test_a_file_changed_on_both_sides_is_left_to_the_next_sync(pair):
    laptop, other = pair
    laptop.write("verdicts.jsonl", '{"n": 1}\n{"n": 2}\n')
    news(laptop)
    ledger = other.write("verdicts.jsonl", '{"n": 1}\n{"n": 3}\n')
    start(other)

    assert "the vault was not pulled" in hooks_log(other)
    assert not (other.vault / NEWS).exists()
    assert ledger.read_text() == '{"n": 1}\n{"n": 3}\n'
    other.weave("sync")
    assert (other.vault / NEWS).exists()
    assert sorted(row["n"] for row in read_jsonl(ledger)) == [1, 2, 3]


@pytest.mark.parametrize("product", ["claude-code", "codex", "pi", "opencode"])
def test_a_remote_that_takes_a_second_is_pulled(pair, product):
    laptop, other = pair
    news(laptop)
    other.fake_git('case "$*" in *" fetch "*) sleep 1;; esac\nexec "$REAL" "$@"')
    start(other, product=product)
    assert (other.vault / NEWS).exists(), hooks_log(other)


@pytest.mark.parametrize("moved_to", ["projects/demo/moved.md", ""])
def test_a_start_does_not_undo_a_move_or_removal(pair, moved_to):
    laptop, other = pair
    news(laptop)
    other.weave("sync")
    news(laptop, "Quagga returns again")
    text = (other.vault / NEWS).read_text()
    (other.vault / NEWS).unlink()
    if moved_to:
        other.write(moved_to, text)
    start(other)

    assert f"{NEWS} is gone here and changed on the remote" in hooks_log(other)
    assert not (other.vault / NEWS).exists()
    assert f"conflict: {NEWS}" in other.weave("sync", fails=True)


def test_files_that_a_sparse_checkout_leaves_out_do_not_stop_a_sync(pair):
    laptop, other = pair
    news(laptop)
    other.weave("sync")
    other.git("sparse-checkout", "set", "--no-cone", "/*", f"!/{NEWS}")
    news(laptop, "Quagga returns again")
    other.weave("sync")

    assert not (other.vault / NEWS).exists()
    assert "returns again" in other.git("show", f"HEAD:{NEWS}")


def test_an_index_in_use_does_not_hold_a_start(pair):
    laptop, other = pair
    news(laptop)
    writer = sqlite3.connect(other.vault / ".weave/index.db", isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    began = time.monotonic()
    start(other, product="opencode")
    # A command would wait 30 seconds for the index.
    budget = harness.lookup("opencode").hook_budget_ms["SessionStart"] / 1000
    assert time.monotonic() - began < budget
    assert (other.vault / NEWS).exists()
    writer.close()
    other.weave("sync")
    assert "Quagga" in other.weave("search", "quagga")


def test_commits_of_its_own_are_left_to_the_next_sync(pair):
    laptop, other = pair
    news(laptop)
    other.write("projects/demo/mine.md", vault_note("n-0000000f", "Mine"))
    other.git("add", ".")
    other.git("-c", "user.name=x", "-c", "user.email=x", "commit", "-qm", "mine")
    start(other)

    assert "commits of its own to merge" in hooks_log(other)
    other.weave("sync")
    assert (other.vault / NEWS).exists()


# --- A wrap without the remote, and beside a job ---


def test_a_wrap_ends_when_the_remote_does_not_answer(pair):
    laptop, other = pair
    laptop.fake_git(SILENT.replace("*fetch*|", ""))
    began = time.monotonic()
    out = work_and_wrap(laptop, "offline", "Okapi habits")
    assert time.monotonic() - began < 35
    assert "NOT synced" in out

    laptop.fake_git('exec "$REAL" "$@"')
    laptop.weave("sync")
    start(other)
    assert "Okapi habits" in other.weave("search", "okapi")


def test_a_job_and_a_wrap_sync_at_the_same_moment(pair):
    laptop, other = pair
    # Slow enough that the two overlap.
    laptop.fake_git('case "$*" in *fetch*) sleep 1;; esac\nexec "$REAL" "$@"')
    news(other)
    laptop.write("projects/demo/job.md", vault_note("n-0000000d", "Written by a job"))
    job = laptop.start("sync")
    out = work_and_wrap(laptop, "beside", "Okapi habits")
    _, err = job.communicate(timeout=60)

    assert job.returncode == 0, err
    assert "level with the remote" in out
    other.weave("sync")
    for word in ("job", "okapi"):
        assert "n-" in other.weave("search", word)
    assert (laptop.vault / NEWS).exists()
