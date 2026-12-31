"""Two machines change one vault, and both changes survive ``weave sync``.

The rules for one task note are tested on ``merge_task_notes``. Everything
else runs the real ``weave`` command on two clones of a local bare remote.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time

import pytest

from tests.conftest import SESSION, read_jsonl, run_git, vault_note
from thinkweave.core.task_contract import validate_task_note
from thinkweave.core.vault import parse_frontmatter, render_frontmatter
from thinkweave.operations.tasks import merge_task_notes

TASK = f"{SESSION}/tsk-0000000a.md"


def stint(value: str, *, kind: str = "note", **fields) -> dict:
    """One session round; ``value=""`` leaves out its session ref."""
    ref = {"session_ref": {"harness": "pi", "kind": kind, "value": value}} if value else {}
    return {"route": "session", **ref, **fields}


def task(*rounds: dict, **fields) -> str:
    """A task note as weave writes it, with a link in each ledger line."""
    fm = {
        "type": "note", "kind": "task", "id": "tsk-0000000a", "status": "open",
        "grain": "work", "title": "Port: the vault", **fields, "rounds": list(rounds),
    }
    lines = "\n".join(line(r) for r in rounds) or "_No rounds yet._"
    return f"{render_frontmatter(fm)}\n\n## Rounds\n\n{lines}\n"


def line(round_: dict) -> str:
    ref = round_.get("session_ref")
    value = ref["value"] if isinstance(ref, dict) else "?"
    return f"- session [[projects/demo/{value}|{value}]]" + (" · done" if round_.get("done") else "")


def rounds(text: str) -> list[dict]:
    fm, _ = parse_frontmatter(text)
    assert validate_task_note(fm) == []
    return fm["rounds"]


A, B, C = stint("ses-a"), stint("ses-b"), stint("ses-c")


# --- One task note ---


def test_vault_merge_keeps_the_rounds_and_ledger_lines_of_both_sides():
    assert merge_task_notes(task(A), task(A, B), task(A, C)) == task(A, C, B)


def test_vault_merge_of_a_task_both_sides_added():
    assert merge_task_notes("", task(A), task(B)) == task(B, A)


def test_a_round_removed_on_one_side_stays_removed():
    assert merge_task_notes(task(A, B), task(B), task(A, B, C)) == task(B, C)


def test_a_wrap_that_replaces_its_round_leaves_no_copy():
    live = stint("key", kind="session_id")
    assert merge_task_notes(task(live), task(A), task(live, B)) == task(B, A)


def test_a_round_changed_on_one_side_is_taken_with_its_line():
    done = stint("ses-a", done=True)
    assert merge_task_notes(task(A), task(done), task(A, B)) == task(done, B)


@pytest.mark.parametrize("ref", ["ses-a", ""])
def test_a_round_changed_on_both_sides_is_a_conflict(ref):
    versions = (task(stint(ref, asked=ask)) for ask in ("#1", "#2", "#3"))
    with pytest.raises(ValueError, match="round"):
        merge_task_notes(*versions)


def test_a_round_removed_here_and_changed_there_is_a_conflict():
    with pytest.raises(ValueError, match="ses-a"):
        merge_task_notes(task(A), task(), task(stint("ses-a", done=True)))


def test_lists_combine_and_single_values_come_from_the_side_that_changed():
    base = task(A, tags=["old", "kept"], asked="#1")
    ours = task(A, tags=["old", "kept", "ours"], asked="#2")
    theirs = task(A, tags=["kept", "theirs"], asked="#1", status="closed")

    fm, _ = parse_frontmatter(merge_task_notes(base, ours, theirs))

    assert (fm["tags"], fm["asked"], fm["status"]) == (["kept", "theirs", "ours"], "#2", "closed")


def test_a_single_value_changed_on_both_sides_is_a_conflict():
    with pytest.raises(ValueError, match="title"):
        merge_task_notes(task(title="a"), task(title="b"), task(title="c"))


def test_a_close_clears_an_orphan_flag_from_the_other_side():
    merged = merge_task_notes(task(), task(status="closed"), task(orphan=True))
    assert "orphan" not in parse_frontmatter(merged)[0]


def test_a_ledger_that_does_not_match_its_rounds_is_a_conflict():
    with pytest.raises(ValueError, match="ledger"):
        merge_task_notes(task(A), task(A, B).replace(line(B), ""), task(A, C))


def test_a_malformed_round_is_a_conflict():
    broken = task(A, {"route": "session", "session_ref": "ses-b"})
    with pytest.raises(ValueError, match="session_ref"):
        merge_task_notes(task(A), task(A, C), broken)


NOTES = "## Owner notes\n\nMind the budget.\n\n"


def owned(text: str, *, before: str = "", after: str = "") -> str:
    """A task note with text that someone wrote around its ledger."""
    return text.replace("## Rounds", before + "## Rounds") + after


def test_text_around_the_rounds_survives_from_the_side_that_wrote_it():
    ours = owned(task(A, B), before=NOTES)
    assert merge_task_notes(task(A), ours, task(A, C)) == owned(task(A, C, B), before=NOTES)
    theirs = owned(task(A, C), after="\n## Later\n\nAsk again.\n")
    assert merge_task_notes(task(A), task(A, B), theirs) == owned(
        task(A, C, B), after="\n## Later\n\nAsk again.\n"
    )


def test_text_around_the_rounds_that_one_side_removed_stays_removed():
    base = owned(task(A), before=NOTES)
    assert merge_task_notes(base, task(A), owned(task(A, B), before=NOTES)) == task(A, B)


def test_text_around_the_rounds_changed_on_both_sides_is_a_conflict():
    ours, theirs = (owned(task(A), before=NOTES + word + "\n\n") for word in ("One", "Two"))
    with pytest.raises(ValueError, match="text around its rounds"):
        merge_task_notes(task(A), ours, theirs)


@pytest.mark.parametrize("at", ["between", "under"])
def test_text_among_the_ledger_lines_is_a_conflict(at):
    ours = task(A, B).replace(line(B), f"\nA remark.\n\n{line(B)}" if at == "between" else line(B))
    if at == "under":
        ours = ours.replace(line(A), line(A) + "\n  a remark")
    with pytest.raises(ValueError, match="between its ledger lines"):
        merge_task_notes(task(A), ours, task(A, C))


def test_a_ledger_line_that_someone_changed_is_not_lost():
    remark = task(A, B).replace(line(A), line(A) + " · see the mail")
    assert merge_task_notes(task(A), remark, task(A, C)) == task(A, C, B).replace(
        line(A), line(A) + " · see the mail"
    )


# --- Two machines ---


@pytest.fixture
def shared(pair):
    """Both machines hold one task note, one decision and one verdict line."""
    laptop, other = pair
    laptop.write(TASK, task(A))
    laptop.write(f"{SESSION}/dec-1.md", decision("draft"))
    laptop.weave("index")
    laptop.weave("sync")
    other.weave("sync")
    return laptop, other


def decision(status: str) -> str:
    return vault_note("dec-00000001", "Use git").replace(
        "type: note", f"type: decision\nstatus: {status}"
    )


def branches(remote) -> list[str]:
    return run_git("branch", "--format=%(refname:short)", cwd=remote).splitlines()


def on_remote(remote, name: str, branch: str = "main") -> str:
    return run_git("show", f"{branch}:{name}", cwd=remote)


def test_rounds_and_verdicts_of_both_machines_arrive_once(shared):
    laptop, other = shared
    for machine, added in ((laptop, B), (other, C)):
        machine.write(TASK, task(A, added))
        with open(machine.vault / "verdicts.jsonl", "a") as f:
            f.write(f'{{"from": "{added["session_ref"]["value"]}"}}\n')
        machine.weave("sync")
    laptop.weave("sync")

    for machine in shared:
        assert (machine.vault / TASK).read_text() == task(A, B, C)
        assert sorted(map(str, read_jsonl(machine.vault / "verdicts.jsonl"))) == [
            "{'from': 'ses-b'}", "{'from': 'ses-c'}", "{'n': 1}",
        ]


@pytest.fixture
def conflict(shared, remote):
    """The laptop's status is on main. The other machine set another one, and
    added a round to a task the laptop also worked on."""
    laptop, other = shared
    laptop.write(f"{SESSION}/dec-1.md", decision("accepted"))
    laptop.write(TASK, task(A, B))
    laptop.weave("sync")
    other.write(f"{SESSION}/dec-1.md", decision("deprecated"))
    other.write(TASK, task(A, C))
    return laptop, other


def test_a_conflict_goes_to_a_branch_and_main_stays(conflict, remote):
    _, other = conflict
    main = run_git("rev-parse", "main", cwd=remote)

    out = other.weave("sync", fails=True)

    # Only the file weave cannot combine is reported.
    assert f"conflict: {SESSION}/dec-1.md" in out and TASK not in out
    assert run_git("rev-parse", "main", cwd=remote) == main
    assert (other.vault / SESSION / "dec-1.md").read_text() == decision("deprecated")
    assert other.git("status", "--porcelain") == ""
    (branch,) = [b for b in branches(remote) if b != "main"]
    assert branch in out
    assert "status: deprecated" in on_remote(remote, f"{SESSION}/dec-1.md", branch)

    # Later work of the same machine goes to the same branch.
    other.write(f"{SESSION}/later.md", vault_note("n-00000009", "Later"))
    other.weave("sync", fails=True)
    assert branches(remote) == sorted([branch, "main"])
    assert "Later" in on_remote(remote, f"{SESSION}/later.md", branch)


def test_an_agent_resolves_only_what_weave_cannot(conflict, remote):
    laptop, other = conflict
    other.weave("sync", fails=True)
    subprocess.run(["git", "merge", "-q", "origin/main"], cwd=other.vault, capture_output=True)
    # Conflict markers are never committed.
    assert "not finished" in other.weave("sync", fails=True)
    other.write(f"{SESSION}/dec-1.md", decision("deprecated"))
    other.git("add", f"{SESSION}/dec-1.md")

    other.weave("sync")
    laptop.weave("sync")

    assert (laptop.vault / SESSION / "dec-1.md").read_text() == decision("deprecated")
    assert (laptop.vault / TASK).read_text() == task(A, B, C)
    assert branches(remote) == ["main"]
    # What came in through the agent's own merge is indexed too.
    assert rows(other, "SELECT frontmatter FROM notes WHERE id = 'tsk-0000000a'")[0][0].count(
        '"value": "ses-'
    ) == 3


@pytest.mark.parametrize(
    ("resolved", "reason"),
    [
        (lambda: decision("accepted") + "<<<<<<< HEAD\n", "conflict marker"),
        (lambda: decision("accepted").replace("project: demo", "project: [demo"), "YAML"),
        (lambda: decision("accepted\nstatus: deprecated"), "status"),
    ],
)
def test_a_badly_resolved_file_is_not_pushed(conflict, remote, resolved, reason):
    _, other = conflict
    other.weave("sync", fails=True)
    main = run_git("rev-parse", "main", cwd=remote)
    subprocess.run(["git", "merge", "-q", "origin/main"], cwd=other.vault, capture_output=True)
    other.write(f"{SESSION}/dec-1.md", resolved())
    other.git("add", "-A")

    out = other.weave("sync", fails=True)
    assert f"{SESSION}/dec-1.md" in out and reason in out
    assert run_git("rev-parse", "main", cwd=remote) == main

    other.write(f"{SESSION}/dec-1.md", decision("accepted"))
    other.weave("sync")
    assert "status: accepted" in on_remote(remote, f"{SESSION}/dec-1.md")


def test_a_field_added_twice_by_a_clean_text_merge_is_a_conflict(shared, remote):
    laptop, other = shared
    path = f"{SESSION}/dec-1.md"
    laptop.write(path, decision("draft").replace("type:", "plan_ref: laptop\ntype:", 1))
    laptop.weave("sync")
    other.write(path, decision("draft").replace("concepts:", "plan_ref: other\nconcepts:"))

    out = other.weave("sync", fails=True)

    assert path in out and "plan_ref" in out
    assert on_remote(remote, path).count("plan_ref") == 1


def test_an_old_note_that_is_not_strict_yaml_still_merges(pair):
    laptop, other = pair
    path = f"{SESSION}/old.md"
    old = vault_note("n-00000008", "Old").replace("project:", "title: `weave` runs\nproject:")
    old += "\n".join(["", *"abcdefgh", ""])
    laptop.write(path, old)
    laptop.weave("sync")
    other.weave("sync")
    laptop.write(path, old.replace("\na\n", "\nlaptop\n"))
    laptop.weave("sync")
    other.write(path, old.replace("\nh\n", "\nother\n"))
    other.weave("sync")

    merged = (other.vault / path).read_text()
    assert "laptop" in merged and "other" in merged


# --- The index after a pull ---


def rows(machine, sql: str) -> list[tuple]:
    db = sqlite3.connect(machine.vault / ".weave" / "index.db")
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


PROMPT = (
    '{"type": "prompt", "session_id": "key", "ts": "2026-12-30T10:00:00+00:00", '
    '"text": "Where is the zebra?"}\n'
)
SERVED = (
    '{"type": "retrieval", "ts": "2026-12-30T10:00:01+00:00", "tool": "weave_search", '
    '"query": "zebra", "returned_ids": ["n-00000001"]}\n'
)
VERDICT = (
    '{"type": "verdict", "question_set": "q", "phase": "ex_post", '
    '"ts": "2026-12-30T10:00:02+00:00", "answers": [{"question": "used", "kind": "noul"}]}\n'
)


def test_pulled_notes_prompts_and_searches_are_indexed(pair):
    laptop, other = pair
    other.weave("index")
    # session.md itself does not change.
    for name, row in (
        (f"{SESSION}/events.jsonl", PROMPT),
        (f"{SESSION}/retrieval_log.jsonl", SERVED),
        ("verdicts.jsonl", VERDICT),
    ):
        laptop.write(name, row)
    laptop.write(f"{SESSION}/new.md", vault_note("n-00000007", "Giraffe plan"))
    (laptop.vault / SESSION / "found.md").unlink()
    laptop.weave("sync")

    other.weave("sync")

    assert rows(other, "SELECT session_id, text FROM prompts") == [
        ("ses-00000001", "Where is the zebra?")
    ]
    assert rows(other, "SELECT session_id, note_id, source FROM context_served") == [
        ("ses-00000001", "n-00000001", "onthefly")
    ]
    assert rows(other, "SELECT question_set FROM verdicts") == [("q",)]
    assert "n-00000007" in other.weave("search", "giraffe")
    assert "n-00000001" not in other.weave("search", "migration")


def test_a_pulled_note_is_indexed_when_its_file_looks_older(pair):
    """As after a step back of the system clock."""
    laptop, other = pair
    ahead = time.time() + 3600
    os.utime(other.vault / SESSION / "found.md", (ahead, ahead))
    other.weave("index")
    laptop.write(f"{SESSION}/found.md", vault_note("n-00000001", "Giraffe plan"))
    laptop.weave("sync")

    other.weave("sync")

    assert "n-00000001" in other.weave("search", "giraffe")


def test_a_pull_that_could_not_push_is_indexed(pair, remote):
    laptop, other = pair
    other.weave("index")
    laptop.write(f"{SESSION}/new.md", vault_note("n-00000007", "Giraffe plan"))
    laptop.weave("sync")
    other.write(f"{SESSION}/mine.md", vault_note("n-00000006", "Mine"))
    other.fake_git('case "$*" in *" push "*) exit 1;; esac\nexec "$REAL" "$@"')

    other.weave("sync", fails=True)

    assert "n-00000007" in other.weave("search", "giraffe")


def test_an_index_that_fails_is_caught_up_by_the_next_sync(pair):
    laptop, other = pair
    other.weave("index")
    laptop.write(f"{SESSION}/new.md", vault_note("n-00000007", "Giraffe plan"))
    laptop.weave("sync")
    index = other.vault / ".weave" / "index.db"
    kept = index.read_bytes()
    index.write_text("not a database")
    other.weave("sync")

    index.write_bytes(kept)
    other.weave("sync")

    assert "n-00000007" in other.weave("search", "giraffe")