"""Reads through the ``weave`` command are logged to the session they belong to,
and ``weave search`` takes a date window."""

from __future__ import annotations

import sqlite3
import subprocess
import sys

import pytest

from tests.conftest import Machine, read_jsonl, vault_note
from tests.test_weave_start import hook, key, note_of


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
    hook(laptop, "user_prompt_submit", session_id="hooked", prompt="hello", cwd=str(tmp_path))
    out = laptop.weave("search", "zebra")
    for command in ("weave search zebra", "uv run weave search zebra"):
        hook(
            laptop, "post_tool_use", session_id="hooked", cwd=str(tmp_path), tool_name="Bash",
            tool_input={"command": command}, tool_response={"stdout": out, "stderr": ""},
        )
    assert [row["tool"] for row in reads(laptop, "hooked")] == ["weave search"]


# --- Which session a read belongs to ---


def test_two_open_sessions_need_a_name(laptop):
    first, second = key(laptop.weave("start")), key(laptop.weave("start"))

    out = laptop.weave("search", "zebra", fails=True)
    assert first in out and second in out and "--session" in out

    laptop.weave("search", "zebra", "--session", second)
    laptop.env["THINKWEAVE_SESSION"] = first
    laptop.weave("show", "n-00000001")
    assert [row["tool"] for row in reads(laptop, first)] == ["weave show"]
    assert [row["tool"] for row in reads(laptop, second)] == ["weave search"]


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


def test_a_wrap_closes_the_session(laptop):
    """``weave_extract`` is what a wrap calls; from then on nothing is open."""
    session = key(laptop.weave("start"))
    laptop.weave("search", "zebra")
    code = (
        "import sys; from thinkweave.core.config import load_config; "
        "from thinkweave.operations.extract import extract_session; "
        "extract_session(load_config(), session_id=sys.argv[1], summary='done')"
    )
    subprocess.run([sys.executable, "-c", code, session], env=laptop.env, check=True, timeout=60)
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
