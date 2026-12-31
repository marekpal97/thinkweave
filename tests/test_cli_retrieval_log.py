"""Reads through the ``weave`` command are logged to the session they belong to,
and ``weave search`` takes a date window."""

from __future__ import annotations

import sqlite3

import pytest

from tests.conftest import (
    Machine,
    read_jsonl,
    session_key as key,
    session_note as note_of,
    vault_note,
)


@pytest.fixture
def laptop(laptop: Machine) -> Machine:
    laptop.env["THINKWEAVE_PROJECT"] = "demo"
    laptop.write(
        "projects/demo/two.md",
        vault_note("n-00000002", "Zebra herd").replace(
            "project: demo\n", "project: demo\nrelates_to: [n-00000001]\n"
        ),
    )
    laptop.weave("index")
    return laptop


def reads(machine: Machine, session: str) -> list[dict]:
    """The reads logged to a session, without its startup row."""
    rows = read_jsonl(machine.vault / f".weave/buffer/{session}.jsonl")
    return [row for row in rows if row.get("type") == "retrieval"]


def test_every_read_is_logged_with_what_it_served(laptop):
    session = key(laptop.weave("start", "--harness", "some-product"))
    laptop.weave("search", "zebra", "--project", "demo")
    laptop.weave("search", "--concept", "git", "--type", "note")
    laptop.weave("search", "nothing like it")
    laptop.weave("show", "n-00000001")
    laptop.weave("context", "--query", "zebra", "--project", "demo")
    laptop.weave("graph", "n-00000002", "--depth", "1")

    logged = reads(laptop, session)
    assert [row["tool"] for row in logged] == [
        "weave search", "weave search", "weave search", "weave show", "weave context", "weave graph",
    ]
    both = {"n-00000001", "n-00000002"}
    assert [both & set(row["returned_ids"]) for row in logged] == [
        both, both, set(), {"n-00000001"}, both, both,
    ]
    assert logged[0]["args"] == {"query": "zebra", "mode": "fts", "project": "demo", "limit": 10}
    assert {row["harness"] for row in logged} == {"some-product"}


def test_reads_reach_the_index_as_pulled_by_the_agent(laptop):
    session = key(laptop.weave("start"))
    laptop.weave("show", "n-00000001")
    laptop.weave("sync", "setup")
    laptop.weave("sync")
    log = note_of(laptop, session).parent / "retrieval_log.jsonl"
    assert [row["type"] for row in read_jsonl(log)] == ["startup", "retrieval"]

    laptop.weave("index", "--full")
    with sqlite3.connect(laptop.vault / ".weave/index.db") as db:
        rows = db.execute("SELECT note_id FROM context_served WHERE source = 'onthefly'").fetchall()
    assert rows == [("n-00000001",)]


def test_a_read_that_finds_no_note_serves_nothing(laptop):
    session = key(laptop.weave("start"))
    laptop.weave("show", "n-99999999", fails=True)
    laptop.weave("graph", "n-99999999")
    assert reads(laptop, session) == []


def test_without_a_session_reads_work_and_log_nothing(laptop):
    assert "n-00000001" in laptop.weave("search", "zebra")
    assert not list((laptop.vault / ".weave").glob("buffer/*"))


def test_with_hooks_a_read_in_the_shell_is_logged_once(laptop, tmp_path):
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "hooked"
    laptop.hook("user_prompt_submit", session_id="hooked", prompt="hello", cwd=str(tmp_path))
    out = laptop.weave("search", "zebra")
    for command in ("weave search zebra", "uv run weave search zebra"):
        laptop.hook(
            "post_tool_use", session_id="hooked", cwd=str(tmp_path), tool_name="Bash",
            tool_input={"command": command}, tool_response={"stdout": out, "stderr": ""},
        )
    assert [row["tool"] for row in reads(laptop, "hooked")] == ["weave search"]


# --- Which session a read belongs to ---


def test_two_open_sessions_need_a_name(laptop):
    first, second = key(laptop.weave("start")), key(laptop.weave("start"))

    out = laptop.weave("search", "zebra")
    assert "n-00000001" in out and "warning: this read is not in any session's log" in out
    assert first in out and second in out and "--session" in out
    assert reads(laptop, first) == reads(laptop, second) == []

    laptop.weave("search", "zebra", "--session", second)
    laptop.env["THINKWEAVE_SESSION"] = first
    laptop.weave("show", "n-00000001")
    assert [row["tool"] for row in reads(laptop, first)] == ["weave show"]
    assert [row["tool"] for row in reads(laptop, second)] == ["weave search"]


