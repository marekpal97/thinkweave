"""What a clone of the shared vault must hold after ``check.sh``.

    oracle.py <clone> container <harness> <prompt> <known note> <key of the other session>
    oracle.py <clone> harness <harness> <prompt> <known note> <its animal> <weave commit>
    oracle.py <clone> keys

It reads the files that git carried, never an index. Each row prints PASS or
FAIL, and a FAIL makes the exit code 1.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

Row = tuple[bool, str]


def field(note: Path, name: str) -> str:
    """A one-line frontmatter field; ``""`` when it is absent."""
    head = note.read_text(encoding="utf-8").split("\n---", 1)[0]
    found = re.search(rf"^{name}: *(.*)$", head, re.M)
    return found[1].strip("\"'") if found else ""


def rows_of(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


class Session:
    def __init__(self, note: Path):
        self.note, self.folder = note, note.parent
        self.id, self.key = field(note, "id"), field(note, "source_session")
        self.harness = field(note, "harness")
        self.events = rows_of(self.folder / "events.jsonl")
        self.served = rows_of(self.folder / "retrieval_log.jsonl")

    def common(self, prompt: str, known: str) -> list[Row]:
        prompts = [str(e.get("text", "")) for e in self.events if e.get("type") == "prompt"]
        read = [e for e in self.served if e.get("type") == "retrieval"]
        return [
            (field(self.note, "processed") == "true", "it is wrapped"),
            (any(prompt in p for p in prompts), "it holds the user's prompt"),
            (any(known in e.get("returned_ids", []) for e in read), f"it found the known note {known}"),
            ({e["harness"] for e in self.events + self.served if "harness" in e} == {self.harness},
             "its ledger names the harness"),
        ]

    def manifest(self) -> dict:
        return next((e["manifest"] for e in self.events if e.get("type") == "manifest"), {})

    def span(self) -> tuple[str, str]:
        times = sorted(e["ts"] for e in self.events + self.served)
        return times[0], times[-1]


def sessions(vault: Path) -> list[Session]:
    return [Session(p) for p in sorted(vault.glob("projects/*/sessions/*/session.md"))]


def container(vault: Path, harness: str, prompt: str, known: str, other_key: str) -> list[Row]:
    found = {s.key == other_key: s for s in sessions(vault)}
    if len(sessions(vault)) != 2 or len(found) != 2:
        return [(False, f"two sessions are in the vault: {[s.key for s in sessions(vault)]}")]
    here, there = found[True], found[False]
    papers = [p for p in vault.glob("sources/**/*.md") if "2210.03629" in field(p, "url")]
    begin, end = max(here.span()[0], there.span()[0]), min(here.span()[1], there.span()[1])
    return [
        (there.harness == harness, f"the container's session names {harness}"),
        *[(ok, f"container: {what}") for ok, what in there.common(prompt, known)],
        (there.manifest().get("hook_events") == [], "container: it ran without hooks"),
        (len(papers) == 1 and field(papers[0], "source_session") == there.id,
         f"container: one note of the paper, and it names the session ({len(papers)} found)"),
        *[(ok, f"this machine: {what}") for ok, what in here.common("When does the okapi eat?", known)],
        (begin < end, f"the sessions overlap, from {begin} to {end}"),
    ]


def harness(vault: Path, name: str, prompt: str, known: str, animal: str, commit: str) -> list[Row]:
    mine = [s for s in sessions(vault) if s.harness == name]
    if len(mine) != 1:
        return [(False, f"{name}: one session is on the remote ({len(mine)} found)")]
    return [
        (True, f"{name}: one session is on the remote: {mine[0].folder.name}"),
        *[(ok, f"{name}: {what}") for ok, what in mine[0].common(prompt, known)],
        # An agent may file it under the project that the known note is in.
        (any(field(p, "type") == "decision" and animal in p.read_text(encoding="utf-8")
             for p in vault.glob("projects/**/*.md")),
         f"{name}: the decision of the user is in the vault"),
        (mine[0].manifest().get("readers", {}).get("thinkweave") == commit,
         f"{name}: it ran the weave under check"),
    ]


def main(vault: str, what: str, *args: str) -> int:
    if what == "keys":
        print("\n".join(k for s in sessions(Path(vault)) for k in {s.key, field(s.note, "harness_session")} - {""}))
        return 0
    rows = {"container": container, "harness": harness}[what](Path(vault), *args)
    for ok, text in rows:
        print("PASS " if ok else "FAIL ", text)
    return 0 if all(ok for ok, _ in rows) else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
