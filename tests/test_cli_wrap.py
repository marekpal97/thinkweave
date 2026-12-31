"""A session without hooks, from its start to its wrap, through the command only.

Each test runs the real command on a throwaway vault. The process sees no MCP
server; where hooks run, the test fires them itself.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.conftest import (
    Machine,
    read_jsonl,
    session_key as key,
    session_note as note_of,
    vault_note,
)
from thinkweave.core.vault import parse_frontmatter, read_session_fm
from thinkweave.operations.transcript_prompts import typed_prompts

FIXTURES = Path(__file__).parent / "fixtures" / "harness_transcripts"
SOURCE = {"source_type": "article", "url": "https://example.org/zebras", "authors": ["Doe, J.", "Roe, R."]}


@pytest.fixture
def laptop(laptop: Machine) -> Machine:
    laptop.env["THINKWEAVE_PROJECT"] = "demo"
    laptop.weave("index")
    return laptop


def as_file(machine: Machine, name: str, value: object) -> str:
    path = machine.vault.parent / f"{name}.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return str(path)


def extract(machine: Machine, session: str, *flags: str, fails: bool = False, **fields) -> str:
    fields = fields or {"summary": "Counted zebras.", "insights": [
        {"title": "Zebras come in herds", "body": "Seen twice.", "concepts": ["git", "testing"]}
    ]}
    return machine.weave(
        "extract", as_file(machine, "extract", fields), "--session", session, *flags, fails=fails
    )


def finalize_line(report: str) -> str:
    [line] = [line for line in report.splitlines() if "To finalize:" in line]
    return line


def wrap(machine: Machine, session: str, *flags: str, fails: bool = False, **supplied) -> dict:
    """Wrap a session; the JSON report."""
    args = ["wrap-finalize", session, "--json", *flags]
    if supplied:
        args += ["--prompts", as_file(machine, "prompts", supplied)]
    out = machine.weave(*args, fails=fails)
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


def add_source(machine: Machine, title: str = "On zebras", **fields) -> str:
    return machine.weave(
        "add", title, "--type", "source", "--body", "Stripes.",
        "--frontmatter-json", as_file(machine, "source", SOURCE | fields),
    )


def prompts_of(machine: Machine, session: str) -> list[tuple[str, str | None]]:
    events = read_jsonl(note_of(machine, session).parent / "events.jsonl")
    return [(e["text"], e.get("origin")) for e in events if e["type"] == "prompt"]


# --- The whole way, with prompts that the agent supplies ---


def test_a_session_without_hooks_keeps_everything(pair):
    laptop, other = pair
    start = laptop.weave("start", "--project", "demo", "--harness", "some-product", "--model", "m-1")
    session = laptop.env["THINKWEAVE_SESSION"] = key(start)
    laptop.weave("search", "zebra")
    add_source(laptop)
    assert "weave wrap-finalize ses-" in extract(laptop, session)
    typed = ["  Count the zebras,\nplease.\N{LINE SEPARATOR}Twice.  ", "go on", "go on"]
    report = wrap(laptop, session, request="Find zebras for me.", prompts=typed)

    assert report["prompts_recorded"] == {"agent": 3, "coordinator": 1}
    other.weave("sync")
    folder = note_of(other, session).parent
    assert prompts_of(other, session) == [
        ("Find zebras for me.", "coordinator"), *((text, "agent") for text in typed)
    ]
    fields = read_session_fm(folder / "session.md")
    assert (fields["harness"], fields["model"], fields["project"]) == ("some-product", "m-1", "demo")
    [stamp] = [e for e in read_jsonl(folder / "events.jsonl") if e["type"] == "manifest"]
    assert stamp["vault"] == fields["vault_commit"]
    served = [e for e in read_jsonl(folder / "retrieval_log.jsonl") if e["type"] == "retrieval"]
    assert [e["returned_ids"] for e in served] == [["n-00000001"]]
    [source] = other.vault.glob("sources/**/source.md")
    saved, _ = parse_frontmatter(source.read_text(encoding="utf-8"))
    assert saved["authors"] == ["Doe, J.", "Roe, R."]
    assert (saved["source_session"], fields["saved_sources"]) == (fields["id"], [saved["id"]])
    assert [p.name for p in folder.glob("*.md") if p.name != "session.md"]
    # Both identical prompts are in the index of the other machine too.
    assert other.weave("prompts", "--project", "demo").count("go on") == 2


def test_a_second_wrap_adds_only_what_is_new(laptop):
    session = key(laptop.weave("start", "--harness", "some-product"))
    extract(laptop, session)
    wrap(laptop, session, prompts=["one", "one"])
    report = wrap(laptop, session, request="A request", prompts=["one", "one", "two"])
    assert report["prompts_recorded"] == {"agent": 1, "coordinator": 1}
    assert "prompts_recorded" not in wrap(
        laptop, session, request="A request", prompts=["one", "one", "two"]
    )


def test_a_task_names_the_product_that_did_the_work(laptop):
    session = key(laptop.weave("start", "--project", "demo", "--harness", "some-product"))
    extract(laptop, session)
    entry = {"title": "Count zebras", "round": {"did": {"attempts": 1}}}
    tasks = as_file(laptop, "tasks", {"sparsity": "boundary", "declared": [entry]})
    for _ in range(2):  # a second wrap takes the place of the first round
        wrap(laptop, session, "--tasks", tasks, prompts=["Count the zebras."])

    [task] = laptop.vault.glob("projects/demo/**/tsk-*.md")
    [stint] = parse_frontmatter(task.read_text(encoding="utf-8"))[0]["rounds"]
    assert stint["session_ref"]["harness"] == stint["manifest"]["harness"] == "some-product"


def test_a_wrap_that_knows_no_prompts_says_so(laptop):
    session = key(laptop.weave("start", "--harness", "some-product"))
    assert finalize_line(extract(laptop, session)).endswith(" --project demo --prompts <file>")
    [error] = wrap(laptop, session, fails=True)["errors"]
    assert "--prompts" in error
    assert not wrap(laptop, session, prompts=["hello"])["errors"]
    # A session that holds its prompts needs no file to be wrapped again.
    assert "--prompts" not in finalize_line(extract(laptop, session, "--force"))


# --- Prompts from the harness's own transcript ---


def user(ts: str, content, **more) -> dict:
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}} | more


def at(minutes: int) -> str:
    then = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return then.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def transcript(laptop):
    """Adds rows to the Claude Code transcript of the thread that this machine is in."""
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "thread-1"
    path = Path(laptop.env["HOME"]) / ".claude/projects/-work/thread-1.jsonl"
    path.parent.mkdir(parents=True)

    def add(*rows: dict) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)

    return add


def test_the_transcript_gives_what_the_user_typed(laptop, transcript):
    human = {"origin": {"kind": "human"}}
    queued = {"type": "queued_command", "prompt": "and the quaggas", **human}
    odd = "  as is \N{LINE SEPARATOR} "
    transcript(
        user(at(-9), "Hand-over: count zebras.", **human),
        user(at(-8), [{"type": "text", "text": odd}]),
        user(at(-7), "<command-message>wrap</command-message>\n<command-name>/wrap</command-name>\n"
                     "<command-args>now, please</command-args>"),
        {"type": "attachment", "timestamp": at(-6), "attachment": queued},
        {"type": "attachment", "timestamp": at(-6),
         "attachment": queued | {"prompt": "from another agent", "origin": {"kind": "peer"}}},
        user(at(-5), [{"type": "tool_result", "content": "output"}]),
        user(at(-5), "a skill's text", isMeta=True),
        user(at(-5), "what was said before", isCompactSummary=True),
        user(at(-5), "to a subagent", isSidechain=True),
        user(at(-5), "<task-notification>done</task-notification>", origin={"kind": "task-notification"}),
        user(at(-5), "<system-reminder>be good</system-reminder>"),
        user(at(-5), "<local-command-stdout>ok</local-command-stdout>"),
        user(at(-5), [{"type": "text", "text": "[Request interrupted by user]"}]),
    )
    session = key(laptop.weave("start"))
    extract(laptop, session)
    wrap(laptop, session, request="Hand-over: count zebras.\n", prompts=["not used"])
    assert prompts_of(laptop, session) == [
        ("Hand-over: count zebras.", "coordinator"), (odd, "transcript"),
        ("/wrap now, please", "transcript"), ("and the quaggas", "transcript"),
    ]
    assert "prompts_recorded" not in wrap(laptop, session)


def test_each_session_of_a_thread_gets_its_own_prompts(laptop, transcript):
    transcript(user(at(-9), "first"))
    one = key(laptop.weave("start"))
    extract(laptop, one)
    wrap(laptop, one)
    transcript(user(at(0), "second"))
    two = key(laptop.weave("start"))
    extract(laptop, two)
    wrap(laptop, one)
    wrap(laptop, two)
    assert prompts_of(laptop, one) == [("first", "transcript")]
    assert prompts_of(laptop, two) == [("second", "transcript")]


@pytest.mark.parametrize(
    ("harness", "folder", "thread", "first"),
    [
        ("claude-code", ".claude/projects/-work", "2f6b9c1e-0000-4000-8000-000000000001", None),
        ("codex", ".codex/sessions/2026/10/03", "01a10380-0000-7000-8000-000000000002",
         "Warm up: list the repo."),
        ("pi", ".pi/agent/sessions/-work", "0199cccc-0000-7000-8000-000000000002", None),
        ("opencode", ".local/share/opencode", "ses_old", None),
    ],
)
def test_every_harness_transcript_is_found_and_read(
    tmp_path, monkeypatch, harness, folder, thread, first
):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(FIXTURES / harness, tmp_path / folder)
    typed = typed_prompts(harness, thread)
    assert typed and all(datetime.fromisoformat(p.ts).tzinfo for p in typed)
    assert first in (None, typed[0].text)
    assert typed_prompts(harness, "no-such-thread") == []


# --- A session that is open on another machine ---


@pytest.mark.parametrize(("hours", "listed"), [(1, False), (47, False), (49, True)])
def test_the_nightly_scan_waits_for_a_session_of_another_machine(pair, hours, listed):
    laptop, other = pair
    session = key(other.weave("start", "--project", "demo", "--harness", "some-product"))
    ledger = note_of(other, session).parent / "events.jsonl"
    last = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    ledger.write_text(json.dumps({"type": "prompt", "session_id": session, "text": "x", "ts": last}) + "\n")
    other.git("add", "-A")
    other.git("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "as another machine left it")
    other.git("push", "-q", "origin", "main")
    laptop.weave("sync")
    laptop.weave("index")

    found = json.loads(laptop.start("dream", "scan", "--json").communicate(timeout=120)[0])
    folder = note_of(laptop, session).parent.name
    assert (folder in json.dumps(found["unwrapped_sessions"])) is listed


# --- A session that hooks record ---


def test_the_prompts_of_a_hook_session_stay_as_the_hook_wrote_them(laptop, tmp_path):
    laptop.env["CLAUDE_CODE_SESSION_ID"] = "hooked"
    laptop.hook("user_prompt_submit", session_id="hooked", prompt="Count zebras", cwd=str(tmp_path))
    add_source(laptop)
    extract(laptop, "hooked")
    report = wrap(laptop, "hooked", prompts=["another"])
    assert prompts_of(laptop, "hooked") == [("Count zebras", None)]
    assert any("hooks recorded them" in w for w in report["warnings"])
    assert not {"prompts_recorded", "saved_sources", "sync"} & report.keys()
    [source] = laptop.vault.glob("sources/**/source.md")
    assert "source_session" not in source.read_text(encoding="utf-8")


def test_a_source_is_not_saved_when_the_session_is_not_clear(laptop):
    for _ in range(2):
        session = key(laptop.weave("start", "--harness", "some-product"))
    with pytest.raises(AssertionError, match="2 sessions are open here"):
        add_source(laptop)
    assert not list(laptop.vault.glob("sources/**/source.md"))
    laptop.env["THINKWEAVE_SESSION"] = session
    assert "Created source" in add_source(laptop)


# --- Extracting through the command ---


def test_an_extract_that_writes_nothing_fails(laptop):
    session = key(laptop.weave("start", "--harness", "some-product"))
    assert "unknown key(s) insight;" in extract(laptop, session, insight=[], fails=True)
    extract(laptop, session)
    assert "force=true" in extract(laptop, session, fails=True)
    extract(laptop, session, "--force", summary="Again.")
    assert "there is no session" in extract(laptop, "nobody", fails=True)


# --- A rejected note ---


def test_a_rejected_source_stays_with_the_reason(laptop):
    first = laptop.env["THINKWEAVE_SESSION"] = key(laptop.weave("start", "--harness", "some-product"))
    saved = add_source(laptop).split("[")[1].split("]")[0]
    extract(laptop, first)
    wrap(laptop, first, prompts=["Save it"])

    second = laptop.env["THINKWEAVE_SESSION"] = key(laptop.weave("start", "--harness", "some-product"))
    reason = 'No: it is "old",\n  and wrong.'
    assert reason in laptop.weave("reject", saved, "--reason", reason)
    again = add_source(laptop, title="On zebras, again")
    assert f"Exists source [{saved}]" in again and f"Rejected by the owner: {reason}" in again
    extract(laptop, second)
    verdict = {"prompt": "that source", "register": "correction", "about": "zebras", "note": saved}
    wrap(laptop, second, "--verdicts", json.dumps([verdict]), prompts=["That source is wrong"])

    [source] = laptop.vault.glob("sources/**/source.md")
    fields, body = parse_frontmatter(source.read_text(encoding="utf-8"))
    assert (fields["review"], fields["review_reason"]) == ("rejected", reason)
    assert "Stripes." in body
    events = read_jsonl(note_of(laptop, second).parent / "events.jsonl")
    assert [e["note"] for e in events if e["type"] == "feedback"] == [saved]
    assert "not found" in laptop.weave("reject", "src-00000000", "--reason", "x", fails=True)


# --- The sync at the end ---


def test_a_wrap_without_a_network_is_pushed_by_a_later_sync(pair, remote):
    laptop, other = pair
    session = key(laptop.weave("start", "--project", "demo", "--harness", "some-product"))
    extract(laptop, session)
    remote.rename(remote.with_name("gone"))
    report = wrap(laptop, session, prompts=["hello"])
    assert report["sync"].startswith("NOT synced") and not report["errors"]

    remote.with_name("gone").rename(remote)
    laptop.weave("sync")
    other.weave("sync")
    assert prompts_of(other, session) == [("hello", "agent")]


def test_a_source_that_two_machines_saved_is_named(pair):
    laptop, other = pair
    add_source(laptop, title="Here")
    add_source(other, title="There")
    assert "saved twice" not in laptop.weave("sync")
    out = other.weave("sync")
    assert "one source, saved twice: src-" in out and "Here" in out


# --- What a wrap may delete ---


def stub(machine: Machine, name: str) -> Path:
    text = vault_note(f"ses-{name}", "A stub").replace("type: note", "type: session")
    text = text.replace("---\n", f"---\nsource_session: {name}\ndate: 2020-01-01\n", 1)
    return machine.write(f"projects/demo/sessions/{name}/session.md", text).parent


def test_a_wrap_leaves_the_open_sessions_of_other_machines(pair):
    laptop, _ = pair
    theirs, ours, served = (stub(laptop, f"0000000{n}") for n in "abc")
    models = laptop.vault / ".weave/buffer/.models"
    models.mkdir(parents=True, exist_ok=True)
    for name in ("0000000b", "0000000c"):
        (models / name).touch()
    (served / "retrieval_log.jsonl").write_text('{"type": "retrieval"}\n')
    session = key(laptop.weave("start", "--project", "demo", "--harness", "some-product"))
    extract(laptop, session)
    wrap(laptop, session, prompts=["hello"])
    assert [p.exists() for p in (theirs, ours, served)] == [True, False, True]


def test_a_wrap_leaves_the_session_that_is_open_beside_it(laptop):
    left = stub(laptop, "0000000a")
    beside, mine = (key(laptop.weave("start", "--harness", "some-product")) for _ in range(2))
    note = note_of(laptop, beside)
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace(str(read_session_fm(note)["date"]), "2020-01-01T00:00:00+00:00"))
    extract(laptop, mine)
    wrap(laptop, mine, prompts=["hello"])
    assert note.exists() and not left.exists()