def test_a_product_inside_a_session_with_hooks_is_not_taken_for_it(laptop, tmp_path):
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "outer"
    laptop.hook("user_prompt_submit", session_id="outer", prompt="hello", cwd=str(tmp_path))
    inner = key(laptop.weave("start", "--harness", "some-product"))
    payload = tmp_path / "extract.json"
    payload.write_text('{"summary": "done"}')

    out = laptop.weave("search", "zebra")
    assert "n-00000001" in out and "outer" in out and inner in out
    assert "sessions are open here" in laptop.weave("extract", str(payload), fails=True)
    assert reads(laptop, "outer") == reads(laptop, inner) == []

    laptop.weave("search", "zebra", "--session", inner)
    assert len(reads(laptop, inner)) == 1
    # Once the inner session is closed, the thread has one session again.
    laptop.weave("extract", str(payload), "--session", inner)
    laptop.weave("search", "zebra")
    assert len(reads(laptop, "outer")) == 1


def test_parallel_threads_each_find_their_own_session(laptop):
    sessions = {}
    for thread in ("thread-1", "thread-2"):
        laptop.env["CODEX_THREAD_ID"] = thread
        sessions[thread] = key(laptop.weave("start"))
    for thread, session in sessions.items():
        laptop.env["CODEX_THREAD_ID"] = thread
        laptop.weave("search", thread)
        assert [row["args"]["query"] for row in reads(laptop, session)] == [thread]
    # A thread that opened none does not write to theirs.
    laptop.env["CODEX_THREAD_ID"] = "thread-3"
    laptop.weave("search", "zebra")
    assert [len(reads(laptop, session)) for session in sessions.values()] == [1, 1]


def test_a_session_goes_by_the_id_of_its_note_too(laptop):
    session = key(laptop.weave("start"))
    key(laptop.weave("start"))
    note_id = note_of(laptop, session).read_text().split("\nid: ", 1)[1].split("\n", 1)[0]
    laptop.weave("search", "zebra", "--session", note_id)
    assert len(reads(laptop, session)) == 1
    assert "no session 'typo'" in laptop.weave("search", "zebra", "--session", "typo", fails=True)


def test_an_extract_closes_the_session(laptop, tmp_path):
    session = key(laptop.weave("start"))
    laptop.weave("search", "zebra")
    payload = tmp_path / "extract.json"
    payload.write_text('{"summary": "done"}')
    laptop.weave("extract", str(payload))
    log = note_of(laptop, session).parent / "retrieval_log.jsonl"
    assert len(read_jsonl(log)) == 2

    laptop.weave("search", "zebra")
    assert len(read_jsonl(log)) == 2 and reads(laptop, session) == []


# --- The date window ---


@pytest.fixture
def dated(laptop: Machine) -> Machine:
    for day, time in (("2026-01-01", ""), ("2026-02-01", "T10:00:00+00:00"), ("2026-03-01", "")):
        note = vault_note(f"n-{day.replace('-', '')}", "Okapi").replace("2026-12-30", day + time)
        laptop.write(f"projects/demo/{day}.md", note)
    laptop.weave("index")
    return laptop


@pytest.mark.parametrize("how", [["okapi"], ["--concept", "git"], []])
def test_the_window_includes_both_of_its_days(dated, how):
    out = dated.weave("search", *how, "--since", "2026-01-02", "--until", "2026-02-01")
    assert "n-20260201" in out
    assert "n-20260101" not in out and "n-20260301" not in out


def test_a_date_that_is_none_is_refused(dated):
    assert "invalid iso_date value: 'soon'" in dated.weave("search", "x", "--since", "soon", fails=True)


@pytest.mark.parametrize("mode", ["similar", "hybrid"])
def test_the_window_holds_for_search_by_meaning(dated, mode, monkeypatch, capsys):
    from thinkweave.core.embeddings import EmbeddingSearch
    from thinkweave.surfaces.cli import main

    monkeypatch.setenv("THINKWEAVE_VAULT", str(dated.vault))
    monkeypatch.delenv("THINKWEAVE_WEAVE_DIR", raising=False)
    monkeypatch.setattr(EmbeddingSearch, "_call_api", lambda self, texts: [[1.0, 0.0]] * len(texts))
    monkeypatch.setattr(EmbeddingSearch, "_provider", lambda self: type("P", (), {"model": "m"}))
    store = EmbeddingSearch()
    store.compute_all()
    store.close()
    capsys.readouterr()

    main(["search", "okapi", "--mode", mode, "--since", "2026-01-02", "--until", "2026-02-01"])
    out = capsys.readouterr().out
    assert "n-20260201" in out
    assert "n-20260101" not in out and "n-20260301" not in out
