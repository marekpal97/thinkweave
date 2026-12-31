"""What the user typed, read word for word from a harness's own transcript.

For a session that no hook recorded. Each harness profile names its format's
reader (``HarnessProfile.prompt_reader``), which gives the prompts that the
prompt hook would have captured: what the harness injects, and what another
agent sent, is left out.
"""

from __future__ import annotations

import glob
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from thinkweave.core.events import harness_injected
from thinkweave.core.harness import HarnessProfile, lookup


@dataclass(frozen=True)
class Typed:
    """One prompt and the time its transcript gives it."""

    ts: str
    text: str


def typed_prompts(harness: str, thread: str) -> list[Typed]:
    """The prompts of one harness session, oldest first. Empty when this
    machine holds no transcript of it, or nobody reads its format."""
    profile = lookup(harness)
    read = profile.load_prompt_reader() if profile else None
    path = _transcript(profile, thread) if read and thread else None
    if path is None:
        return []
    return [p for p in read(path, thread) if p.text.strip() and not harness_injected(p.text)]


def _transcript(profile: HarnessProfile, thread: str) -> Path | None:
    """The file that holds the session: the newest whose name ends in its id, or
    the store that holds every session."""
    pattern = profile.transcript_glob
    if "*" in pattern:
        pattern = pattern.removesuffix(".jsonl") + glob.escape(thread) + ".jsonl"
    found = [Path(p) for p in glob.glob(pattern)]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def _rows(path: Path) -> Iterator[dict]:
    """The transcript's rows. The last one may still be in writing."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def _text(content) -> str:
    """The text of a message's content, as it stands there."""
    if isinstance(content, str):
        return content
    blocks = [b for b in content or [] if isinstance(b, dict)]
    return "\n".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")


# --- Claude Code ---

_COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
#: What the client itself puts in the user's place.
_CLIENT_TEXT = ("<local-command-", "<bash-", "[Request interrupted by user")


def claude_code_prompts(path: Path, thread: str) -> list[Typed]:
    found = []
    for row in _rows(path):
        # Text sent while a turn was running is kept as an attachment.
        queued = row.get("attachment") if row.get("type") == "attachment" else None
        if isinstance(queued, dict) and queued.get("type") == "queued_command":
            said, text = queued, _text(queued.get("prompt"))
        elif row.get("type") == "user" and isinstance(row.get("message"), dict):
            said, text = row, _text(row["message"].get("content"))
        else:
            continue
        origin = said.get("origin")
        sender = origin.get("kind") if isinstance(origin, dict) else "human"
        injected = any(r.get(k) for r in (row, said)
                       for k in ("isMeta", "isCompactSummary", "isSidechain"))
        if injected or sender != "human" or text.startswith(_CLIENT_TEXT):
            continue
        if text.startswith("<command-") and (command := _COMMAND.search(text)):
            args = _COMMAND_ARGS.search(text)
            text = f"{command[1]} {args[1] if args else ''}".rstrip()
        found.append(Typed(str(row.get("timestamp", "")), text))
    return found


# --- Codex ---


def codex_prompts(path: Path, thread: str) -> list[Typed]:
    items = (
        (row, row["payload"].get("item")) for row in _rows(path)
        if isinstance(row.get("payload"), dict) and row["payload"].get("type") == "item_completed"
    )
    return [
        Typed(str(row.get("timestamp", "")), _text(item.get("content")))
        for row, item in items if isinstance(item, dict) and item.get("type") == "UserMessage"
    ]


# --- Pi ---


def pi_prompts(path: Path, thread: str) -> list[Typed]:
    from thinkweave.acquisition.importers.pi import user_prompt

    return [
        Typed(str(row.get("timestamp", "")), _text(row["message"].get("content")))
        for row in _rows(path)
        if isinstance(row.get("message"), dict) and user_prompt(row["message"])
    ]


# --- OpenCode ---


def opencode_prompts(path: Path, thread: str) -> list[Typed]:
    from thinkweave.acquisition.importers.opencode import store_rows

    _, rows = store_rows(path, thread)
    return [Typed(r["timestamp"], r["part"]["text"]) for r in rows if r["user_text"]]
